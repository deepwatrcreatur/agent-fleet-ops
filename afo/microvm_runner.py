"""Disposable Linux builds. Only operator-installed launchers run on the host."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass, replace
from pathlib import Path

from afo.osc import emit_osc7501
from afo.work_units import (
    StepReceipt,
    WorkUnitError,
    WorkUnitReceipt,
    WorkUnitSpec,
    WorkUnitStep,
    _osc_record_id,
    parse_work_unit,
)

DRIVERS = ("auto", "bwrap", "incus", "microvm")
STORE = "/nix/store"
SYSTEM = "/run/current-system/sw"
# Exit code recorded for a step whose Incus guest never became ready.
GUEST_NOT_READY = 125
BASE_ENV = {"PATH": SYSTEM + "/bin:/usr/bin:/bin", "HOME": "/work", "TMPDIR": "/tmp"}


@dataclass(frozen=True)
class Sandbox:
    driver: str
    guest_os: str
    network: str
    ro_binds: tuple[str, ...]
    env: dict[str, str]
    ephemeral_copy: bool
    image: str
    profile: str
    vm: bool


def parse_microvm_work_unit(data) -> WorkUnitSpec:
    spec = parse_work_unit(data)
    if "sandbox" in data:
        if "sandbox" in spec.metadata:
            raise WorkUnitError("duplicate sandbox configuration")
        spec = replace(spec, metadata={**spec.metadata, "sandbox": data["sandbox"]})
    sandbox_config(spec)
    return spec


def sandbox_config(spec: WorkUnitSpec, driver="auto") -> Sandbox:
    if spec.runtime != "nixos-microvm":
        raise WorkUnitError("expected runtime nixos-microvm")
    raw = spec.metadata.get("sandbox", {})
    if not isinstance(raw, dict) or raw.keys() - Sandbox.__annotations__.keys():
        raise WorkUnitError("invalid sandbox configuration")
    selected = raw.get("driver", "auto")
    if selected not in DRIVERS or driver not in DRIVERS:
        raise WorkUnitError("invalid driver")
    if driver != "auto":
        selected = driver
    guest = raw.get("guest_os", "nixos")
    network = raw.get("network", "none")
    if guest not in ("ubuntu", "nixos") or network not in ("none", "host"):
        raise WorkUnitError("invalid guest_os or network")
    copy = raw.get("ephemeral_copy", True)
    vm = raw.get("vm", False)
    if type(copy) is not bool or type(vm) is not bool:
        raise WorkUnitError("ephemeral_copy and vm must be boolean")
    if selected == "auto":
        if "image" in raw or "profile" in raw or vm:
            selected = "incus"
        elif os.getenv("AFO_MICROVM_LAUNCHER"):
            selected = "microvm"
        elif sys.platform.startswith("linux") and shutil.which("bwrap"):
            selected = "bwrap"
        else:
            selected = "incus" if shutil.which("incus") else "bwrap"
    image = raw.get("image", "images:ubuntu/24.04" if guest == "ubuntu" else "nixos")
    expected = os.getenv(
        "AFO_INCUS_" + network.upper() + "_PROFILE", "afo-offline" if network == "none" else "afo-host"
    )
    profile = raw.get("profile", expected)
    if selected == "incus" and profile != expected:
        raise WorkUnitError("Incus profile does not match operator network policy")
    if not all(isinstance(x, str) and re.fullmatch(r"[a-zA-Z0-9][\w.:/-]*", x) for x in (image, profile)):
        raise WorkUnitError("invalid Incus image or profile")
    binds = raw.get("ro_binds", [])
    allowed = {STORE, *filter(None, os.getenv("AFO_RO_BINDS", "").split(":"))}
    if not isinstance(binds, list) or not all(
        isinstance(x, str)
        and Path(x).is_absolute()
        and x in allowed
        and ".." not in Path(x).parts
        and x != "/"
        for x in binds
    ):
        raise WorkUnitError("ro_binds must be operator-approved absolute paths")
    # Incus images bring their own rootfs (and their own /nix/store on NixOS images);
    # only mount host /nix/store into Incus when explicitly requested via ro_binds.
    mounts = dict.fromkeys(([STORE] if selected != "incus" and Path(STORE).is_dir() else []) + binds)
    env = raw.get("env", {})
    if any("\0" in arg for step in spec.steps for arg in step.cmd):
        raise WorkUnitError("invalid command argument")
    for mapping in [env, *(s.env for s in spec.steps)]:
        if not isinstance(mapping, dict) or not all(
            re.fullmatch(r"[A-Za-z_]\w*", k, re.ASCII) and isinstance(v, str) and "\0" not in v
            for k, v in mapping.items()
        ):
            raise WorkUnitError("invalid sandbox environment")
    for path in (*spec.artifacts, *(p for s in spec.steps for p in s.paths)):
        if Path(path).is_absolute() or ".." in Path(path).parts:
            raise WorkUnitError("expected relative workspace path")
    return Sandbox(selected, guest, network, tuple(mounts), {**BASE_ENV, **env}, copy, image, profile, vm)


def build_bwrap_command(config: Sandbox, work: Path, step: WorkUnitStep):
    cmd = [
        "bwrap",
        "--unshare-all",
        "--unshare-net" if config.network == "none" else "--share-net",
        "--die-with-parent",
        "--new-session",
        "--clearenv",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
        "--bind",
        str(work),
        "/work",
        "--chdir",
        "/work",
    ]
    for path in ("/usr", "/bin", "/lib", "/lib64", SYSTEM):
        if Path(path).exists() and path not in config.ro_binds:
            cmd.extend(["--ro-bind", path, path])
    for path in config.ro_binds:
        cmd.extend(["--ro-bind", path, path])
    for key, value in {**config.env, **step.env}.items():
        cmd.extend(["--setenv", key, value])
    return [*cmd, "--", *step.cmd]


def _validate_node_id(node_id: str) -> str:
    if not isinstance(node_id, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]+", node_id):
        raise WorkUnitError("invalid node_id")
    return node_id


def build_incus_commands(config: Sandbox, work: Path, step: WorkUnitStep, name: str, *, node_id: str | None = None):
    launch = ["incus", "launch", "--ephemeral", config.image, name, "--profile", config.profile]
    if node_id:
        launch.extend(["--config", f"user.afo.node={_validate_node_id(node_id)}"])
    if config.vm:
        launch.append("--vm")
    commands = [launch]
    for i, path in enumerate((str(work), *config.ro_binds)):
        commands.append(
            [
                "incus",
                "config",
                "device",
                "add",
                name,
                f"disk{i}",
                "disk",
                "source=" + path,
                "path=" + (path if i else "/work"),
                "readonly=" + ("true" if i else "false"),
            ]
        )
        if not i and not config.vm:
            commands[-1].append("shift=true")
    env = [f"{k}={v}" for k, v in {**config.env, **step.env}.items()]
    commands.append(["incus", "exec", name, "--cwd", "/work", "--", "/usr/bin/env", "-i", *env, *step.cmd])
    commands.append(["incus", "delete", "--force", name])
    return commands


def build_microvm_command(config: Sandbox, work: Path, step: WorkUnitStep):
    launcher = os.getenv("AFO_MICROVM_LAUNCHER", "afo-microvm-launch")
    cmd = [launcher, "--workspace", str(work), "--guest-os", config.guest_os, "--network", config.network]
    for path in config.ro_binds:
        cmd.extend(["--ro-bind", path])
    for key, value in {**config.env, **step.env}.items():
        cmd.extend(["--env", f"{key}={value}"])
    return [*cmd, "--", *step.cmd]


def commands_for(config, work, step, *, node_id: str | None = None):
    if config.driver == "incus":
        return build_incus_commands(config, work, step, "afo-" + uuid.uuid4().hex, node_id=node_id)
    builder = build_bwrap_command if config.driver == "bwrap" else build_microvm_command
    return [builder(config, work, step)]


def incus_ready_probe(name: str) -> list[str]:
    # GOTCHA: `incus exec` passes no PATH, and images such as nixos-ci-runner have no
    # /bin/true, so a bare `/usr/bin/env true` fails there forever.
    # WHY: probe with the same PATH the step itself gets.
    return ["incus", "exec", name, "--", "/usr/bin/env", "-i", "PATH=" + BASE_ENV["PATH"], "true"]


def wait_incus_ready(name: str, timeout: float, *, poll_interval: float = 0.25) -> bool:
    """Wait until an Incus guest can execute `true` (NixOS init / VM agent)."""
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        try:
            probe = subprocess.run(
                incus_ready_probe(name),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=min(remaining, 5.0),
                cwd="/",
            )
            if probe.returncode == 0:
                return True
        except subprocess.TimeoutExpired:
            pass
        sleep_for = min(poll_interval, max(0.0, deadline - time.monotonic()))
        if sleep_for <= 0:
            return False
        time.sleep(sleep_for)


def sweep_orphaned_incus_guests(node_id: str, *, timeout: float = 30.0) -> list[str]:
    """Delete orphaned ephemeral afo-* Incus instances tagged with this worker's node_id."""
    owner = _validate_node_id(node_id)
    listed = subprocess.run(
        ["incus", "list", "--format", "json"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        cwd="/",
    )
    if listed.returncode != 0:
        raise WorkUnitError(f"incus list failed (exit {listed.returncode})")
    instances = json.loads(listed.stdout or "[]")
    swept: list[str] = []
    for inst in instances:
        name = inst.get("name", "")
        cfg = inst.get("config") or {}
        if not name.startswith("afo-") or cfg.get("user.afo.node") != owner:
            continue
        deleted = subprocess.run(
            ["incus", "delete", "--force", name],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd="/",
        )
        if deleted.returncode != 0:
            raise WorkUnitError(f"failed to sweep orphaned Incus guest {name}")
        swept.append(name)
    return swept


def run_commands(commands, output, timeout, *, incus_ready_timeout: float = 0.0):
    deadline = time.monotonic() + timeout

    def invoke(cmd, seconds):
        return subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            timeout=seconds,
            cwd="/",
            env={"PATH": BASE_ENV["PATH"]} if len(commands) == 1 else None,
        ).returncode

    # Resolve executables with the operator PATH before clearing the launcher environment.
    if len(commands) == 1:
        exe, *args = commands[0]
        return invoke([shutil.which(exe) or exe, *args], timeout)
    try:
        for idx, cmd in enumerate(commands[:-1]):
            if (
                incus_ready_timeout > 0
                and idx == len(commands) - 2
                and cmd[:2] == ["incus", "exec"]
                and len(cmd) >= 3
            ):
                if not wait_incus_ready(cmd[2], min(incus_ready_timeout, max(0.0, deadline - time.monotonic()))):
                    # Fail the step rather than run it in a guest that never answered.
                    if output is not None:
                        output.write(f"afo-microvm-worker: guest {cmd[2]} not ready after {incus_ready_timeout:g}s\n".encode())
                        output.flush()
                    return GUEST_NOT_READY
            code = invoke(cmd, max(0, deadline - time.monotonic()))
            if code:
                return code
        return 0
    finally:
        try:
            cleanup = invoke(commands[-1], 60)
        except subprocess.TimeoutExpired as exc:
            raise WorkUnitError("Incus teardown timed out") from exc
        if cleanup:
            raise WorkUnitError("Incus teardown failed, refusing to seal")


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def workspace_files(root):
    # Path.rglob can silently skip unreadable guest-created directories.
    def fail(error):
        raise error

    for parent, directories, files in os.walk(root, onerror=fail):
        for name in directories + files:
            path = Path(parent) / name
            if path.is_symlink() or path.is_file():
                yield path


