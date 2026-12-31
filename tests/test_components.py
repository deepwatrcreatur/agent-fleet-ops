"""Tests for the afo package: OSC encoding, color rendering, and typed events."""
from __future__ import annotations

import base64
import io
import json
import os
import pty
import re
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from afo import osc, render  # noqa: E402
from afo.events import HARNESSES, AgentEvent, parse_line  # noqa: E402

STREAM = str(ROOT / "bin/afo-osc7501-stream")
SGR = re.compile(r"\x1b\[[0-9;]*m")
OSC = re.compile(r"\x1b\]7501;([^\x1b]*)\x1b\\")

CODEX = [
    {"type": "thread.started", "thread_id": "abc"},
    {"type": "item.completed", "item": {"type": "reasoning", "text": "hmm"}},
    {"type": "item.started", "item": {"type": "command_execution", "command": "ls"}},
    {"type": "item.completed", "item": {"type": "command_execution", "command": "ls", "exit_code": 2}},
    {"type": "item.completed", "item": {"type": "file_change", "changes": [{"path": "a.py"}]}},
    {"type": "item.completed", "item": {"type": "agent_message", "text": "all \x1b[31mgood\nbye"}},
    {"method": "item/commandExecution/requestApproval", "message": "run: rm?"},
    {"type": "turn.completed"},
]


