"""Wasm Work Unit backend: runs `runtime = "wasm"` steps under the `wasmtime` CLI.

The guest starts with no capabilities: no network, host environment, stdin or
filesystem, apart from the directories and variables its step lists. CPU is bounded
by deterministic fuel, and waiting by a wall-clock timeout.

Specs may come from a shared queue, so they are not trusted to name host paths: those
must resolve inside the worker's cwd or a root that the operator allowed.
Flags verified against wasmtime 51.0.1.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence, TextIO

from afo.osc import CONTROLS, emit_osc7501
from afo.work_units import (
    TAIL_LINES,
    StepReceipt,
    WorkUnitError,
    WorkUnitReceipt,
    WorkUnitSpec,
    WorkUnitStep,
    _compact_summary,
    _osc_record_id,
    _run_policy_step,
    _safe_filename,
    _sha256_bytes,
    parse_work_unit,
)

APP = "afo-wasm-worker"
DEFAULT_FUEL = 1_000_000
DEFAULT_WASM_TIMEOUT_S = 30
MAX_FUEL = 2**64 - 1
# Host calls cost almost no fuel, so output and snapshots need bounds of their own.
MAX_OUTPUT_BYTES = 16 * 1024 * 1024
MAX_SNAPSHOT_BYTES = 256 * 1024 * 1024

# `wasmtime` exits with 134 on a trap. A guest cannot fake that: it may only exit with 0-125.
TRAP_EXIT_CODE = 134
EXIT_TIMEOUT = 124
EXIT_REFUSED = 126
EXIT_NOT_LAUNCHED = 127

_DENY_AMBIENT = "inherit-env=n,inherit-stdin=n,inherit-network=n,allow-ip-name-lookup=n,tcp=n,udp=n,http=n"
_WASM_MAGIC = b"\0asm"
_CAUSE = re.compile(r"^ +\d+: (.+)$", re.M)


@dataclass(frozen=True)
class Preopen:
    """A host directory granted to the guest under the name `guest`."""

    host: str
    guest: str
    readonly: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {"host": self.host, "guest": self.guest, "readonly": self.readonly}


@dataclass(frozen=True)
class WasmStep(WorkUnitStep):
    module: str = ""
    args: tuple[str, ...] = ()
    fuel: int = DEFAULT_FUEL
    max_memory_mb: int | None = None
    preopen_dirs: tuple[Preopen, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "kind": self.kind,
            "module": self.module,
            "fuel": self.fuel,
            "timeout_s": self.timeout_s,
        }
        if self.args:
            out["args"] = list(self.args)
        if self.max_memory_mb is not None:
            out["max_memory_mb"] = self.max_memory_mb
        if self.preopen_dirs:
            out["preopen_dirs"] = [d.to_dict() for d in self.preopen_dirs]
        if self.env:
            out["env"] = dict(self.env)
        if self.continue_on_error:
            out["continue_on_error"] = True
        return out


def _is_text(value: Any) -> bool:
    return isinstance(value, str) and "\0" not in value


def _is_positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _parse_preopen(raw: Any, where: str) -> Preopen:
    if not isinstance(raw, Mapping):
        raise WorkUnitError(f"{where} must be an object with 'host' and 'guest'")
    unknown = set(raw) - {"host", "guest", "readonly"}
    if unknown:
        raise WorkUnitError(f"{where} has unknown fields {sorted(map(str, unknown))}")
    for key in ("host", "guest"):
        # `::` separates host from guest on the wasmtime command line.
        if not _is_text(raw.get(key)) or not raw[key].strip() or "::" in raw[key]:
            raise WorkUnitError(f"{where} field {key!r} must be a non-empty path without '::'")
    readonly = raw.get("readonly", False)
    if not isinstance(readonly, bool):
        raise WorkUnitError(f"{where} field 'readonly' must be a boolean")
    return Preopen(host=raw["host"], guest=raw["guest"], readonly=readonly)


def parse_wasm_step(item: Mapping[str, Any], step_id: str) -> WasmStep:
    """Validate one `kind: "wasm"` step. Called by `parse_work_unit`."""
    where = f"wasm step {step_id!r}"
    # A misspelt limit must not silently fall back to its default.
    unknown = set(item) - {
        "id", "kind", "module", "args", "fuel", "max_memory_mb",
        "preopen_dirs", "env", "timeout_s", "continue_on_error",
    }
    if unknown:
        raise WorkUnitError(f"{where} has unknown fields {sorted(map(str, unknown))}")

    module = item.get("module")
    if not _is_text(module) or not module.endswith(".wasm"):
        raise WorkUnitError(f"{where} field 'module' must be a path to a .wasm file")
    args = item.get("args", [])
    if not isinstance(args, list) or not all(map(_is_text, args)):
        raise WorkUnitError(f"{where} field 'args' must be a list of strings")
    fuel = item.get("fuel", DEFAULT_FUEL)
    if not _is_positive_int(fuel) or fuel > MAX_FUEL:
        raise WorkUnitError(f"{where} field 'fuel' must be a positive 64-bit integer")
    max_memory_mb = item.get("max_memory_mb")
    if max_memory_mb is not None and not _is_positive_int(max_memory_mb):
        raise WorkUnitError(f"{where} field 'max_memory_mb' must be a positive integer")
    timeout_s = item.get("timeout_s", DEFAULT_WASM_TIMEOUT_S)
    if not _is_positive_int(timeout_s):
        raise WorkUnitError(f"{where} field 'timeout_s' must be a positive integer")
    env = item.get("env", {})
    if not isinstance(env, Mapping) or not all(
        _is_text(k) and k and "=" not in k and _is_text(v) for k, v in env.items()
    ):
        raise WorkUnitError(f"{where} field 'env' must map variable names to strings")
    dirs = item.get("preopen_dirs", [])
    if not isinstance(dirs, list):
        raise WorkUnitError(f"{where} field 'preopen_dirs' must be a list")
    preopens = tuple(_parse_preopen(d, f"{where} preopen_dirs[{i}]") for i, d in enumerate(dirs))
    if len({d.guest for d in preopens}) != len(preopens):
        raise WorkUnitError(f"{where} has duplicate guest paths in 'preopen_dirs'")

    return WasmStep(
        id=step_id,
        kind="wasm",
        env=dict(env),
        timeout_s=timeout_s,
        continue_on_error=bool(item.get("continue_on_error", False)),
        module=module,
        args=tuple(args),
        fuel=fuel,
        max_memory_mb=max_memory_mb,
        preopen_dirs=preopens,
    )


def check_wasm_spec(spec: WorkUnitSpec) -> WorkUnitSpec:
    """Return spec if the sandbox can run all of it, else raise WorkUnitError."""
    if spec.runtime != "wasm":
        raise WorkUnitError(f"expected runtime 'wasm', got {spec.runtime!r}")
    for step in spec.steps:
        if step.kind not in ("wasm", "policy"):
            raise WorkUnitError(f"step {step.id!r}: the wasm worker does not run {step.kind!r} steps on the host")
    return spec


def parse_wasm_work_unit(data: Mapping[str, Any]) -> WorkUnitSpec:
    return check_wasm_spec(parse_work_unit(data))


def resolve_confined(path: str, *, cwd: Path, allowed_roots: Sequence[Path] = ()) -> Path:
    """Resolve path against cwd, following symlinks; raise WorkUnitError if it leaves every allowed root."""
    base = cwd.resolve()
    try:
        resolved = (base / path).resolve()
    except (OSError, RuntimeError) as exc:
        raise WorkUnitError(f"cannot resolve path {path!r}") from exc
    if not any(resolved.is_relative_to(root) for root in (base, *(r.resolve() for r in allowed_roots))):
        raise WorkUnitError(f"path {path!r} is outside the allowed roots")
    return resolved


@contextmanager
def _readonly_snapshot(source: Path) -> Iterator[Path]:
    """Yield a write-protected private copy of source.

    `wasmtime run --dir` only makes read-write grants, so this is what keeps the
    guest from changing the original.
    """
    total = 0
    for root, _, files in os.walk(source):
        for name in files:
            total += os.lstat(os.path.join(root, name)).st_size
            if total > MAX_SNAPSHOT_BYTES:
                raise WorkUnitError(f"readonly preopen exceeds {MAX_SNAPSHOT_BYTES // 2**20} MiB")

    def special_files(root: str, names: list[str]) -> list[str]:
        paths = {name: Path(root, name) for name in names}
        return [n for n, p in paths.items() if not (p.is_symlink() or p.is_dir() or p.is_file())]

    with tempfile.TemporaryDirectory(prefix="afo-wasm-ro-") as tmp:
        copy = Path(tmp) / "dir"
        shutil.copytree(source, copy, symlinks=True, ignore=special_files)
        dirs = [Path(root) for root, _, _ in os.walk(copy)]
        try:
            for directory in dirs:
                for entry in directory.iterdir():
                    if not entry.is_symlink() and entry.is_file():
                        entry.chmod(0o444)
                directory.chmod(0o555)
            yield copy
        finally:
            for directory in dirs:
                directory.chmod(0o755)


def build_command(
    step: WasmStep,
    *,
    wasmtime_bin: str,
    module: Path,
    grants: Sequence[tuple[Path, str]],
) -> list[str]:
    limits = [f"fuel={step.fuel}"]
    if step.max_memory_mb is not None:
        limits.append(f"max-memory-size={step.max_memory_mb * 2**20}")
    cmd = [wasmtime_bin, "run", "-W", ",".join(limits), "-S", _DENY_AMBIENT]
    for host, guest in grants:
        cmd += ["--dir", f"{host}::{guest}"]
    for key, value in step.env.items():
        # Always NAME=VALUE: a bare NAME would inherit the host's value.
        cmd += ["--env", f"{key}={value}"]
    # wasmtime parses no options of its own after the module path.
    return [*cmd, str(module), *step.args]


def _run_bounded(cmd: list[str], *, cwd: Path, timeout_s: int) -> tuple[int, str, str, str | None]:
    """Run cmd with an empty environment; return (exit code, stdout, stderr, why it was killed)."""
    proc = subprocess.Popen(
        cmd, cwd=cwd, env={}, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    lock = threading.Lock()
    room = MAX_OUTPUT_BYTES
    killed: str | None = None

    def pump(stream: Any, buf: bytearray) -> None:
        nonlocal room, killed
        while chunk := stream.read1(65536):
            with lock:
                buf += chunk[:room]
                if len(chunk) > room and killed is None:
                    killed = f"output exceeded {MAX_OUTPUT_BYTES} bytes"
                    proc.kill()
                room = max(0, room - len(chunk))

    out, err = bytearray(), bytearray()
    with proc:
        pumps = [threading.Thread(target=pump, args=a) for a in ((proc.stdout, out), (proc.stderr, err))]
        for thread in pumps:
            thread.start()
        try:
            proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            with lock:
                killed = killed or f"timed out after {timeout_s}s"
            proc.kill()
        finally:
            proc.kill()
            for thread in pumps:
                thread.join()
    return proc.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace"), killed


def _clean(text: str) -> str:
    """Blank out characters that a guest could use to make jsonb reject its receipt (NUL, lone surrogates)."""
    return CONTROLS.sub(" ", text).strip()


def _diagnose(exit_code: int, stdout: str, stderr: str) -> str:
    """Summarize a run in one line, without wasmtime's backtrace or host paths."""
    if exit_code != 0:
        # wasmtime reports last, as "Error: ...\n\nCaused by:\n    0: ...\n    1: ...".
        _, found, report = stderr.rpartition("\nCaused by:\n")
        if found:
            # A lone cause is not numbered.
            return _compact_summary((_CAUSE.findall(report) or [report])[-1], exit_code)
        if exit_code == TRAP_EXIT_CODE:
            return "wasm trap"
    return _compact_summary(stdout + "\n" + stderr, exit_code)


