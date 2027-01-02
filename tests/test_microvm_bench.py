"""Tests for afo-microvm-worker bench: phase split, renaming, teardown and summary."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from afo import microvm_bench as mb  # noqa: E402
from afo.microvm_runner import parse_microvm_work_unit, sandbox_config  # noqa: E402


def config(**sandbox):
    spec = parse_microvm_work_unit({
        "work_unit_id": "b", "runtime": "nixos-microvm",
        "metadata": {"sandbox": sandbox},
        "steps": [{"id": "t", "kind": "exec", "cmd": ["true"]}],
    })
    return sandbox_config(spec), spec.steps[0]


class FakeRunner:
    def __init__(self, fail_on: str | None = None, not_ready: int = 0):
        self.calls: list[list[str]] = []
        self.fail_on, self.not_ready = fail_on, not_ready

    def __call__(self, cmd, timeout):
        self.calls.append(cmd)
        if cmd == mb.ready_probe(cmd[2]):
            if self.not_ready:
                self.not_ready -= 1
                return 1
            return 0
        verb = cmd[1]
        return 1 if verb == self.fail_on else 0


class OneRunTest(unittest.TestCase):
    def test_incus_phases_and_guest_name(self) -> None:
        cfg, step = config(driver="incus", image="nixos-ci-runner")
        run = FakeRunner(not_ready=2)
        with tempfile.TemporaryDirectory() as work:
            r = mb.one_run(cfg, Path(work), step, run=run)
        self.assertEqual(set(r) - {"exit_code"}, set(mb.PHASES))
        self.assertEqual(r["exit_code"], 0)
        # Every command names the same renamed guest ("afo-offline" is the profile).
        names = {a for c in run.calls for a in c if a.startswith("afo-") and a != "afo-offline"}
        self.assertEqual(len(names), 1, names)
        self.assertTrue(names.pop().startswith("afo-bench-"))
        self.assertEqual(run.calls[-1][:3], ["incus", "delete", "--force"])
        # The probe carries PATH, so images without /bin/true become ready.
        self.assertIn("PATH=" + mb.BASE_ENV["PATH"], mb.ready_probe("x"))

    def test_guest_is_deleted_when_launch_or_exec_fails(self) -> None:
        cfg, step = config(driver="incus", image="nixos")
        for verb in ("launch", "config", "exec"):
            run = FakeRunner(fail_on=verb)
            with tempfile.TemporaryDirectory() as work:
                r = mb.one_run(cfg, Path(work), step, run=run)
            self.assertEqual(run.calls[-1][1], "delete", verb)
            if verb != "exec":
                self.assertIn("error", r)

    def test_failed_delete_is_reported(self) -> None:
        cfg, step = config(driver="incus", image="nixos")
        run = FakeRunner(fail_on="delete")
        with tempfile.TemporaryDirectory() as work:
            r = mb.one_run(cfg, Path(work), step, run=run)
        self.assertIn("remove afo-bench-", r["error"])

    def test_bwrap_is_one_exec_phase(self) -> None:
        cfg, step = config(driver="bwrap")
        run = FakeRunner()
        with tempfile.TemporaryDirectory() as work:
            r = mb.one_run(cfg, Path(work), step, run=run)
        self.assertEqual(set(r), {"exec", "exit_code"})
        self.assertEqual(len(run.calls), 1)


class SummaryTest(unittest.TestCase):
    def test_medians_shares_and_failures(self) -> None:
        runs = [
            {"launch": 3000.0, "ready": 100.0, "exec": 900.0, "delete": 1000.0, "exit_code": 0},
            {"launch": 1000.0, "ready": 60.0, "exec": 1100.0, "delete": 800.0, "exit_code": 0},
            {"launch": 2000.0, "exit_code": None, "error": "guest never became ready"},
        ]
        s = mb.summarize(runs)
        self.assertEqual((s["runs"], s["failed"]), (3, 1))
        self.assertEqual(s["phases"]["launch"]["median_ms"], 2000.0)
        self.assertEqual(s["phases"]["launch"]["max_ms"], 3000.0)
        self.assertEqual(s["total_median_ms"], 2000.0 + 80.0 + 1000.0 + 900.0)
        self.assertEqual(s["overhead_median_ms"], s["total_median_ms"] - 1000.0)
        self.assertAlmostEqual(sum(p["share"] for p in s["phases"].values()), 1.0, places=2)
        self.assertEqual(s["errors"], ["guest never became ready"])

    def test_bench_discards_warmup_and_uses_fresh_copies(self) -> None:
        cfg, step = config(driver="bwrap")
        seen: list[str] = []

        def run(cmd, timeout):
            seen.append(cmd[cmd.index("--bind") + 1])
            return 0

        with tempfile.TemporaryDirectory() as src:
            (Path(src) / "f").write_text("x")
            r = mb.bench(cfg, Path(src), step, 3, run=run)
        self.assertEqual(r["runs"], 3)
        self.assertEqual(len(seen), 4)
        self.assertEqual(len(set(seen)), 4)


if __name__ == "__main__":
    unittest.main()