def snapshot(work):
    # Never invoke git with guest-controlled configuration or filters.
    result = {}
    for path in workspace_files(work):
        if path.is_symlink():
            result[path.relative_to(work)] = ("link", os.readlink(path))
        elif path.is_file():
            result[path.relative_to(work)] = (path.stat().st_mode, digest(path))
    return result


def confined(work, rel):
    path = work / rel
    if not path.resolve().is_relative_to(work):
        raise WorkUnitError("output escapes workspace")
    return path


def policy(step, work, logs):
    start = time.monotonic()
    targets = list(logs) if not step.paths else []
    for rel in step.paths:
        path = confined(work, rel)
        if path.is_dir():
            targets.extend(confined(work, p.relative_to(work)) for p in workspace_files(path) if p.is_file())
        elif path.is_file():
            targets.append(path)
        else:
            raise WorkUnitError("missing policy target")
    pattern = re.compile(step.deny_regex)
    for path in targets:
        with path.open(encoding="utf8", errors="replace") as stream:
            for n, line in enumerate(stream, 1):
                if pattern.search(line.rstrip("\r\n")):
                    return StepReceipt(
                        step.id, "policy", "failed", 1, elapsed(start), f"policy denied at line {n}"
                    )
    return StepReceipt(step.id, "policy", "passed", 0, elapsed(start), f"policy clean ({len(targets)} files)")


