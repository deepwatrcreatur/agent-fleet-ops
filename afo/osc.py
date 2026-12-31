"""Encoding of terminal records: OSC 7501 (Program Status) and OSC 7577 (Program Resume).

Everything that reaches the terminal goes through `format_osc`, whose fields must already
be plain tokens: free text is base64-encoded by `b64_clean`, identifiers are validated.
OSC 7577 reports are also authenticated, with a token that the terminal supplies.
"""
from __future__ import annotations

import base64
import hashlib
import os
import re
import sys
import time
from typing import Iterable, Sequence, TextIO

SEGMENT = re.compile(r"[A-Za-z0-9_.+-]{1,32}")
CONTROLS = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]+")
RESUME_TOKEN_ENV = "OSC7577_TOKEN"
RESUME_TOKEN = re.compile(r"[A-Za-z0-9_-]{22,64}")
# What every terminal has to accept; it may ignore anything larger.
MAX_RESUME_BYTES = 2048
MAX_RESUME_ARGS = 64


def b64_clean(text: str, max_len: int = 120, max_bytes: int = 2048) -> str:
    """Blank out control characters, truncate, and base64-encode free text."""
    clean = CONTROLS.sub(" ", text).strip()
    if len(clean) > max_len:
        clean = clean[: max_len - 3] + "..."
    data = clean.encode()
    if len(data) > max_bytes:
        data = data[:max_bytes - 3].decode("utf-8", "ignore").encode() + b"..."
    return base64.b64encode(data).decode("ascii")


def validate_segment(value: str, field: str = "segment") -> str:
    """Return value if it is a valid token (1-32 of A-Z a-z 0-9 _ . + -), else raise ValueError."""
    if not SEGMENT.fullmatch(value):
        raise ValueError(f"invalid OSC 7501 {field}")
    return value


def validate_id(value: str) -> str:
    """Return value if it is a valid record id: '' (the root record) or up to 8 `/`-joined segments."""
    if value:
        segments = value.split("/")
        if len(value) > 128 or len(segments) > 8 or not all(map(SEGMENT.fullmatch, segments)):
            raise ValueError("invalid OSC 7501 id")
    return value


def format_body(pairs: Iterable[tuple[str, object]]) -> str:
    return ":".join(f"{key}={value}" for key, value in pairs)


def format_osc(code: int, pairs: Iterable[tuple[str, object]]) -> str:
    """Frame already-safe key=value pairs as one OSC sequence."""
    return f"\x1b]{code};{format_body(pairs)}\x1b\\"


def format_osc7501(
    state: str,
    msg: str,
    *,
    record_id: str,
    app: str,
    title: str,
    kind: str | None = None,
    progress: int | None = None,
) -> str:
    """Build one status record; raises ValueError if a non-text field is not a valid token."""
    pairs: list[tuple[str, object]] = [
        ("state", validate_segment(state, "state")),
        ("app", validate_segment(app, "app")),
        ("title", b64_clean(title, 60, 192)),
        ("msg", b64_clean(msg, 120)),
    ]
    if record_id:
        pairs.append(("id", validate_id(record_id)))
    if kind:
        pairs.append(("kind", validate_segment(kind, "kind")))
    if progress is not None and 0 <= progress <= 100:
        pairs.append(("progress", progress))
    return format_osc(7501, pairs)


def emit_osc7501(state: str, msg: str, *, stream: TextIO | None = None, **fields) -> None:
    """Write one status record (see `format_osc7501`) to stream, by default stdout."""
    stream = stream or sys.stdout
    stream.write(format_osc7501(state, msg, **fields))
    stream.flush()


def b64_exact(text: str) -> str:
    """Base64-encode text that must arrive unaltered; raises ValueError if OSC 7577 cannot carry it."""
    if CONTROLS.search(text):
        raise ValueError("OSC 7577 text contains a control character")
    return base64.b64encode(text.encode()).decode("ascii")


def resume_token() -> str | None:
    """The token this terminal supplied, or None if it does not support OSC 7577."""
    token = os.environ.get(RESUME_TOKEN_ENV, "")
    return token if RESUME_TOKEN.fullmatch(token) else None


def resume_mac(body: str, token: str) -> str:
    """Authenticate a report body. The spec defines a plain SHA-256 with the token last, not an HMAC."""
    return hashlib.sha256(f"{body}:{token}".encode()).hexdigest()


def format_osc7577(
    argv: Sequence[str] | None,
    *,
    token: str,
    pid: int,
    timestamp: int,
    cwd: str | None = None,
) -> str:
    """Build one report that argv resumes process pid or, if argv is None, that nothing does.

    Raises ValueError for a command that a terminal would reject or might be unable to hold.
    """
    pairs: list[tuple[str, object]] = [("pid", pid), ("time", timestamp)]
    if argv is None:
        pairs.append(("clear", 1))
    else:
        program = argv[0] if argv else ""
        if not program or program.startswith("-") or ("/" in program and not program.startswith("/")):
            raise ValueError("OSC 7577 program must be a bare command name or an absolute path")
        if len(argv) > MAX_RESUME_ARGS:
            raise ValueError("OSC 7577 command has too many arguments")
        pairs.append(("argv", ",".join(map(b64_exact, argv))))
        if cwd is not None:
            if not cwd.startswith("/"):
                raise ValueError("OSC 7577 cwd must be an absolute path")
            pairs.append(("cwd", b64_exact(cwd)))
    pairs.append(("mac", resume_mac(format_body(pairs), token)))
    report = format_osc(7577, pairs)
    if len(report) > MAX_RESUME_BYTES:
        raise ValueError("OSC 7577 report is too long")
    return report


def emit_osc7577(argv: Sequence[str] | None, *, cwd: str | None = None, stream: TextIO | None = None) -> bool:
    """Report how to resume this process (see `format_osc7577`), by default on stdout.

    Writes nothing and returns False if the terminal supplied no token.
    """
    token = resume_token()
    if token is None:
        return False
    stream = stream or sys.stdout
    stream.write(format_osc7577(argv, token=token, pid=os.getpid(), timestamp=int(time.time()), cwd=cwd))
    stream.flush()
    return True
