"""Tests for OSC 7577 (Program Resume Protocol) reports."""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from afo import osc  # noqa: E402
from afo.events import HARNESSES, parse_line, resume_argv  # noqa: E402

STREAM = str(ROOT / "bin/afo-osc7501-stream")
TOKEN = "dummy-token-replace-me"  # the token of the spec's examples
SID = "0199a213-81c0-7800-8aa1-bbab2a035a53"
REPORT = re.compile(r"\x1b\]7577;([a-z]+=[A-Za-z0-9_.,+/=-]*(?::[a-z]+=[A-Za-z0-9_.,+/=-]*)*):mac=([0-9a-f]{64})\x1b\\")

STREAMS = {
    "claude": ([{"type": "system", "subtype": "init", "session_id": SID, "model": "m"}],
               {"type": "result", "subtype": "success"}, ["claude", "--resume", SID]),
    "codex": ([{"type": "thread.started", "thread_id": SID}],
              {"type": "turn.completed"}, ["codex", "exec", "resume", SID]),
    "agy": ([{"event": "init", "conversation_id": SID, "init": {"cwd": "/x"}}],
            {"event": "result", "result": {"conversation_id": SID, "status": "SUCCESS", "response": "ok"}},
            ["agy", "--resume", SID]),
    "opencode": ([{"type": "step_start", "sessionID": "ses_1aB", "part": {"type": "step-start"}}] * 2,
                 {"type": "step_finish", "sessionID": "ses_1aB", "part": {"reason": "stop"}},
                 ["opencode", "--session", "ses_1aB"]),
}


def decode(value: str) -> list[str]:
    return [base64.b64decode(part, validate=True).decode() for part in value.split(",")]


class FormatTest(unittest.TestCase):
    def test_spec_vectors(self) -> None:
        nvim = ["nvim", "-S", "/home/user/.local/state/nvim/sessions/8f2c1d.vim"]
        for pid, argv, cwd, body, mac in (
            (74877, nvim, None,
             "argv=bnZpbQ==,LVM=,L2hvbWUvdXNlci8ubG9jYWwvc3RhdGUvbnZpbS9zZXNzaW9ucy84ZjJjMWQudmlt",
             "9dbb99bfb856749a87563839d7ce9062818d78cf25909db93f309e0cd3b1909b"),
            (74877, None, None, "clear=1", "c30603369f98fef581a4098be889175b0c74f0641e49f8b25f4326cb38f97c93"),
            (74877, ["lazygit"], "/home/user/src/project", "argv=bGF6eWdpdA==:cwd=L2hvbWUvdXNlci9zcmMvcHJvamVjdA==",
             "35cb909805c380336efd3689a125acc774a9dec8422a1d21492ebec06ca758e1"),
            (90412, ["resume-wrap", "ssh", "devbox"], None, "argv=cmVzdW1lLXdyYXA=,c3No,ZGV2Ym94",
             "e76149d0ba54a83570ffab0583867dacdfa23928ba9d18604f0badea88b62b65"),
        ):
            with self.subTest(argv=argv):
                self.assertEqual(osc.format_osc7577(argv, token=TOKEN, pid=pid, timestamp=1795543200, cwd=cwd),
                                 f"\x1b]7577;pid={pid}:time=1795543200:{body}:mac={mac}\x1b\\")

    def test_unreportable_commands_are_rejected(self) -> None:
        for argv, cwd in (([], None), ([""], None), (["-x"], None), (["./run.sh"], None), (["a/b"], None),
                          (["a", "b\nc"], None), (["a", "\x9b"], None), (["a", "\udc80"], None),
                          (["a"] * 65, None), (["a", "b" * 2048], None), (["a"], "project"), (["a"], "/a\x1b")):
            with self.subTest(argv=argv[:2], cwd=cwd), self.assertRaises(ValueError):
                osc.format_osc7577(argv, token=TOKEN, pid=1, timestamp=1, cwd=cwd)
        # Empty arguments and shell syntax are plain text.
        report = osc.format_osc7577(["/bin/a", "", "$(x); é"], token=TOKEN, pid=1, timestamp=1)
        self.assertEqual(decode(re.search("argv=([^:]*)", report)[1]), ["/bin/a", "", "$(x); é"])

    def test_emit_needs_a_valid_token(self) -> None:
        for token in (None, "", "short", "x" * 65, TOKEN + "\n", TOKEN + ":"):
            out = io.StringIO()
            with self.subTest(token=token), mock.patch.dict(os.environ):
                os.environ.pop(osc.RESUME_TOKEN_ENV, None)
                if token is not None:
                    os.environ[osc.RESUME_TOKEN_ENV] = token
                self.assertFalse(osc.emit_osc7577(["a"], stream=out))
                self.assertEqual(out.getvalue(), "")
        with mock.patch.dict(os.environ, {"OSC7577_TOKEN": TOKEN}):
            self.assertTrue(osc.emit_osc7577(["a"], stream=out))
        self.assertRegex(out.getvalue(), REPORT)


