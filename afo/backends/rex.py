"""Rex: multi-host terminal sessions, queried and driven through its typed block RPCs."""
from __future__ import annotations

import json
import shutil
import subprocess
from typing import Any

from afo.backends import LaunchError, format_age, launch


def rex_prefix(host: str | None) -> list[str]:
    return ["rex", "-S", host] if host else ["rex"]


def run_json(cmd: list[str]) -> Any:
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        return None
    try:
        return json.loads(res.stdout)
    except json.JSONDecodeError:
        return None


def collect_rex_session(session: str, host: str | None) -> dict[str, Any]:
    out: dict[str, Any] = {"session": session, "host": host or "local", "workers": [], "error": None}
    if not shutil.which("rex"):
        out["error"] = "rex not in PATH"
        return out
    prefix = rex_prefix(host)
    insp = run_json([*prefix, "session", "inspect", session, "--json"])
    if not insp:
        out["error"] = f"session {session!r} not found"
        return out
    out["session_id"] = insp.get("session_id")
    out["label"] = insp.get("label") or session
    for win in insp.get("windows", []):
        wlabel = win.get("label", "?")
        if wlabel.lower() == "board":
            continue
        blocks_in_window = sum(len(layer.get("blocks", [])) for layer in win.get("layers", []))
        for layer in win.get("layers", []):
            for blk in layer.get("blocks", []):
                bid = blk["block_id"]
                ps = run_json([*prefix, "block", "call", "-s", session, "-b", bid, "program_status"])
                proc = run_json([*prefix, "block", "call", "-s", session, "-b", bid, "process"])
                records = (ps or {}).get("records", [])
                ex = (proc or {}).get("last_exit")
                if records:
                    rec = records[-1]
                    state = str(rec.get("state", "?"))
                    kind = rec.get("kind")
                    app = str(rec.get("effective_app") or rec.get("app") or "-")
                    msg = str(rec.get("msg") or rec.get("title") or "")
                    updated_at = rec.get("updated_at")
                    record_id = rec.get("id")
                    running = ex is None and state in ("working", "blocked")
                else:
                    kind = None
                    updated_at = None
                    record_id = None
                    if ex is not None:
                        state = f"exit:{ex.get('exit_code')}"
                        running = False
                    else:
                        state = "running"
                        running = True
                    app = "-"
                    msg = "(no OSC 7501)"
                out["workers"].append(
                    {
                        "tab": wlabel,
                        "window_id": win.get("window_id"),
                        "blocks_in_window": blocks_in_window,
                        "block_id": bid,
                        "short_id": bid[-6:],
                        "record_id": record_id,
                        "state": state,
                        "kind": kind,
                        "app": app,
                        "msg": msg,
                        "updated_at": updated_at,
                        "age": format_age(updated_at),
                        "running": running,
                        "exit_code": ex.get("exit_code") if isinstance(ex, dict) else None,
                    }
                )
    return out


def capture_block(session: str, block_id: str, host: str | None = None) -> str | None:
    """A block's screen and scrollback as text, or None if Rex could not give it."""
    res = subprocess.run([*rex_prefix(host), "capture", "-s", session, "-b", block_id, "--trim"],
                         capture_output=True, text=True)
    return res.stdout if res.returncode == 0 else None


def close_window(session: str, window_id: str, host: str | None = None) -> bool:
    res = subprocess.run([*rex_prefix(host), "window", "close", "-s", session, window_id], capture_output=True, text=True)
    return res.returncode == 0


def rex_command(
    worker: list[str], *, name: str, host: str | None = None, session: str | None = None, cwd: str | None = None
) -> list[str]:
    """The command that opens a Rex tab running worker."""
    cmd = [*rex_prefix(host), "window", "new"]
    if session:
        cmd += ["--session", session]
    if cwd:
        cmd += ["--cwd", cwd]
    return [*cmd, "--keep-open", "--focus=false", "--json", name, "--", *worker]


def launch_rex(worker: list[str], *, host: str | None = None, session: str | None = None, **options) -> dict[str, Any]:
    """Start worker in a Rex tab; returns its block id and the command that waits on it."""
    out = launch(rex_command(worker, host=host, session=session, **options))
    blocks = out.get("block_ids") or []
    if not blocks:
        raise LaunchError(f"worker started, but rex returned no block id: {out}")
    wait = [*rex_prefix(host), "wait"]
    if session:
        wait += ["--session", session]
    return {"id": blocks[0], "window_id": out.get("window_id"), "wait_command": [*wait, "--json", blocks[0]]}
