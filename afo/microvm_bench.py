"""Time each phase of a disposable Linux Work Unit step: how much is guest boot?

`afo-microvm-worker bench` runs one command repeatedly through the same
command lists the worker builds (`commands_for`), timing each phase:

- Incus: launch (instance created and its init started), attach (workspace
  and read-only disks), ready (first successful exec of `true` in the guest),
  exec (the command itself) and delete (forced teardown).
- bwrap and microvm.nix: one host command covers everything, so only `exec`
  is reported; for a trivial command that is the whole sandbox overhead.

The ready probe passes an explicit PATH, unlike the worker's
`wait_incus_ready`, so images without `/bin/true` are timed correctly.
Nothing is sealed or enqueued; guests are named `afo-bench-*` and always
deleted. See docs/microvm-worker.md ("Boot time").
"""

from __future__ import annotations

import shutil
import statistics
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from afo.microvm_runner import BASE_ENV, Sandbox, commands_for
from afo.work_units import WorkUnitStep

Runner = Callable[[list[str], float], int]


def _run(cmd: list[str], timeout: float) -> int:
    return subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=timeout,
        cwd="/",
    ).returncode


def _ms(start: float) -> float:
    return round((time.monotonic() - start) * 1000, 1)


def ready_probe(name: str) -> list[str]:
    return ["incus", "exec", name, "--", "/usr/bin/env", "-i", "PATH=" + BASE_ENV["PATH"], "true"]


def wait_ready(name: str, timeout: float, run: Runner, poll: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if run(ready_probe(name), min(5.0, max(0.1, deadline - time.monotonic()))) == 0:
                return True
        except subprocess.TimeoutExpired:
            pass
        time.sleep(poll)
    return False


def one_run(config: Sandbox, work: Path, step: WorkUnitStep, *, run: Runner = _run,
            ready_timeout: float = 60.0) -> dict[str, Any]:
    """Phase timings (ms) and exit code for one run of the step."""
    cmds = commands_for(config, work, step)
    if config.driver != "incus":
        t = time.monotonic()
        code = run(cmds[0], step.timeout_s)
        return {"exec": _ms(t), "exit_code": code}
    # Incus: [launch, device add..., exec, delete]; rename the guest so a stray one is recognisable.
    name = "afo-bench-" + uuid.uuid4().hex[:12]
    old = cmds[0][4]
    cmds = [[name if arg == old else arg for arg in c] for c in cmds]
    launch, attach, exec_cmd, delete = cmds[0], cmds[1:-2], cmds[-2], cmds[-1]
    out: dict[str, Any] = {}
    try:
        t = time.monotonic()
        if run(launch, 120):
            return {**out, "exit_code": None, "error": "launch failed"}
        out["launch"] = _ms(t)
        t = time.monotonic()
        for c in attach:
            if run(c, 60):
                return {**out, "exit_code": None, "error": "attach failed"}
        out["attach"] = _ms(t)
        t = time.monotonic()
        if not wait_ready(name, ready_timeout, run):
            return {**out, "exit_code": None, "error": "guest never became ready"}
        out["ready"] = _ms(t)
        t = time.monotonic()
        out["exit_code"] = run(exec_cmd, step.timeout_s)
        out["exec"] = _ms(t)
    finally:
        t = time.monotonic()
        code = run(delete, 60)
        out["delete"] = _ms(t)
        if code:
            out["error"] = f"delete failed (exit {code}); remove {name} by hand"
    return out


PHASES = ("launch", "attach", "ready", "exec", "delete")


def summarize(runs: list[dict[str, Any]]) -> dict[str, Any]:
    """Median and max per phase, plus each phase's share of the median total."""
    ok = [r for r in runs if "error" not in r]
    phases: dict[str, dict[str, float]] = {}
    for p in PHASES:
        vals = [r[p] for r in ok if p in r]
        if vals:
            phases[p] = {"median_ms": round(statistics.median(vals), 1), "max_ms": max(vals)}
    total = sum(v["median_ms"] for v in phases.values())
    for v in phases.values():
        v["share"] = round(v["median_ms"] / total, 3) if total else 0.0
    return {
        "runs": len(runs),
        "failed": len(runs) - len(ok),
        "exit_codes": sorted({r.get("exit_code") for r in ok}, key=str),
        "total_median_ms": round(total, 1),
        "overhead_median_ms": round(total - phases.get("exec", {}).get("median_ms", 0.0), 1),
        "phases": phases,
        "errors": sorted({r["error"] for r in runs if "error" in r}),
    }


def bench(config: Sandbox, source: Path, step: WorkUnitStep, reps: int, *,
          run: Runner = _run, warmup: int = 1) -> dict[str, Any]:
    """Run the step warmup + reps times on fresh copies of source; summarize the timed reps."""
    runs = []
    with tempfile.TemporaryDirectory(prefix="afo-bench-") as tmp:
        for i in range(warmup + reps):
            work = Path(tmp) / f"work{i}"
            shutil.copytree(source, work, symlinks=True, ignore=shutil.ignore_patterns(".git"))
            r = one_run(config, work, step, run=run)
            if i >= warmup:
                runs.append(r)
            shutil.rmtree(work, ignore_errors=True)
    return {
        "driver": config.driver,
        "image": config.image if config.driver == "incus" else None,
        "cmd": list(step.cmd),
        **summarize(runs),
        "samples": runs,
    }