def _run_wasm_step(
    step: WasmStep,
    *,
    cwd: Path,
    log_path: Path,
    block_ref: str | None,
    allowed_roots: Sequence[Path],
    wasmtime_bin: str,
) -> StepReceipt:
    t0 = time.monotonic()
    stdout = stderr = note = ""
    try:
        with ExitStack() as cleanup:
            module = resolve_confined(step.module, cwd=cwd, allowed_roots=allowed_roots)
            if not module.is_file():
                raise WorkUnitError(f"module {step.module!r} not found")
            with module.open("rb") as fh:
                if fh.read(4) != _WASM_MAGIC:
                    raise WorkUnitError(f"module {step.module!r} is not a WebAssembly binary")

            grants: list[tuple[Path, str]] = []
            for grant in step.preopen_dirs:
                host = resolve_confined(grant.host, cwd=cwd, allowed_roots=allowed_roots)
                if not host.is_dir():
                    raise WorkUnitError(f"preopen host {grant.host!r} is not a directory")
                if grant.readonly:
                    host = cleanup.enter_context(_readonly_snapshot(host))
                elif log_path.parent.is_relative_to(host) or host.is_relative_to(log_path.parent):
                    raise WorkUnitError(f"writable preopen {grant.host!r} overlaps the log directory")
                if "::" in str(host):
                    raise WorkUnitError(f"preopen host {grant.host!r} resolves to a path containing '::'")
                grants.append((host, grant.guest))

            binary = shutil.which(wasmtime_bin)
            if binary is None:
                exit_code, note = EXIT_NOT_LAUNCHED, "wasmtime not found in PATH"
            else:
                cmd = build_command(step, wasmtime_bin=os.path.abspath(binary), module=module, grants=grants)
                exit_code, stdout, stderr, killed = _run_bounded(cmd, cwd=cwd, timeout_s=step.timeout_s)
                if killed:
                    note = killed
                    exit_code = EXIT_TIMEOUT if killed.startswith("timed out") else 1
    except WorkUnitError as exc:
        exit_code, note = EXIT_REFUSED, str(exc)
    except OSError as exc:
        exit_code, note = EXIT_NOT_LAUNCHED, f"could not start step: {exc.strerror or type(exc).__name__}"

    summary = _clean(note or _diagnose(exit_code, stdout, stderr))
    log = stdout + ("\n" if stdout and stderr and not stdout.endswith("\n") else "") + stderr
    if note:
        log += ("\n" if log and not log.endswith("\n") else "") + f"[{APP}] {note}\n"
    raw = log.encode("utf-8", "replace")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_bytes(raw)
    line_count = len(log.splitlines())
    log_ref = f"{block_ref}:{step.id}" if block_ref else str(log_path)
    if line_count:
        log_ref += f"#L{max(1, line_count - TAIL_LINES + 1)}-L{line_count}"
    return StepReceipt(
        id=step.id,
        kind=step.kind,
        status="passed" if exit_code == 0 else "failed",
        exit_code=exit_code,
        duration_ms=int((time.monotonic() - t0) * 1000),
        summary=summary,
        log_ref=log_ref,
        log_sha256=_sha256_bytes(raw),
        log_lines=line_count,
    )


