"""herdr-core (hc): terminals queried and driven through its structured CLI."""
from __future__ import annotations

import datetime as dt
import json
import subprocess
from typing import Any

from afo.backends import LaunchError, format_age, launch

HC_TIMEOUT = 15
HC_STATE_URGENCY = {"blocked": 0, "error": 1, "working": 2, "done": 3, "idle": 4}


def run_hc(*argv: str) -> tuple[str | None, str | None]:
    """Run an hc query; returns (stdout, error)."""
    try:
        res = subprocess.run(["hc", *argv], capture_output=True, text=True, timeout=HC_TIMEOUT)
    except FileNotFoundError:
        return None, "hc not in PATH"
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, f"hc {argv[0]}: {exc}"
    if res.returncode != 0:
        return None, f"hc {argv[0]}: {res.stderr.strip() or f'exit {res.returncode}'}"
    return res.stdout, None


def run_hc_json(*argv: str) -> tuple[dict[str, Any] | None, str | None]:
    out, error = run_hc(*argv, "--json")
    if out is None:
        return None, error
    try:
        obj = json.loads(out)
    except json.JSONDecodeError:
        obj = None
    return (obj, None) if isinstance(obj, dict) else (None, f"hc {argv[0]}: unexpected output")


def ms_to_iso(ms: Any) -> str | None:
    if not isinstance(ms, (int, float)):
        return None
    return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).isoformat()


def parse_hc_terminal(term: dict[str, Any]) -> dict[str, Any]:
    """Map an `hc get` (or compact `hc ls`) terminal, whose null fields may be absent, to a worker."""
    address = str(term.get("address", "?"))
    labels = term.get("labels") or {}
    finished = term.get("state") == "finished"
    exit_code = term.get("exit_code")
    reason = term.get("reason")

    # The root record is the program's own status. Programs that only report records with
    # ids have no root; show the one most in need of attention.
    record: dict[str, Any] = {}
    record_id = None
    root = term.get("status")
    if isinstance(root, dict):
        record = root
    elif isinstance(root, str):  # compact `hc ls` carries only the state word
        record = {"state": root}
    elif term.get("records"):
        record_id, record = min(
            term["records"].items(), key=lambda kv: HC_STATE_URGENCY.get(kv[1].get("state"), len(HC_STATE_URGENCY))
        )

    if finished:
        state = f"exit:{exit_code}" if exit_code is not None else str(reason or "finished")
        updated_at = ms_to_iso(term.get("finished_ms"))
        msg = str(record.get("msg") or f"finished ({reason or 'exited'})")
    else:
        state = str(record.get("state") or "running")
        updated_at = ms_to_iso(term.get("status_ms"))
        msg = str(record.get("msg") or record.get("title") or ("" if record else "(no OSC 7501)"))

    # A deliberate `hc kill` is not a failure, and only labelled terminals are fleet workers
    # whose exit code should raise an alert.
    is_worker = bool(labels.get("bead") or labels.get("harness"))
    failed = finished and is_worker and exit_code != 0 and reason != "killed"
    return {
        "backend": "hc",
        "id": address,
        "tab": str(term.get("name") or address),
        "host": address.rpartition("/")[0] or "local",
        "bead": labels.get("bead"),
        "repo": labels.get("repo"),
        "harness": labels.get("harness"),
        "labels": labels,
        "cwd": term.get("cwd"),
        "record_id": record_id,
        "state": state,
        "kind": record.get("kind"),
        "progress": record.get("progress"),
        "app": str(record.get("app") or term.get("agent") or "-"),
        "msg": msg,
        "updated_at": updated_at,
        "age": format_age(updated_at),
        "running": not finished and state in ("working", "blocked", "running"),
        "finished": finished,
        "exit_code": exit_code,
        "reason": reason,
        "needs_attention": failed or (not finished and state in ("blocked", "error")),
    }


def collect_hc() -> tuple[list[dict[str, Any]], str | None]:
    listing, error = run_hc_json("ls", "--all")
    if listing is None:
        return [], error
    workers = []
    for term in listing.get("terminals") or []:
        # `hc ls` omits labels, messages and timestamps. A terminal removed since the
        # listing, or on an unreachable machine, falls back to its compact entry.
        detail, _ = run_hc_json("get", str(term.get("address")))
        workers.append(parse_hc_terminal({**term, **(detail or {})}))
    return workers, None


def collect_hc_lines() -> list[str]:
    out, _ = run_hc("ls", "--table")
    return [ln for ln in (out or "").splitlines() if ln.strip()]


def hc_command(
    worker: list[str], *, name: str, host: str | None = None, cwd: str | None = None,
    labels: dict[str, str] | None = None,
) -> list[str]:
    """The command that starts a labelled hc terminal running worker."""
    # Like a Rex tab, the worker must survive the coordinator that launched it.
    cmd = ["hc", "run", "--bg", "--json", "--outlive-parent", "--name", name]
    if host:
        cmd += ["--on", host]
    if cwd:
        cmd += ["--cwd", cwd]
    for key, value in (labels or {}).items():
        cmd += ["--label", f"{key}={value}"]
    return [*cmd, "--", *worker]


def launch_hc(worker: list[str], **options) -> dict[str, Any]:
    """Start worker in an hc terminal; returns its address and the command that waits on it."""
    out = launch(hc_command(worker, **options))
    if not out.get("address"):
        raise LaunchError(f"worker started, but hc returned no address: {out}")
    return {"id": out["address"], "wait_command": ["hc", "wait", out["address"], "--json"]}
