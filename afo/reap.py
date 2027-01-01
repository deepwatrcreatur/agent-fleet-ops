"""Reap finished afo-run worker windows: save each transcript, then close the window.

`afo-run` opens Rex windows with `--keep-open`, so a finished worker's window
stays until someone closes it. A window is reaped only when all of these hold:

- its label is afo-run's `<bead>-<harness>` (a window someone named by hand,
  or a Board, is never touched);
- its OSC 7501 record id, which afo-run sets to `<repo>/<bead>`, names the
  same bead as the label (so `afo-run --bead X --name <other-bead>-claude`
  is judged by nothing and kept);
- it holds exactly one block, so closing it closes nothing else;
- that block's process has exited (Rex reports a `last_exit`);
- the bead is `closed` in one of the queues given (a bead that is missing,
  open, blocked or deferred keeps its window). The worker's own repo's queue
  is used when it was given; otherwise the id must have one status across
  the queues, so the same id in two repos is never conflated.

The transcript is written before the close, and a window whose transcript
could not be written stays open. See docs/board-reap.md.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Callable

from afo.events import HARNESSES

# A beads-q id: prefix, hyphen, hash, and optional .N child suffixes (afo-koi, router-k9d.7).
BEAD_RE = re.compile(r"[a-z][a-z0-9]*-[a-z0-9]+(?:\.[0-9]+)*")


def default_transcript_dir() -> Path:
    state = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    return Path(state) / "afo" / "transcripts"


def parse_label(label: str) -> tuple[str, str] | None:
    """The (bead, harness) an afo-run window label names, or None for any other label."""
    for harness in HARNESSES:
        suffix = "-" + harness
        if label.endswith(suffix):
            bead = label[: -len(suffix)]
            if BEAD_RE.fullmatch(bead):
                return bead, harness
    return None


def bead_statuses(queues: list[dict[str, Any]]) -> dict[str, dict[str, str]]:
    """bead id -> {queue repo: status}, so the same id in two queues is not conflated."""
    out: dict[str, dict[str, str]] = {}
    for q in queues:
        for b in q.get("beads", []):
            if b.get("id"):
                out.setdefault(str(b["id"]), {})[str(q.get("repo") or "")] = str(b["status"])
    return out


def bead_status(statuses: dict[str, dict[str, str]], repo: str, bead: str) -> tuple[str | None, str]:
    """(status, why) for the worker's bead: its own repo's queue first, else an unambiguous match."""
    by_repo = statuses.get(bead) or {}
    if repo in by_repo:
        return by_repo[repo], ""
    found = set(by_repo.values())
    if len(found) > 1:
        return None, f"bead {bead} has different statuses in the queues given"
    return (found.pop() if found else None), ""


def decide(worker: dict[str, Any], statuses: dict[str, dict[str, str]]) -> tuple[str, str]:
    """('reap' | 'keep', reason) for one worker window."""
    parsed = parse_label(str(worker.get("tab", "")))
    if not parsed:
        return "keep", "not an afo-run <bead>-<harness> window"
    bead, _ = parsed
    # GOTCHA: a label can be set by hand with `afo-run --name`, so it is only a claim.
    # WHY: the record id afo-run emits carries the bead it was really launched with.
    repo, _, record_bead = str(worker.get("record_id") or "").rpartition("/")
    if not repo or record_bead != bead:
        return "keep", f"worker's status record does not name bead {bead}"
    if worker.get("blocks_in_window", 1) != 1:
        return "keep", "window holds more than one block"
    if worker.get("running") or worker.get("exit_code") is None:
        return "keep", "process has not exited"
    status, why = bead_status(statuses, repo, bead)
    if why:
        return "keep", why
    if status is None:
        return "keep", f"bead {bead} is not in the queues given"
    if status != "closed":
        return "keep", f"bead {bead} is {status}"
    return "reap", f"exited {worker['exit_code']}, bead {bead} closed"


def plan(sessions: list[dict[str, Any]], queues: list[dict[str, Any]]) -> list[dict[str, Any]]:
    statuses = bead_statuses(queues)
    decisions = []
    for s in sessions:
        if s.get("error"):
            continue
        for w in s["workers"]:
            action, reason = decide(w, statuses)
            parsed = parse_label(str(w.get("tab", "")))
            decisions.append({
                "session": s["session"],
                "host": s.get("host", "local"),
                "tab": w["tab"],
                "bead": parsed[0] if parsed else None,
                "block_id": w["block_id"],
                "window_id": w.get("window_id"),
                "short_id": w.get("short_id", w["block_id"][-6:]),
                "action": action,
                "reason": reason,
            })
    return decisions


def save_transcript(text: str, directory: Path, session: str, name: str) -> Path:
    """Write a transcript (0600, in 0700 directories) without overwriting an earlier one."""
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", session) or "session"
    folder = directory / safe
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(folder, 0o700)
    for n in range(1000):
        path = folder / (f"{name}.txt" if n == 0 else f"{name}.{n}.txt")
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        return path
    raise OSError(f"too many transcripts named {name} in {folder}")


def reap(
    decisions: list[dict[str, Any]],
    *,
    capture: Callable[[dict[str, Any]], str | None],
    close: Callable[[dict[str, Any]], bool],
    transcript_dir: Path,
    dry_run: bool = False,
) -> list[dict[str, Any]]:
    """Carry out the plan. Returns one result per decision, with what was done."""
    results = []
    for d in decisions:
        r = dict(d)
        if d["action"] != "reap":
            r["result"] = "kept"
        elif dry_run:
            r["result"] = "would reap"
        elif not d.get("window_id"):
            r["result"], r["reason"] = "kept", "Rex reported no window id"
        else:
            text = capture(d)
            if not text or not text.strip():
                r["result"], r["reason"] = "kept", "transcript could not be read"
            else:
                try:
                    r["transcript"] = str(save_transcript(text, transcript_dir, d["session"], f"{d['tab']}-{d['short_id']}"))
                except OSError as exc:
                    r["result"], r["reason"] = "kept", f"transcript not saved: {exc}"
                else:
                    r["result"] = "reaped" if close(d) else "close failed"
        results.append(r)
    return results
