"""Deterministic, zero-LLM Work Unit specification and runner.

A Work Unit separates rigid setup/build/test/policy execution from probabilistic
LLM reasoning: raw stdout/stderr goes to an addressable log file (referenced via
`block_ref` + SHA-256) while only a compact typed receipt is returned.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence, TextIO

from afo.osc import emit_osc7501

RUNTIMES: tuple[str, ...] = ("wasm", "beam", "nixos-microvm", "native")
STEP_KINDS: tuple[str, ...] = ("exec", "policy", "wasm")
DEFAULT_TIMEOUT_S = 300
MAX_SUMMARY_CHARS = 240
TAIL_LINES = 8


class WorkUnitError(ValueError):
    """Raised when a Work Unit specification is malformed."""


@dataclass(frozen=True)
class WorkUnitStep:
    id: str
    kind: str
    cmd: tuple[str, ...] = ()
    env: Mapping[str, str] = field(default_factory=dict)
    timeout_s: int = DEFAULT_TIMEOUT_S
    deny_regex: str | None = None
    paths: tuple[str, ...] = ()
    continue_on_error: bool = False

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"id": self.id, "kind": self.kind}
        if self.kind == "exec":
            out["cmd"] = list(self.cmd)
            if self.env:
                out["env"] = dict(self.env)
            if self.timeout_s != DEFAULT_TIMEOUT_S:
                out["timeout_s"] = self.timeout_s
        else:
            out["deny_regex"] = self.deny_regex
            if self.paths:
                out["paths"] = list(self.paths)
        if self.continue_on_error:
            out["continue_on_error"] = True
        return out


@dataclass(frozen=True)
class WorkUnitSpec:
    work_unit_id: str
    task_ref: str
    runtime: str
    steps: tuple[WorkUnitStep, ...]
    required_caps: tuple[str, ...] = ()
    min_ram_mb: int = 256
    recovery_class: str = "durable-workflow"
    artifacts: tuple[str, ...] = ()
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "work_unit_id": self.work_unit_id,
            "task_ref": self.task_ref,
            "runtime": self.runtime,
            "required_caps": list(self.required_caps),
            "min_ram_mb": self.min_ram_mb,
            "recovery_class": self.recovery_class,
            "steps": [s.to_dict() for s in self.steps],
        }
        if self.artifacts:
            out["artifacts"] = list(self.artifacts)
        if self.metadata:
            out["metadata"] = dict(self.metadata)
        return out


@dataclass(frozen=True)
class StepReceipt:
    id: str
    kind: str
    status: str
    exit_code: int
    duration_ms: int
    summary: str
    log_ref: str | None = None
    log_sha256: str | None = None
    log_lines: int = 0

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "kind": self.kind,
            "status": self.status,
            "exit_code": self.exit_code,
            "duration_ms": self.duration_ms,
            "summary": self.summary,
        }
        if self.log_ref is not None:
            out["log_ref"] = self.log_ref
        if self.log_sha256 is not None:
            out["log_sha256"] = self.log_sha256
        if self.log_lines:
            out["log_lines"] = self.log_lines
        return out


@dataclass(frozen=True)
class WorkUnitReceipt:
    work_unit_id: str
    task_ref: str
    status: str
    duration_ms: int
    steps: tuple[StepReceipt, ...]
    artifacts: tuple[dict[str, Any], ...] = ()
    diff_stat: dict[str, int] | None = None
    block_ref: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "work_unit_id": self.work_unit_id,
            "task_ref": self.task_ref,
            "status": self.status,
            "duration_ms": self.duration_ms,
            "steps": [s.to_dict() for s in self.steps],
        }
        if self.artifacts:
            out["artifacts"] = list(self.artifacts)
        if self.diff_stat is not None:
            out["diff_stat"] = dict(self.diff_stat)
        if self.block_ref is not None:
            out["block_ref"] = self.block_ref
        return out


def _non_empty_str(data: Mapping[str, Any], key: str) -> str:
    val = data.get(key)
    if not isinstance(val, str) or not val.strip():
        raise WorkUnitError(f"field {key!r} must be a non-empty string")
    return val.strip()


def _str_list(data: Mapping[str, Any], key: str) -> tuple[str, ...]:
    val = data.get(key, [])
    if not isinstance(val, list) or not all(isinstance(x, str) and x for x in val):
        raise WorkUnitError(f"field {key!r} must be a list of non-empty strings")
    return tuple(val)


def parse_work_unit(data: Mapping[str, Any]) -> WorkUnitSpec:
    """Validate and parse a raw JSON dict into a typed WorkUnitSpec."""
    if not isinstance(data, Mapping):
        raise WorkUnitError("work unit must be a JSON object")

    wu_id = _non_empty_str(data, "work_unit_id")
    task_ref = str(data.get("task_ref") or data.get("bead") or wu_id).strip()
    runtime = str(data.get("runtime") or "native").strip()
    if runtime not in RUNTIMES:
        raise WorkUnitError(f"unsupported runtime {runtime!r}; expected one of {RUNTIMES}")

    min_ram_mb = data.get("min_ram_mb", 256)
    if not isinstance(min_ram_mb, int) or isinstance(min_ram_mb, bool) or min_ram_mb < 0:
        raise WorkUnitError("field 'min_ram_mb' must be a non-negative integer")

    recovery_class = str(data.get("recovery_class") or "durable-workflow").strip()
    required_caps = _str_list(data, "required_caps")
    artifacts = _str_list(data, "artifacts")

    raw_steps = data.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        raise WorkUnitError("field 'steps' must be a non-empty list")

    steps: list[WorkUnitStep] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(raw_steps):
        if not isinstance(item, Mapping):
            raise WorkUnitError(f"step[{idx}] must be an object")
        step_id = _non_empty_str(item, "id")
        if step_id in seen_ids:
            raise WorkUnitError(f"duplicate step id {step_id!r}")
        seen_ids.add(step_id)

        kind = _non_empty_str(item, "kind")
        if kind not in STEP_KINDS:
            raise WorkUnitError(f"step {step_id!r} has invalid kind {kind!r}; expected {STEP_KINDS}")

        if kind == "wasm":
            from afo.wasm_runner import parse_wasm_step  # imports this module

            steps.append(parse_wasm_step(item, step_id))
            continue

        continue_on_error = bool(item.get("continue_on_error", False))
        if kind == "exec":
            cmd = _str_list(item, "cmd")
            if not cmd:
                raise WorkUnitError(f"exec step {step_id!r} requires a non-empty 'cmd' list")
            env_raw = item.get("env", {})
            if not isinstance(env_raw, Mapping) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in env_raw.items()
            ):
                raise WorkUnitError(f"exec step {step_id!r} field 'env' must map strings to strings")
            timeout_s = item.get("timeout_s", DEFAULT_TIMEOUT_S)
            if not isinstance(timeout_s, int) or isinstance(timeout_s, bool) or timeout_s <= 0:
                raise WorkUnitError(f"exec step {step_id!r} field 'timeout_s' must be a positive integer")
            steps.append(
                WorkUnitStep(
                    id=step_id,
                    kind=kind,
                    cmd=cmd,
                    env=dict(env_raw),
                    timeout_s=timeout_s,
                    continue_on_error=continue_on_error,
                )
            )
        else:
            deny_regex = _non_empty_str(item, "deny_regex")
            try:
                re.compile(deny_regex)
            except re.error as exc:
                raise WorkUnitError(f"policy step {step_id!r} invalid deny_regex: {exc}") from exc
            paths = _str_list(item, "paths")
            steps.append(
                WorkUnitStep(
                    id=step_id,
                    kind=kind,
                    deny_regex=deny_regex,
                    paths=paths,
                    continue_on_error=continue_on_error,
                )
            )

    kinds = {s.kind for s in steps}
    if "wasm" in kinds and (runtime != "wasm" or "exec" in kinds):
        raise WorkUnitError("wasm steps require runtime 'wasm' and cannot be mixed with exec steps")

    meta_raw = data.get("metadata", {})
    if not isinstance(meta_raw, Mapping):
        raise WorkUnitError("field 'metadata' must be an object")

    return WorkUnitSpec(
        work_unit_id=wu_id,
        task_ref=task_ref,
        runtime=runtime,
        steps=tuple(steps),
        required_caps=required_caps,
        min_ram_mb=min_ram_mb,
        recovery_class=recovery_class,
        artifacts=artifacts,
        metadata=dict(meta_raw),
    )


def load_work_unit(path: str | Path) -> WorkUnitSpec:
    text = Path(path).read_text(encoding="utf-8")
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise WorkUnitError(f"invalid JSON in {path}: {exc}") from exc
    return parse_work_unit(raw)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _compact_summary(output: str, exit_code: int) -> str:
    lines = [ln.strip() for ln in output.splitlines() if ln.strip()]
    if not lines:
        return "ok (no output)" if exit_code == 0 else f"exited with code {exit_code} (no output)"
    snippet = " | ".join(lines[-3:]) if exit_code != 0 else lines[-1]
    if len(snippet) > MAX_SUMMARY_CHARS:
        snippet = snippet[: MAX_SUMMARY_CHARS - 3] + "..."
    return snippet


def _safe_filename(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text).strip("._-") or "step"


def _git_diff_stat(cwd: Path) -> dict[str, int] | None:
    try:
        res = subprocess.run(
            ["git", "-C", str(cwd), "diff", "--numstat"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0:
        return None
    files = insertions = deletions = 0
    for line in res.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        files += 1
        if parts[0].isdigit():
            insertions += int(parts[0])
        if parts[1].isdigit():
            deletions += int(parts[1])
    if files == 0:
        return None
    return {"files": files, "insertions": insertions, "deletions": deletions}


def _run_exec_step(
    step: WorkUnitStep,
    *,
    wu_id: str,
    cwd: Path,
    log_dir: Path,
    block_ref: str | None,
) -> StepReceipt:
    t0 = time.monotonic()
    env = os.environ.copy()
    env.update(step.env)
    timed_out = False
    try:
        proc = subprocess.run(
            list(step.cmd),
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            timeout=step.timeout_s,
        )
        combined = proc.stdout + (("\n" if proc.stdout and proc.stderr else "") + proc.stderr if proc.stderr else "")
        exit_code = proc.returncode
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        out = exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err = exc.stderr.decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        combined = out + err + f"\n[afo-exec-block] timed out after {step.timeout_s}s\n"
        exit_code = 124
    except OSError as exc:
        combined = f"[afo-exec-block] failed to launch {step.cmd[0]!r}: {exc}\n"
        exit_code = 127

    duration_ms = int((time.monotonic() - t0) * 1000)
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"{_safe_filename(wu_id)}-{_safe_filename(step.id)}.log"
    raw_bytes = combined.encode("utf-8", "replace")
    log_path.write_bytes(raw_bytes)
    lines = combined.splitlines()
    line_count = len(lines)
    if line_count > 0:
        tail_start = max(1, line_count - TAIL_LINES + 1)
        ref_base = f"{block_ref}:{step.id}" if block_ref else str(log_path)
        log_ref = f"{ref_base}#L{tail_start}-L{line_count}"
    else:
        log_ref = f"{block_ref}:{step.id}" if block_ref else str(log_path)

    summary = f"timed out after {step.timeout_s}s" if timed_out else _compact_summary(combined, exit_code)
    return StepReceipt(
        id=step.id,
        kind=step.kind,
        status="passed" if exit_code == 0 else "failed",
        exit_code=exit_code,
        duration_ms=duration_ms,
        summary=summary,
        log_ref=log_ref,
        log_sha256=_sha256_bytes(raw_bytes),
        log_lines=line_count,
    )


def _run_policy_step(
    step: WorkUnitStep,
    *,
    cwd: Path,
    prior_logs: Sequence[Path],
) -> StepReceipt:
    t0 = time.monotonic()
    pattern = re.compile(step.deny_regex or "")
    targets: list[Path] = []
    if step.paths:
        for rel in step.paths:
            p = Path(rel) if Path(rel).is_absolute() else cwd / rel
            if p.is_dir():
                targets.extend(sorted(x for x in p.rglob("*") if x.is_file()))
            elif p.is_file():
                targets.append(p)
    else:
        targets.extend(p for p in prior_logs if p.is_file())

    hits: list[str] = []
    for path in targets:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            if pattern.search(line):
                try:
                    label = str(path.relative_to(cwd))
                except ValueError:
                    label = path.name
                # Never copy matched secret material into the receipt.
                hits.append(f"{label}:{lineno}")
                if len(hits) >= 10:
                    break
        if len(hits) >= 10:
            break

    duration_ms = int((time.monotonic() - t0) * 1000)
    if hits:
        summary = f"policy denied pattern matched at {', '.join(hits[:5])}"
        return StepReceipt(
            id=step.id,
            kind=step.kind,
            status="failed",
            exit_code=1,
            duration_ms=duration_ms,
            summary=summary,
        )
    return StepReceipt(
        id=step.id,
        kind=step.kind,
        status="passed",
        exit_code=0,
        duration_ms=duration_ms,
        summary=f"policy clean ({len(targets)} file(s) scanned)",
    )


def _osc_record_id(wu_id: str) -> str:
    seg = re.sub(r"[^A-Za-z0-9_.+-]+", "-", wu_id).strip("-")[:32] or "work-unit"
    return f"wu/{seg}"


def execute_work_unit(
    spec: WorkUnitSpec,
    *,
    cwd: str | Path,
    log_dir: str | Path,
    block_ref: str | None = None,
    emit_osc: bool = False,
    osc_stream: TextIO | None = None,
) -> WorkUnitReceipt:
    """Execute all steps deterministically and return a compact WorkUnitReceipt."""
    if any(step.kind == "wasm" for step in spec.steps):
        from afo.wasm_runner import execute_wasm_work_unit  # imports this module

        return execute_wasm_work_unit(
            spec, cwd=cwd, log_dir=log_dir, block_ref=block_ref, emit_osc=emit_osc, osc_stream=osc_stream
        )

    work_cwd = Path(cwd).resolve()
    logs = Path(log_dir).resolve()
    t_start = time.monotonic()
    stream = osc_stream or sys.stderr
    rec_id = _osc_record_id(spec.work_unit_id)
    title = f"{spec.task_ref} ({spec.runtime})"
    total = len(spec.steps)

    if emit_osc:
        emit_osc7501(
            "working",
            f"starting {spec.work_unit_id}",
            stream=stream,
            record_id=rec_id,
            app="afo-exec-block",
            title=title,
            progress=0,
        )

    receipts: list[StepReceipt] = []
    prior_log_paths: list[Path] = []
    overall_ok = True

    for idx, step in enumerate(spec.steps):
        if emit_osc:
            pct = int((idx / total) * 100)
            emit_osc7501(
                "working",
                f"step {idx + 1}/{total}: {step.id}",
                stream=stream,
                record_id=rec_id,
                app="afo-exec-block",
                title=title,
                progress=pct,
            )

        if step.kind == "exec":
            step_receipt = _run_exec_step(
                step,
                wu_id=spec.work_unit_id,
                cwd=work_cwd,
                log_dir=logs,
                block_ref=block_ref,
            )
            prior_log_paths.append(logs / f"{_safe_filename(spec.work_unit_id)}-{_safe_filename(step.id)}.log")
        else:
            step_receipt = _run_policy_step(step, cwd=work_cwd, prior_logs=prior_log_paths)

        receipts.append(step_receipt)
        if step_receipt.exit_code != 0:
            overall_ok = False
            if not step.continue_on_error:
                break

    artifact_records: list[dict[str, Any]] = []
    for rel in spec.artifacts:
        p = Path(rel) if Path(rel).is_absolute() else work_cwd / rel
        if p.is_file():
            data = p.read_bytes()
            artifact_records.append({"path": rel, "bytes": len(data), "sha256": _sha256_bytes(data)})

    duration_ms = int((time.monotonic() - t_start) * 1000)
    status = "succeeded" if overall_ok else "failed"

    if emit_osc:
        final_msg = f"{status} ({len(receipts)}/{total} steps, {duration_ms}ms)"
        emit_osc7501(
            "done" if overall_ok else "error",
            final_msg,
            stream=stream,
            record_id=rec_id,
            app="afo-exec-block",
            title=title,
            progress=100 if overall_ok else None,
        )

    return WorkUnitReceipt(
        work_unit_id=spec.work_unit_id,
        task_ref=spec.task_ref,
        status=status,
        duration_ms=duration_ms,
        steps=tuple(receipts),
        artifacts=tuple(artifact_records),
        diff_stat=_git_diff_stat(work_cwd),
        block_ref=block_ref,
    )