def _run_confined_policy_step(
    step: WorkUnitStep, *, cwd: Path, prior_logs: Sequence[Path], allowed_roots: Sequence[Path]
) -> StepReceipt:
    """Run a policy step, refusing paths (or symlinks a guest left behind) that lead outside the roots."""
    try:
        for rel in step.paths:
            target = resolve_confined(rel, cwd=cwd, allowed_roots=allowed_roots)
            if target.is_dir():
                for entry in (cwd / rel).rglob("*"):
                    if entry.is_symlink() and entry.is_file():
                        resolve_confined(str(entry), cwd=cwd, allowed_roots=allowed_roots)
    except WorkUnitError as exc:
        return StepReceipt(
            id=step.id, kind=step.kind, status="failed", exit_code=EXIT_REFUSED, duration_ms=0, summary=str(exc)
        )
    receipt = _run_policy_step(step, cwd=cwd, prior_logs=prior_logs)
    return replace(receipt, summary=_clean(receipt.summary))


def rejected_receipt(spec: WorkUnitSpec, reason: str, *, block_ref: str | None = None) -> WorkUnitReceipt:
    """The receipt for a claimed Work Unit that could not be run at all."""
    step = StepReceipt(
        id="admission", kind="policy", status="failed", exit_code=EXIT_REFUSED, duration_ms=0, summary=reason
    )
    return WorkUnitReceipt(
        work_unit_id=spec.work_unit_id,
        task_ref=spec.task_ref,
        status="failed",
        duration_ms=0,
        steps=(step,),
        block_ref=block_ref,
    )


