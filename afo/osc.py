"""Encoding of terminal status records: OSC 7501 (Program Status Protocol).

Everything that reaches the terminal goes through `format_osc`, whose fields must already
be plain tokens: free text is base64-encoded by `b64_clean`, identifiers are validated.
Other key=value record types can share these helpers.
"""
from __future__ import annotations

import base64
import re
import sys
from typing import Iterable, TextIO

SEGMENT = re.compile(r"[A-Za-z0-9_.+-]{1,32}")
CONTROLS = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]+")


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


def format_osc(code: int, pairs: Iterable[tuple[str, object]]) -> str:
    """Frame already-safe key=value pairs as one OSC sequence."""
    return f"\x1b]{code};{':'.join(f'{key}={value}' for key, value in pairs)}\x1b\\"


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
