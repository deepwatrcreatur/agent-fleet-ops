"""Tests for the herdr-core (hc) backend: afo-run, afo-board --include-hc, and the stream adapter.

Fake `hc`/`rex` executables keep these hermetic. Set AFO_LIVE_HC=1 to also run a smoke
test that starts, observes and removes one short-lived terminal on the local hc core.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path

BIN = Path(__file__).resolve().parent.parent / "bin"
STREAM = str(BIN / "afo-osc7501-stream")

# Logs its argv, then answers from $FAKE_DIR/<tool>.json, keyed by argv prefix.
FAKE_TOOL = """#!{python}
import json, os, sys
root, tool, argv = os.environ["FAKE_DIR"], os.path.basename(sys.argv[0]), sys.argv[1:]
with open(os.path.join(root, tool + ".log"), "a") as fh:
    fh.write(json.dumps(argv) + "\\n")
with open(os.path.join(root, tool + ".json")) as fh:
    replies = json.load(fh)
for prefix, (code, out) in replies.items():
    if " ".join(argv).startswith(prefix):
        (sys.stderr if code else sys.stdout).write(out if isinstance(out, str) else json.dumps(out))
        sys.exit(code)
sys.exit(99)
"""


def terminal(address: str, **fields) -> dict:
    return {"address": address, "agent": "bash", "cwd": "/w", "name": f"n-{address}", "state": "live", **fields}


class FakeToolCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.bin = self.dir / "bin"
        self.bin.mkdir()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("AFO_")}
        self.env["FAKE_DIR"] = str(self.dir)
        self.env["PATH"] = f"{self.bin}{os.pathsep}{os.environ['PATH']}"

    def fake(self, tool: str, replies: dict) -> None:
        path = self.bin / tool
        path.write_text(FAKE_TOOL.format(python=sys.executable))
        path.chmod(0o755)
        (self.dir / f"{tool}.json").write_text(json.dumps(replies))

    def calls(self, tool: str) -> list[list[str]]:
        return [json.loads(ln) for ln in (self.dir / f"{tool}.log").read_text().splitlines()]

    def run_tool(self, name: str, *argv: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(BIN / name), *argv], capture_output=True, text=True, env=self.env, cwd=self.dir
        )

    def run_json(self, name: str, *argv: str) -> dict:
        res = self.run_tool(name, "--json", *argv)
        self.assertEqual(res.returncode, 0, res.stderr)
        return json.loads(res.stdout)


class StreamTest(FakeToolCase):
    def test_empty_id_emits_root_record(self) -> None:
        for record_id, expected in (("", False), ("r/1", True)):
            res = subprocess.run(
                [sys.executable, STREAM, "--id", record_id], input="hi\n", capture_output=True, text=True, env=self.env
            )
            self.assertIn("\x1b]7501;state=working:app=generic:", res.stdout)
            self.assertEqual(":id=" in res.stdout, expected)


class RunTest(FakeToolCase):
    def setUp(self) -> None:
        super().setUp()
        self.fake("hc", {"run": [0, terminal("t7")]})
        self.fake("rex", {"": [0, {"window_id": "window:1", "block_ids": ["block:2"], "revision": 1}]})

    def script(self, *argv: str) -> str:
        """The pipeline afo-run would hand to bash."""
        return self.run_json("afo-run", "--backend", "hc", "--dry-run", *argv)["command"][-1]

    def execute(self, script: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", "-o", "pipefail", "-c", script], capture_output=True, text=True, env=self.env, cwd=self.dir
        )

    def test_hc_launch_labels_and_metadata(self) -> None:
        meta = self.run_json(
            "afo-run", "--backend", "hc", "--harness", "claude", "--bead", "afo-1", "--repo", "r", "--prompt", "go"
        )
        self.assertEqual(
            {k: meta[k] for k in ("backend", "id", "bead", "harness", "cwd", "repo", "name", "host")},
            {
                "backend": "hc", "id": "t7", "bead": "afo-1", "harness": "claude", "cwd": os.path.realpath(self.dir),
                "repo": "r", "name": "afo-1-claude", "host": "local",
            },
        )
        self.assertEqual(meta["wait_command"], ["hc", "wait", "t7", "--json"])
        (argv,) = self.calls("hc")
        self.assertEqual(argv[:4], ["run", "--bg", "--json", "--outlive-parent"])
        labels = [argv[i + 1] for i, a in enumerate(argv) if a == "--label"]
        self.assertEqual(labels, ["bead=afo-1", "repo=r", "harness=claude"])
        self.assertEqual(argv[argv.index("--") + 1 : -1], ["bash", "-o", "pipefail", "-c"])
        self.assertIn("--id ''", argv[-1])

    def test_rex_launch_on_remote_host(self) -> None:
        meta = self.run_json(
            "afo-run", "--backend", "rex", "-S", "mac", "--session", "s", "--harness", "codex", "--bead", "afo-2",
            "--repo", "r", "--cwd", "/Users/x/r", "--prompt-file", "/remote/p.md", "--", "-m", "gpt",
        )
        self.assertEqual((meta["id"], meta["window_id"], meta["host"]), ("block:2", "window:1", "mac"))
        self.assertEqual(meta["wait_command"], ["rex", "-S", "mac", "wait", "--session", "s", "--json", "block:2"])
        (argv,) = self.calls("rex")
        self.assertEqual(
            argv[: argv.index("--")],
            ["-S", "mac", "window", "new", "--session", "s", "--cwd", "/Users/x/r", "--keep-open", "--focus=false",
             "--json", "afo-2-codex"],
        )
        self.assertEqual(
            argv[-1],
            "codex exec --json -m gpt - </remote/p.md | "
            "afo-osc7501-stream --harness codex --id r/afo-2 --title 'afo-2 (codex)'",
        )

    def test_prompt_reaches_every_harness_verbatim(self) -> None:
        prompt = "it's $HOME `x` \"q\"\nline two"
        (self.dir / "p.md").write_text(prompt)
        echo = f"#!{sys.executable}\nimport json, sys\nprint(json.dumps(sys.argv[1:] + [sys.stdin.read()]), file=sys.stderr)\n"
        for harness, tool in (
            ("claude", "claude"), ("codex", "codex"), ("agy", "agy"),
            ("opencode", "opencode"), ("copilot", "copilot"), ("deepseek", "dsh"),
        ):
            (self.bin / tool).write_text(echo)
            (self.bin / tool).chmod(0o755)
            for source in (["--prompt", prompt], ["--prompt-file", "p.md"]):
                with self.subTest(harness=harness, source=source[0]):
                    res = self.execute(self.script("--harness", harness, *source))
                    self.assertEqual(res.returncode, 0, res.stderr)
                    received = [a.rstrip("\n") for a in json.loads(res.stderr)]
                    self.assertEqual(received.count(prompt), 1, received)

    def test_pipeline_keeps_agent_exit_code(self) -> None:
        res = self.execute(self.script("--cmd", "echo hello; exit 3 # trailing comment"))
        self.assertEqual(res.returncode, 3)
        self.assertIn("hello", res.stdout)
        self.assertIn("state=done", res.stdout)

    def test_generated_hc_names_are_valid(self) -> None:
        for bead, expected in (("AFO/x y", "afo-x-y-generic"), ("b" * 40, "b" * 32)):
            meta = self.run_json("afo-run", "--backend", "hc", "--dry-run", "--cmd", "true", "--bead", bead)
            self.assertEqual(meta["name"], expected)

    def test_bad_usage_is_rejected(self) -> None:
        for argv in (
            ["--cmd", "true"],
            ["--backend", "hc"],
            ["--backend", "hc", "--harness", "claude"],
            ["--backend", "hc", "--cmd", "true", "--session", "s"],
            ["--backend", "hc", "--cmd", "true", "--", "x"],
            ["--backend", "hc", "--harness", "claude", "--prompt-file", "missing"],
        ):
            with self.subTest(argv=argv):
                self.assertEqual(self.run_tool("afo-run", *argv).returncode, 2)

    def test_launch_failure_is_reported(self) -> None:
        self.fake("hc", {"run": [4, "name taken"]})
        res = self.run_tool("afo-run", "--backend", "hc", "--cmd", "true", "--json")
        self.assertEqual((res.returncode, res.stdout), (1, ""))
        self.assertIn("name taken", res.stderr)

    def test_oversized_inline_prompt_is_rejected(self) -> None:
        res = self.run_tool("afo-run", "--backend", "hc", "--harness", "claude", "--prompt", "x" * 121_000)
        self.assertEqual(res.returncode, 1)
        self.assertIn("--prompt-file", res.stderr)


class BoardTest(FakeToolCase):
    def board(self, *terminals: dict) -> dict:
        """Snapshot with `hc ls` compacted, as the real one is, and details only in `hc get`."""
        compact = [
            {k: v for k, v in t.items() if k in ("address", "agent", "cwd", "name", "state", "exit_code", "reason")}
            for t in terminals
        ]
        self.fake("hc", {
            "ls --all --json": [0, {"terminals": compact}],
            "ls --table": [0, "NAME\nrow\n"],
            **{f"get {t['address']} ": [0, t] for t in terminals},
        })
        return self.run_json("afo-board", "--include-hc")

    def test_blocked_worker(self) -> None:
        now = int(time.time() * 1000)
        snap = self.board(terminal(
            "box/t1", labels={"bead": "afo-1", "repo": "r", "harness": "claude"}, status_ms=now,
            status={"state": "blocked", "app": "claude", "msg": "ok?", "kind": "permission"},
        ))
        (w,) = snap["herdr_workers"]
        self.assertEqual(
            {k: w[k] for k in ("id", "host", "bead", "repo", "harness", "state", "kind", "app", "msg", "running")},
            {"id": "box/t1", "host": "box", "bead": "afo-1", "repo": "r", "harness": "claude", "state": "blocked",
             "kind": "permission", "app": "claude", "msg": "ok?", "running": True},
        )
        self.assertRegex(w["age"], r"^\d+s$")
        self.assertEqual(snap["active_workers"], 1)
        self.assertEqual([(a["backend"], a["id"]) for a in snap["attention"]], [("hc", "box/t1")])
        self.assertEqual(snap["herdr_lines"], ["NAME", "row"])

    def test_child_records_show_most_urgent(self) -> None:
        snap = self.board(terminal("t1", records={"a": {"state": "working"}, "b": {"state": "error", "msg": "bad"}}))
        (w,) = snap["herdr_workers"]
        self.assertEqual((w["record_id"], w["state"], w["msg"]), ("b", "error", "bad"))

    def test_finished_terminals(self) -> None:
        label = {"bead": "afo-1"}
        end = {"state": "finished", "finished_ms": 1}
        snap = self.board(
            terminal("t1", **end, labels=label, exit_code=0, reason="exited"),
            terminal("t2", **end, labels=label, exit_code=3, reason="exited"),
            terminal("t3", **end, exit_code=3, reason="exited"),  # not a fleet worker
            terminal("t4", **end, labels=label, reason="killed"),
            terminal("t5", **end, labels=label, reason="holder_lost"),
        )
        self.assertEqual([w["state"] for w in snap["herdr_workers"]],
                         ["exit:0", "exit:3", "exit:3", "killed", "holder_lost"])
        self.assertEqual([a["id"] for a in snap["attention"]], ["t2", "t5"])
        self.assertEqual(snap["active_workers"], 0)

    def test_terminal_removed_between_ls_and_get(self) -> None:
        entry = terminal("t1", status="working")
        self.fake("hc", {"ls --all --json": [0, {"terminals": [entry]}], "ls": [0, ""], "get": [3, "not_found"]})
        (w,) = self.run_json("afo-board", "--include-hc")["herdr_workers"]
        self.assertEqual((w["id"], w["state"]), ("t1", "working"))

    def test_hc_failure_is_reported(self) -> None:
        self.fake("hc", {"ls": [1, "core down"]})
        snap = self.run_json("afo-board", "--include-hc")
        self.assertEqual((snap["herdr_workers"], snap["herdr_error"]), ([], "hc ls: core down"))
        self.assertIn("core down", self.run_tool("afo-board", "--include-hc", "--once").stdout)

    def test_without_include_hc_never_calls_hc(self) -> None:
        self.fake("hc", {})
        snap = self.run_json("afo-board")
        self.assertFalse((self.dir / "hc.log").exists())
        for key in ("rex_sessions", "attention", "beads_queues", "herdr_lines", "herdr_workers"):
            self.assertEqual(snap[key], [])

    def test_text_view_lists_workers(self) -> None:
        self.board(terminal("t1", labels={"bead": "afo-1"}, status={"state": "working", "msg": "step"}))
        self.assertRegex(self.run_tool("afo-board", "--include-hc", "--once").stdout, r"n-t1 +t1 +afo-1 +working .*step")


@unittest.skipUnless(os.environ.get("AFO_LIVE_HC") == "1" and shutil.which("hc"), "set AFO_LIVE_HC=1 to use the real hc")
class LiveHcTest(unittest.TestCase):
    def tool(self, *cmd: str) -> dict:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        self.assertEqual(res.returncode, 0, res.stderr)
        return json.loads(res.stdout)

    def worker(self, address: str) -> dict:
        snap = self.tool(sys.executable, str(BIN / "afo-board"), "--include-hc", "--json")
        return next(w for w in snap["herdr_workers"] if w["id"] == address)

    def test_spawn_observe_wait_remove(self) -> None:
        bead = f"smoke-{uuid.uuid4().hex[:8]}"
        meta = self.tool(
            sys.executable, str(BIN / "afo-run"), "--backend", "hc", "--bead", bead, "--json",
            "--cmd", "echo smoke-step; sleep 5; exit 3",
        )
        address = meta["id"]
        self.addCleanup(self.remove, address)

        deadline = time.monotonic() + 4
        while (live := self.worker(address))["msg"] != "smoke-step" and time.monotonic() < deadline:
            time.sleep(0.2)
        self.assertEqual((live["bead"], live["state"], live["msg"]), (bead, "working", "smoke-step"))
        self.assertTrue(live["running"])

        # The first wait may end on the final status, just before the program exits.
        for _ in range(10):
            if (result := self.tool(*meta["wait_command"]))["reason"] == "exit":
                break
            self.assertEqual(result["status"], "done", result)
            time.sleep(0.1)
        done = self.worker(address)
        self.assertEqual((done["state"], done["exit_code"], done["needs_attention"]), ("exit:3", 3, True))

        self.remove(address)
        listing = self.tool("hc", "ls", "--all", "--json")
        self.assertNotIn(address, [t["address"] for t in listing["terminals"]])

    @staticmethod
    def remove(address: str) -> None:
        for verb in ("kill", "rm"):  # both fail harmlessly once the terminal is gone
            subprocess.run(["hc", verb, address], capture_output=True)


if __name__ == "__main__":
    unittest.main()