def elapsed(start):
    return int((time.monotonic() - start) * 1000)


def execute_microvm_work_unit(
    spec, *, cwd, log_dir, driver="auto", block_ref=None, emit_osc=False, node_id=None
):
    config = sandbox_config(spec, driver)
    source = Path(cwd).resolve(strict=True)
    logs = Path(log_dir).resolve()
    if not source.is_dir() or source == Path.home().resolve():
        raise WorkUnitError("use a dedicated source directory")
    if logs.is_relative_to(source):
        raise WorkUnitError("keep logs outside the workspace")
    logs.mkdir(parents=True, exist_ok=True)
    start = time.monotonic()
    receipts, prior, artifacts = [], [], []

    def report(state, message, progress):
        if emit_osc:
            emit_osc7501(
                state,
                message,
                stream=sys.stderr,
                record_id=_osc_record_id(spec.work_unit_id),
                app="afo-microvm-worker",
                title=spec.task_ref,
                progress=progress,
            )

    with tempfile.TemporaryDirectory(prefix="afo-work-") as tmp:
        work = source
        if config.ephemeral_copy:
            if Path(tmp).resolve().is_relative_to(source):
                raise WorkUnitError("scratch directory inside source")
            work = shutil.copytree(
                source,
                Path(tmp).resolve() / "work",
                symlinks=True,
                ignore=shutil.ignore_patterns(".git", ".ssh", ".aws", ".config", ".gnupg", ".env"),
            )
        before = snapshot(work)
        for i, step in enumerate(spec.steps):
            report("working", step.id, i * 100 // len(spec.steps))
            if step.kind == "exec":
                t = time.monotonic()
                with tempfile.NamedTemporaryFile(dir=logs, suffix=".log", delete=False) as output:
                    path = Path(output.name)
                    try:
                        cmds = commands_for(config, work, step, node_id=node_id)
                        if config.driver == "incus":
                            code = run_commands(cmds, output, step.timeout_s, incus_ready_timeout=30.0)
                        else:
                            code = run_commands(cmds, output, step.timeout_s)
                    except subprocess.TimeoutExpired:
                        if config.driver == "microvm":
                            raise WorkUnitError("launcher timeout, refusing to seal")
                        code = 124
                prior.append(path)
                with path.open("rb") as stream:
                    lines = sum(1 for _ in stream)
                ref = f"{block_ref or path.name}#L1-L{max(1, lines)}"
                receipt = StepReceipt(
                    step.id,
                    "exec",
                    "failed" if code else "passed",
                    code,
                    elapsed(t),
                    f"exit {code}",
                    ref,
                    digest(path),
                    lines,
                )
            else:
                receipt = policy(step, work, prior)
            receipts.append(receipt)
            if receipt.exit_code and not step.continue_on_error:
                break
        after = snapshot(work)
        diff = {"files": sum(before.get(p) != after.get(p) for p in before.keys() | after.keys())}
        for rel in spec.artifacts:
            path = confined(work, rel)
            if path.is_file():
                artifacts.append({"path": rel, "bytes": path.stat().st_size, "sha256": digest(path)})
    failed = any(r.exit_code for r in receipts)
    status = "failed" if failed else "succeeded"
    report("error" if failed else "done", status, 100)
    return WorkUnitReceipt(
        spec.work_unit_id,
        spec.task_ref,
        status,
        elapsed(start),
        tuple(receipts),
        tuple(artifacts),
        diff,
        block_ref,
    )