def execute_wasm_work_unit(
    spec: WorkUnitSpec,
    *,
    cwd: str | Path,
    log_dir: str | Path,
    block_ref: str | None = None,
    emit_osc: bool = False,
    osc_stream: TextIO | None = None,
    allowed_roots: Sequence[str | Path] = (),
    wasmtime_bin: str = "wasmtime",
) -> WorkUnitReceipt:
    """Run a Wasm Work Unit and return its compact receipt.

    allowed_roots are directories besides cwd that the spec may refer to. Failures,
    including refused paths, are reported in the receipt; only a spec that
    `check_wasm_spec` rejects raises.

    The receipt has no diff_stat: running git in a directory that a guest can write
    to would run commands from a .git/config that the guest controls.
    """
    check_wasm_spec(spec)
    work_cwd = Path(cwd).resolve()
    logs = Path(log_dir).resolve()
    roots = [Path(r).resolve() for r in allowed_roots]
    t_start = time.monotonic()
    total = len(spec.steps)

    def report(state: str, msg: str, progress: int | None) -> None:
        if emit_osc:
            emit_osc7501(
                state,
                msg,
                stream=osc_stream or sys.stderr,
                record_id=_osc_record_id(spec.work_unit_id),
                app=APP,
                title=f"{spec.task_ref} (wasm)",
                progress=progress,
            )

    receipts: list[StepReceipt] = []
    prior_logs: list[Path] = []
    ok = True
    for idx, step in enumerate(spec.steps):
        report("working", f"step {idx + 1}/{total}: {step.id}", idx * 100 // total)
        if isinstance(step, WasmStep):
            log_path = logs / f"{_safe_filename(spec.work_unit_id)}-{_safe_filename(step.id)}.log"
            receipt = _run_wasm_step(
                step,
                cwd=work_cwd,
                log_path=log_path,
                block_ref=block_ref,
                allowed_roots=roots,
                wasmtime_bin=wasmtime_bin,
            )
            prior_logs.append(log_path)
        else:
            receipt = _run_confined_policy_step(step, cwd=work_cwd, prior_logs=prior_logs, allowed_roots=roots)
        receipts.append(receipt)
        if receipt.exit_code != 0:
            ok = False
            if not step.continue_on_error:
                break

    artifacts: list[dict[str, Any]] = []
    for rel in spec.artifacts:
        try:
            path = resolve_confined(rel, cwd=work_cwd, allowed_roots=roots)
        except WorkUnitError as exc:
            artifacts.append({"path": rel, "error": str(exc)})
            ok = False
            continue
        if path.is_file():
            data = path.read_bytes()
            artifacts.append({"path": rel, "bytes": len(data), "sha256": _sha256_bytes(data)})

    duration_ms = int((time.monotonic() - t_start) * 1000)
    status = "succeeded" if ok else "failed"
    report(
        "done" if ok else "error",
        f"{status} ({len(receipts)}/{total} steps, {duration_ms}ms)",
        100 if ok else None,
    )
    return WorkUnitReceipt(
        work_unit_id=spec.work_unit_id,
        task_ref=spec.task_ref,
        status=status,
        duration_ms=duration_ms,
        steps=tuple(receipts),
        artifacts=tuple(artifacts),
        block_ref=block_ref,
    )
