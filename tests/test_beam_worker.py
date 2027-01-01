"""Tests for the bin/afo-beam-worker launcher. The worker itself is tested by ExUnit in beam-worker/test/."""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CLI = ROOT / "bin" / "afo-beam-worker"
HAS_ELIXIR = all(shutil.which(b) for b in ("elixir", "elixirc"))


class TestLauncherWithoutElixir(unittest.TestCase):
    def test_help_and_missing_elixir(self) -> None:
        env = {**os.environ, "PATH": "/nonexistent"}
        res = subprocess.run([sys.executable, str(CLI), "--help"], capture_output=True, text=True, env=env)
        self.assertEqual(res.returncode, 0)
        self.assertIn("pg-worker", res.stdout)
        res = subprocess.run([sys.executable, str(CLI), "run", "--spec", "x"], capture_output=True, text=True, env=env)
        self.assertEqual(res.returncode, 2)
        self.assertIn("'elixir' not found", res.stderr)


@unittest.skipUnless(HAS_ELIXIR, "elixir not in PATH")
class TestLauncher(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory(prefix="afo-beam-test-")
        cls.tmp = Path(cls._tmp.name)
        # The C locale checks that output is UTF-8 regardless.
        cls.env = {**os.environ, "XDG_CACHE_HOME": str(cls.tmp / "cache"), "LC_ALL": "C"}
        cls.env.pop("REX_BLOCK", None)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def command(self, *steps: dict, flags: tuple[str, ...] = (), cli: Path = CLI) -> list[str]:
        spec = self.tmp / "wu.json"
        spec.write_text(json.dumps({"work_unit_id": "wu", "runtime": "beam", "steps": list(steps)}), encoding="utf-8")
        logs = str(self.tmp / "logs")
        return [sys.executable, str(cli), "run", "--spec", str(spec), "--cwd", str(self.tmp), "--log-dir", logs, *flags]

    def run_cli(self, *steps: dict, **kwargs) -> subprocess.CompletedProcess:
        return subprocess.run(
            self.command(*steps, **kwargs), capture_output=True, encoding="utf-8", env=self.env, timeout=120
        )

    def test_stdout_is_one_json_line_and_osc_goes_to_stderr(self) -> None:
        res = self.run_cli({"id": "s", "kind": "exec", "cmd": ["echo", "héllo"]}, flags=("--osc7501",))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(len(res.stdout.splitlines()), 1)
        self.assertEqual(json.loads(res.stdout)["steps"][0]["summary"], "héllo")
        self.assertIn("\x1b]7501;state=done:app=afo-beam-worker:", res.stderr)

    def test_crash_reports_go_to_stderr(self) -> None:
        res = self.run_cli({"id": "s", "kind": "beam_eval", "op": "crash"})
        self.assertEqual(res.returncode, 1)
        self.assertEqual(json.loads(res.stdout)["status"], "failed")
        self.assertIn("simulated Work Unit crash", res.stderr)

    def test_installed_layout_with_compiled_modules(self) -> None:
        share = self.tmp / "out/share/agent-fleet-ops/beam-worker"
        (share / "ebin").mkdir(parents=True)
        cli = self.tmp / "out/bin/afo-beam-worker"
        cli.parent.mkdir()
        shutil.copy(CLI, cli)
        sources = sorted(map(str, (ROOT / "beam-worker/lib").rglob("*.ex")))
        subprocess.run(["elixirc", "-o", str(share / "ebin"), *sources], check=True, capture_output=True)
        res = self.run_cli({"id": "s", "kind": "beam_check", "op": "ping"}, cli=cli)
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_sigterm_fails_the_run_and_kills_the_step(self) -> None:
        pid_file = self.tmp / "pid"
        script = f"echo $$ > {pid_file}.tmp; mv {pid_file}.tmp {pid_file}; exec sleep 60"
        cmd = self.command({"id": "s", "kind": "exec", "cmd": ["sh", "-c", script]})
        with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=self.env) as proc:
            self.wait_for(pid_file.exists)
            proc.send_signal(signal.SIGTERM)
            proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 143)
        self.wait_for(lambda: not self.alive(int(pid_file.read_text())))

    def wait_for(self, condition) -> None:
        deadline = time.monotonic() + 60
        while not condition():
            self.assertLess(time.monotonic(), deadline, "condition not met in time")
            time.sleep(0.05)

    @staticmethod
    def alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
            stat = Path(f"/proc/{pid}/stat")
            return not (stat.exists() and ") Z " in stat.read_text())
        except OSError:
            return False


if __name__ == "__main__":
    unittest.main()
