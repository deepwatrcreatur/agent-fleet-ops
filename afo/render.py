"""Semantic ANSI theme and terminal-width helpers shared by the board and worker panes."""
from __future__ import annotations

import os
import shutil
import sys
from typing import TextIO

from afo.events import AgentEvent
from afo.osc import CONTROLS

COLOR_MODES = ("auto", "always", "never")

# Event kind -> (SGR code of the leading badge or first line, SGR code of the rest).
# Kinds not listed here, notably assistant prose, keep the default foreground.
WORKER_THEME = {
    "init": ("2;36", "2;36"),
    "info": ("2", "2"),
    "tool": ("1;36", "2"),
    "edit": ("1;32", "2"),
    "think": ("2;3", "2;3"),
    "blocked": ("1;7;31", "1;31"),
    "done": ("32", ""),  # what follows the summary line is the agent's final answer
    "error": ("1;31", "1;31"),
}
BADGE_KINDS = ("tool", "edit", "blocked")


def use_color(mode: str, stream: TextIO | None = None) -> bool:
    """Resolve a --color mode; `auto` means a TTY without NO_COLOR, and `always` overrides both."""
    if mode == "always":
        return True
    if mode == "never" or os.environ.get("NO_COLOR") is not None:
        return False
    return (stream or sys.stdout).isatty()


def terminal_width(low: int = 60, high: int = 110, default: int = 94) -> int:
    return max(low, min(high, shutil.get_terminal_size((default, 24)).columns))


def style(text: str, code: str, enabled: bool) -> str:
    return f"\x1b[{code}m{text}\x1b[0m" if enabled else text


def pad_styled(raw: str, width: int, styled: str) -> str:
    """Pad styled to width columns, measured on its unstyled text raw."""
    return styled + " " * max(0, width - len(raw))


def color_state(state: str, enabled: bool) -> str:
    s = state.lower()
    if s in ("blocked", "error", "failed") or (s.startswith("exit:") and s != "exit:0"):
        return style(state, "1;31", enabled)
    if s in ("working", "in_progress", "running", "leased"):
        return style(state, "1;33", enabled)
    if s in ("done", "closed", "exit:0", "succeeded"):
        return style(state, "32", enabled)
    if s in ("open", "queued"):
        return style(state, "36", enabled)
    return style(state, "2", enabled)


def color_agent(name: str, enabled: bool) -> str:
    n = name.lower()
    if "claude" in n:
        return style(name, "35", enabled)
    if "codex" in n:
        return style(name, "34", enabled)
    if "agy" in n:
        return style(name, "36", enabled)
    if "opencode" in n:
        return style(name, "32", enabled)
    return name


def sanitize_text(text: str) -> str:
    """Blank out terminal controls in untrusted text, keeping its line breaks."""
    return "\n".join(CONTROLS.sub(" ", part) for part in text.split("\n"))


def render_worker_line(event: AgentEvent, color: bool = False) -> str:
    """Render an event for a worker pane.

    Styling never changes the visible text, and every line closes its own styles, so
    whatever is written next (such as an OSC sequence) starts from a clean state.
    """
    text = sanitize_text(event.text)
    if not color or event.kind not in WORKER_THEME:
        return text
    lead, rest = WORKER_THEME["error"] if event.failed else WORKER_THEME[event.kind]

    def paint(part: str, code: str) -> str:
        return style(part, code, bool(code and part.strip()))

    first, *others = text.split("\n")
    head, detail = first, ""
    if event.kind in BADGE_KINDS and ": " in first:  # "Read: path" -> badge "Read:", detail " path"
        cut = first.index(": ") + 1
        head, detail = first[:cut], first[cut:]
    return "\n".join([paint(head, lead) + paint(detail, rest), *(paint(line, rest) for line in others)])