class OscTest(unittest.TestCase):
    def test_format(self) -> None:
        text = osc.format_osc7501("blocked", "a\x1b\\b", record_id="r/1", app="x", title="T", kind="auth", progress=5)
        title, msg = (base64.b64encode(raw).decode() for raw in (b"T", b"a \\b"))
        self.assertEqual(text, f"\x1b]7501;state=blocked:app=x:title={title}:msg={msg}:id=r/1:kind=auth:progress=5\x1b\\")
        root = osc.format_osc7501("done", "", record_id="", app="x", title="", progress=101)
        self.assertEqual(root, "\x1b]7501;state=done:app=x:title=:msg=\x1b\\")

    def test_emit_writes_to_stream(self) -> None:
        out = io.StringIO()
        osc.emit_osc7501("done", "m", stream=out, record_id="", app="x", title="t")
        self.assertEqual(out.getvalue(), osc.format_osc7501("done", "m", record_id="", app="x", title="t"))

    def test_validation(self) -> None:
        for good in ("", "a", "r/a+b.1_-", "/".join("abcdefgh")):
            self.assertEqual(osc.validate_id(good), good)
        for bad in ("a//b", "a:b", "a\n", "\x1b", "x" * 33, "/".join("abcdefghi")):
            with self.assertRaises(ValueError):
                osc.validate_id(bad)
        for bad in ("", "a/b", "a\x1b[0m"):
            with self.assertRaises(ValueError):
                osc.validate_segment(bad)

    def test_unsafe_fields_are_rejected(self) -> None:
        good = {"state": "working", "msg": "m", "record_id": "r", "app": "x", "title": "t"}
        for field in ("state", "record_id", "app", "kind"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                osc.format_osc7501(**{**good, field: "a:b=\x1b[1m"})


class RenderTest(unittest.TestCase):
    def test_use_color(self) -> None:
        tty, pipe = mock.Mock(isatty=lambda: True), io.StringIO()
        env = {k: v for k, v in os.environ.items() if k != "NO_COLOR"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual([render.use_color(m, tty) for m in render.COLOR_MODES], [True, True, False])
            self.assertEqual([render.use_color(m, pipe) for m in render.COLOR_MODES], [False, True, False])
            os.environ["NO_COLOR"] = "1"
            self.assertEqual([render.use_color(m, tty) for m in render.COLOR_MODES], [False, True, False])

    def test_board_helpers(self) -> None:
        self.assertEqual(render.color_state("exit:3", True), "\x1b[1;31mexit:3\x1b[0m")
        self.assertEqual(render.color_agent("codex", False), "codex")
        self.assertEqual(render.pad_styled("ab", 4, render.style("ab", "2", True)), "\x1b[2mab\x1b[0m  ")

    def test_worker_theme(self) -> None:
        for event, expected in (
            (AgentEvent("init", "working", "Start"), "\x1b[2;36mStart\x1b[0m"),
            (AgentEvent("tool", "working", "Read: a: b"), "\x1b[1;36mRead:\x1b[0m\x1b[2m a: b\x1b[0m"),
            (AgentEvent("tool", "working", "[cmd exit=1] x", failed=True), "\x1b[1;31m[cmd exit=1] x\x1b[0m"),
            (AgentEvent("edit", "working", "edited: a"), "\x1b[1;32medited:\x1b[0m\x1b[2m a\x1b[0m"),
            (AgentEvent("think", "working", "a\n\nb"), "\x1b[2;3ma\x1b[0m\n\n\x1b[2;3mb\x1b[0m"),
            (AgentEvent("blocked", "blocked", "Allow?", "permission"), "\x1b[1;7;31mAllow?\x1b[0m"),
            (AgentEvent("done", "done", "ok\nanswer"), "\x1b[32mok\x1b[0m\nanswer"),
            (AgentEvent("error", "error", "bad: x"), "\x1b[1;31mbad: x\x1b[0m"),
            (AgentEvent("text", "working", "note: hi"), "note: hi"),
        ):
            with self.subTest(kind=event.kind):
                self.assertEqual(render.render_worker_line(event, True), expected)
                self.assertEqual(render.render_worker_line(event, False), event.text)

    def test_untrusted_controls_never_survive(self) -> None:
        for kind in (*render.WORKER_THEME, "text"):
            event = AgentEvent(kind, "working", "a: \x1b]7501;state=error\x07\x9b1m\nb\x1b[2J")
            self.assertNotRegex(SGR.sub("", render.render_worker_line(event, True)), r"[\x00-\x09\x0b-\x1f\x7f-\x9f]")


class EventTest(unittest.TestCase):
    def kinds(self, harness: str, *lines) -> list[str]:
        return [e.kind for ln in lines for e in parse_line(harness, ln if isinstance(ln, str) else json.dumps(ln))]

    def test_kinds(self) -> None:
        self.assertEqual(self.kinds("codex", *CODEX),
                         ["init", "think", "tool", "tool", "edit", "text", "blocked", "done"])
        self.assertEqual(self.kinds("claude", {"type": "system", "subtype": "init"}, {"type": "assistant", "message": {
            "content": [{"type": "tool_use", "name": n} for n in ("Read", "Edit", "AskUserQuestion")]}},
            {"type": "result", "is_error": True}), ["init", "tool", "edit", "blocked", "error"])
        self.assertEqual(self.kinds("opencode", {"type": "step_finish", "part": {"reason": "tool-calls"}},
                                    {"type": "session.idle"}), ["info", "done"])
        self.assertEqual(self.kinds("copilot", {"params": {"update": {
            "sessionUpdate": "agent_thought_chunk", "content": {"text": "hm"}}}}), ["think"])
        self.assertEqual(self.kinds("generic", {"msg": "hi"}, {"type": "ping"}, {"x": 1}, "plain"),
                         ["text", "info", "info", "text"])

    def test_failed_tools_leave_the_agent_working(self) -> None:
        (event,) = parse_line("opencode", json.dumps(
            {"type": "tool_use", "part": {"tool": "bash", "state": {"status": "error"}}}))
        self.assertEqual((event.kind, event.state, event.failed), ("tool", "working", True))

    def test_chunks(self) -> None:
        delta = '{"choices":[{"delta":{"content":" x"},"finish_reason":"stop"}]}'
        self.assertEqual([e.chunk for e in parse_line("deepseek", "data: " + delta)], [True, False])
        self.assertEqual([e.chunk for e in parse_line("deepseek", delta)], [False, False])

    def test_every_harness_accepts_plain_text(self) -> None:
        for harness in HARNESSES:
            self.assertEqual(list(parse_line(harness, "hi\n")), [AgentEvent("text", "working", "hi")])


class WorkerPaneTest(unittest.TestCase):
    source = "".join(json.dumps(e) + "\n" for e in CODEX)

    def env(self, **extra: str) -> dict[str, str]:
        return {**{k: v for k, v in os.environ.items() if k != "NO_COLOR" and not k.startswith("AFO_")}, **extra}

    def pipe(self, *argv: str) -> str:
        res = subprocess.run([sys.executable, STREAM, "--harness", "codex", *argv], input=self.source,
                             capture_output=True, text=True, env=self.env())
        self.assertEqual(res.returncode, 0, res.stderr)
        return res.stdout

    def terminal(self, **extra: str) -> str:
        """Output of the stream adapter when its stdout is a TTY."""
        parent, child = pty.openpty()
        with subprocess.Popen([sys.executable, STREAM, "--harness", "codex"], stdin=subprocess.PIPE, stdout=child,
                              text=True, env=self.env(**extra)) as proc:
            os.close(child)
            proc.stdin.write(self.source)
            proc.stdin.close()
            out = b""
            try:
                while data := os.read(parent, 4096):
                    out += data
            except OSError:  # how Linux reports that the other end closed
                pass
            os.close(parent)
        return out.decode().replace("\r\n", "\n")

    def test_color_changes_neither_text_nor_records(self) -> None:
        plain, colored = self.pipe(), self.pipe("--color=always")
        self.assertNotRegex(plain, SGR)
        self.assertRegex(colored, SGR)
        self.assertEqual(SGR.sub("", colored), plain)
        self.assertEqual(OSC.findall(colored), OSC.findall(plain))
        # Records are written with all styles closed.
        for before in OSC.split(colored)[::2]:
            self.assertEqual(SGR.findall(before)[1::2], ["\x1b[0m"] * (len(SGR.findall(before)) // 2))
            self.assertEqual(len(SGR.findall(before)) % 2, 0)

    def test_auto_follows_terminal_and_no_color(self) -> None:
        self.assertEqual(self.terminal(), self.pipe("--color=always"))
        self.assertEqual(self.terminal(NO_COLOR="1"), self.pipe())

    def test_run_forwards_color(self) -> None:
        for argv, expected in (([], False), (["--color=always"], True)):
            res = subprocess.run([sys.executable, str(ROOT / "bin/afo-run"), "--backend", "rex", "--cmd", "true",
                                  "--dry-run", *argv], capture_output=True, text=True, env=self.env())
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual("--color=always" in res.stdout, expected)


if __name__ == "__main__":
    unittest.main()