class SessionTest(unittest.TestCase):
    def session(self, harness: str, event: dict) -> str | None:
        (parsed,) = parse_line(harness, json.dumps(event))
        self.assertEqual(parsed.kind, "init")
        return parsed.session_id

    def test_extraction(self) -> None:
        for harness, (start, _, argv) in STREAMS.items():
            with self.subTest(harness=harness):
                self.assertEqual(resume_argv(harness, self.session(harness, start[0])), argv)
        self.assertEqual(self.session("agy", STREAMS["claude"][0][0]), SID)
        self.assertEqual(self.session("opencode", {"type": "step_start", "part": {"sessionID": "ses_2"}}), "ses_2")

    def test_unsafe_ids_are_dropped(self) -> None:
        for bad in (None, "", 7, ["a"], "--dangerously-skip-permissions", "a b", "a\n", "a;b", "../a", "x" * 129):
            with self.subTest(bad=bad):
                self.assertIsNone(self.session("codex", {"type": "thread.started", "thread_id": bad}))
                if bad is None or isinstance(bad, str):
                    self.assertIsNone(resume_argv("codex", bad))

    def test_other_harnesses_have_no_command(self) -> None:
        for harness in set(HARNESSES) - set(STREAMS):
            self.assertIsNone(resume_argv(harness, SID))


class StreamTest(unittest.TestCase):
    def run_stream(self, harness: str, events: list, *argv: str, token: str | None = TOKEN, code: int = 0,
                   cwd: str | None = None, **extra: str) -> str:
        env = {k: v for k, v in os.environ.items() if k != "OSC7577_TOKEN" and not k.startswith("AFO_")}
        if token:
            env["OSC7577_TOKEN"] = token
        with subprocess.Popen([sys.executable, STREAM, "--harness", harness, *argv], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=cwd,
                              env={**env, **extra}) as proc:
            out, err = proc.communicate("".join(json.dumps(e) + "\n" for e in events), timeout=30)
        self.assertEqual((proc.returncode, err), (code, ""))
        self.assertNotIn(TOKEN, out)
        self.pid = proc.pid
        return out

    def reports(self, out: str) -> list[dict[str, str]]:
        """Verify and parse every report, as a terminal would."""
        found = REPORT.findall(out)
        self.assertEqual(len(found), out.count("\x1b]7577;"))
        parsed = []
        for body, mac in found:
            self.assertEqual(mac, hashlib.sha256(f"{body}:{TOKEN}".encode()).hexdigest())
            fields = dict(pair.split("=", 1) for pair in body.split(":"))
            self.assertEqual(int(fields["pid"]), self.pid)
            self.assertLess(abs(int(fields["time"]) - time.time()), 60)
            parsed.append(fields)
        return parsed

    def test_reports_once_then_clears(self) -> None:
        with tempfile.TemporaryDirectory() as cwd:
            for harness, (start, end, argv) in STREAMS.items():
                with self.subTest(harness=harness):
                    first, last = self.reports(self.run_stream(harness, [*start, end], "--emit-resume", cwd=cwd))
                    self.assertEqual(decode(first["argv"]), argv)
                    self.assertEqual(decode(first["cwd"]), [os.path.realpath(cwd)])
                    self.assertEqual(last["clear"], "1")
                    self.assertNotIn("argv", last)

    def test_interrupted_and_failed_agents_stay_resumable(self) -> None:
        start = STREAMS["codex"][0]
        for events, code in ((start, 0), ([*start, {"type": "turn.failed"}], 1)):
            (report,) = self.reports(self.run_stream("codex", events, "--emit-resume", code=code))
            self.assertIn("argv", report)

    def test_new_session_is_reported(self) -> None:
        events = [{"type": "thread.started", "thread_id": i} for i in ("a", "b")]
        found = self.reports(self.run_stream("codex", events, "--emit-resume"))
        self.assertEqual([decode(r["argv"])[-1] for r in found], ["a", "b"])

    def test_opt_in(self) -> None:
        start, end, _ = STREAMS["claude"]
        for extra, expected in (({}, 0), ({"AFO_EMIT_RESUME": "0"}, 0), ({"AFO_EMIT_RESUME": "1"}, 2)):
            self.assertEqual(len(self.reports(self.run_stream("claude", [*start, end], **extra))), expected)

    def test_no_interference(self) -> None:
        """Without reports, output is byte for byte what it is without the option."""
        for harness, (start, end, _) in STREAMS.items():
            for color in ("--color=always", "--color=never"):
                with self.subTest(harness=harness, color=color):
                    plain = self.run_stream(harness, [*start, end], color)
                    self.assertIn("\x1b]7501;", plain)
                    self.assertNotIn("7577;", plain)
                    self.assertEqual(self.run_stream(harness, [*start, end], color, "--emit-resume", token=None), plain)
                    self.assertEqual(
                        REPORT.sub("", self.run_stream(harness, [*start, end], color, "--emit-resume")), plain)


if __name__ == "__main__":
    unittest.main()
