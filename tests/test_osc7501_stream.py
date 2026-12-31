import base64
import json
from pathlib import Path
import re
import runpy
import subprocess
import sys
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "bin/afo-osc7501-stream"
parse = runpy.run_path(str(SCRIPT))["parse_line"]
OSC = re.compile(r"\x1b\]7501;([a-zA-Z0-9_.,+/=:\-]+)\x1b\\")


class StreamTests(unittest.TestCase):
    def stream(self, harness, *lines, code=0, title="Test ✓"):
        source = "".join((line if isinstance(line, str) else json.dumps(line)) + "\n" for line in lines)
        proc = subprocess.run([sys.executable, str(SCRIPT), "--harness", harness,
                               "--title", title, "--id", "repo/a+b.1_-"],
                              input=source, text=True, capture_output=True)
        self.assertEqual(proc.returncode, code, proc.stderr)
        self.assertNotRegex(OSC.sub("", proc.stdout), r"[\x00-\x09\x0b-\x1f\x7f-\x9f]")
        records = []
        for body in OSC.findall(proc.stdout):
            fields = dict(pair.split("=", 1) for pair in body.split(":"))
            self.assertEqual(fields["app"], harness)
            self.assertEqual(fields["id"], "repo/a+b.1_-")
            self.assertIn(fields["state"], ("working", "blocked", "done", "error"))
            self.assertEqual("kind" in fields, fields["state"] == "blocked")
            for key, limit in (("msg", 2048), ("title", 192)):
                raw = base64.b64decode(fields[key], validate=True)
                self.assertLessEqual(len(raw), limit)
                fields[key] = raw.decode()
                self.assertNotRegex(fields[key], r"[\x00-\x1f\x7f-\x9f]")
            records.append(fields)
        self.assertEqual(records[0]["state"], "working")
        return records

    def test_claude_agy(self):
        for harness in ("claude", "agy"):
            records = self.stream(harness, {"type": "system", "subtype": "init"},
                {"type": "assistant", "message": {"content": [
                    {"type": "text", "text": "hello"},
                    {"type": "tool_use", "name": "Read", "input": {"file_path": "a"}}]}},
                {"type": "result", "subtype": "success"})
            self.assertEqual([r["msg"] for r in records[2:4]], ["hello", "Read: a"])
            self.assertEqual(records[-1]["state"], "done")

    def test_codex(self):
        records = self.stream("codex", {"type": "thread.started", "thread_id": "abc"},
            {"type": "item.started", "item": {"type": "command_execution", "command": "ls"}},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}},
            {"type": "turn.completed", "usage": {"output_tokens": 5}})
        self.assertEqual([r["msg"] for r in records[2:]], ["cmd: ls", "ok", "Completed (output_tokens=5)"])

    def test_opencode(self):
        records = self.stream("opencode", {"type": "step_start"},
            {"type": "text", "part": {"text": "plan"}},
            {"type": "tool_use", "part": {"tool": "read", "state": {"title": "file"}}},
            {"type": "step_finish", "part": {"reason": "tool-calls"}},
            {"type": "step_finish", "part": {"reason": "stop"}})
        self.assertEqual([r["state"] for r in records], ["working"] * 5 + ["done"])
        self.assertEqual(records[3]["msg"], "read: file")

    def test_copilot(self):
        records = self.stream("copilot", "hello",
            {"type": "tool.execution_start", "data": {"toolName": "shell"}},
            {"method": "session/update", "params": {"update": {
                "sessionUpdate": "agent_message_chunk", "content": {"text": "ok"}}}})
        self.assertEqual([r["msg"] for r in records[1:-1]], ["hello", "shell", "ok"])

    def test_deepseek(self):
        records = self.stream("deepseek", ": heartbeat", "plain",
            'data: {"choices":[{"delta":{"content":"世界"}}]}',
            {"choices": [{"message": {"content": "answer"}, "finish_reason": "stop"}]},
            "data: [DONE]")
        self.assertEqual([r["msg"] for r in records[1:]], ["plain", "世界", "answer", "Completed"])

    def test_blocked_at_eof(self):
        for harness, event, kind in [
            ("claude", {"type": "control_request", "request": {"subtype": "can_use_tool"}}, "permission"),
            ("agy", {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": "AskUserQuestion"}]}}, "question"),
            ("codex", {"method": "item/commandExecution/requestApproval"}, "permission"),
            ("opencode", {"type": "permission.asked"}, "permission"),
            ("copilot", {"method": "session/request_permission"}, "permission"),
            ("copilot", "Allow tool? [y/n]", "permission"),
            ("deepseek", "Please sign in", "auth"),
            ("generic", {"state": "blocked", "kind": "question"}, "question"),
        ]:
            with self.subTest(harness=harness):
                self.assertEqual(self.stream(harness, event)[-1]["kind"], kind)

    def test_errors(self):
        for harness, event in [
            ("codex", {"type": "turn.failed", "error": {"message": "failed"}}),
            ("claude", {"type": "result", "is_error": True}),
            ("agy", {"type": "result", "subtype": "error"}),
            ("opencode", {"type": "error", "error": {"data": {"message": "failed"}}}),
            ("copilot", {"type": "session.error"}),
            ("deepseek", 'data: {"error":{"message":"failed"}}'),
            ("generic", {"error": "failed"}),
        ]:
            with self.subTest(harness=harness):
                records = self.stream(harness, event, "data: [DONE]", code=1)
                self.assertEqual(records[-1]["state"], "error")

    def test_malformed(self):
        for harness in ("claude", "agy", "codex", "opencode", "copilot", "deepseek", "generic"):
            self.assertEqual(list(parse(harness, "{bad")), [("working", "{bad", None)])
            for line in ('[]', '{"type":"assistant","message":null}', '{"type":"item.completed","item":7}'):
                list(parse(harness, line))

    def test_clean_and_truncate(self):
        records = self.stream("generic", {"msg": "é\x00x\x1b]7501;state=error\x07\x85!"},
                              "λ" * 150, title="😀" * 60)
        self.assertEqual(records[1]["msg"], "é x ]7501;state=error !")
        self.assertEqual(records[1]["title"], "😀" * 47 + "...")
        self.assertEqual(records[2]["msg"], "λ" * 117 + "...")
        self.assertEqual(records[-1]["state"], "done")

    def test_invalid_fields(self):
        # Empty --id "" is valid and emits the OSC 7501 root record (tested in test_herdr_backend.py).
        for flag, value in [("--id", x) for x in ("a//b", "a:b", "é", "x" * 33,
                            "x/" * 8 + "x", "/".join(["a" * 32] * 4))] + [("--app", "a:b")]:
            proc = subprocess.run([sys.executable, str(SCRIPT), flag, value], input=b"", capture_output=True)
            self.assertEqual(proc.returncode, 2)
            self.assertFalse(proc.stdout)
