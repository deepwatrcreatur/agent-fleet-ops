"""Adapters for the terminal runtimes and the work queue, plus what they share."""
from __future__ import annotations

import datetime as dt
import json
import shutil
import subprocess
from typing import Any

LAUNCH_TIMEOUT = 60


class LaunchError(Exception):
    pass


def launch(cmd: list[str]) -> dict[str, Any]:
    """Run a command that starts a worker and answers with a JSON object."""
    if not shutil.which(cmd[0]):
        raise LaunchError(f"{cmd[0]} not in PATH")
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=LAUNCH_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise LaunchError(f"{cmd[0]} did not answer in {LAUNCH_TIMEOUT}s; the worker may still have started") from None
    if res.returncode != 0:
        raise LaunchError(f"{cmd[0]} failed ({res.returncode}): {(res.stderr or res.stdout).strip()}")
    try:
        out = json.loads(res.stdout)
    except json.JSONDecodeError:
        out = None
    if not isinstance(out, dict):
        raise LaunchError(f"worker started, but {cmd[0]} printed unexpected output: {res.stdout.strip()!r}")
    return out


def format_age(iso_ts: str | None) -> str:
    if not iso_ts:
        return "-"
    try:
        # Handle Go/RFC3339 fractional nanoseconds by trimming >6 fractional digits
        cleaned = iso_ts.replace("Z", "+00:00")
        if "." in cleaned:
            head, tail = cleaned.split(".", 1)
            tz_idx = max(tail.find("+"), tail.find("-"))
            if tz_idx != -1:
                frac, tz = tail[:tz_idx], tail[tz_idx:]
                cleaned = f"{head}.{frac[:6]}{tz}"
        parsed = dt.datetime.fromisoformat(cleaned)
        delta = max(0, int((dt.datetime.now(dt.timezone.utc) - parsed.astimezone(dt.timezone.utc)).total_seconds()))
        if delta < 60:
            return f"{delta}s"
        if delta < 3600:
            return f"{delta // 60}m{delta % 60:02d}s"
        return f"{delta // 3600}h{(delta % 3600) // 60:02d}m"
    except ValueError:
        return "-"
