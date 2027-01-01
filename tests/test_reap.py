"""Tests for afo-board --reap: which windows are closed, and that transcripts come first."""
from __future__ import annotations

import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from afo import reap  # noqa: E402


def worker(tab: str, *, exit_code: int | None = 0, running: bool = False, blocks: int = 1,
           window: str | None = "window:w1", record_id: str | None = "default"):
    if record_id == "default":
        parsed = reap.parse_label(tab)
        record_id = f"afo/{parsed[0] if parsed else tab}"
    return {"tab": tab, "block_id": f"block:{tab}-00abcdef", "short_id": "abcdef", "window_id": window,
            "blocks_in_window": blocks, "exit_code": exit_code, "running": running, "record_id": record_id}


QUEUES = [{"repo": "afo", "beads": [
    {"id": "afo-9mp", "status": "closed"},
    {"id": "afo-koi", "status": "in_progress"},
    {"id": "router-k9d.7", "status": "closed"},
    {"id": "afo-def", "status": "deferred"},
]}]
STATUSES = reap.bead_statuses(QUEUES)


class LabelTest(unittest.TestCase):
    def test_afo_run_labels(self) -> None:
        self.assertEqual(reap.parse_label("afo-9mp-claude"), ("afo-9mp", "claude"))
        self.assertEqual(reap.parse_label("router-k9d.7-codex"), ("router-k9d.7", "codex"))
        self.assertEqual(reap.parse_label("dbox-6ys-generic"), ("dbox-6ys", "generic"))

    def test_other_labels_are_not_workers(self) -> None:
        for label in ("Board", "shell", "R05-claude", "claude", "-claude", "wu-pgwire-demo",
                      "afo-9mp-claude-2", "Window cd1aae38", "AFO-9MP-claude", "afo-9mp-vim"):
            self.assertIsNone(reap.parse_label(label), label)


class DecideTest(unittest.TestCase):
    def check(self, w, action: str, reason_part: str) -> None:
        got, reason = reap.decide(w, STATUSES)
        self.assertEqual(got, action, reason)
        self.assertIn(reason_part, reason)

    def test_exited_worker_with_closed_bead_is_reaped(self) -> None:
        self.check(worker("afo-9mp-claude"), "reap", "bead afo-9mp closed")
        self.check(worker("afo-9mp-claude", exit_code=1), "reap", "exited 1")

    def test_each_safeguard_keeps_the_window(self) -> None:
        self.check(worker("scratch"), "keep", "not an afo-run")
        self.check(worker("afo-9mp-claude", exit_code=None, running=True), "keep", "has not exited")
        self.check(worker("afo-9mp-claude", exit_code=None), "keep", "has not exited")
        self.check(worker("afo-9mp-claude", blocks=2), "keep", "more than one block")
        self.check(worker("afo-koi-claude"), "keep", "is in_progress")
        self.check(worker("afo-def-codex"), "keep", "is deferred")
        self.check(worker("afo-zzz-claude"), "keep", "not in the queues given")

    def test_label_must_match_the_bead_the_worker_was_launched_with(self) -> None:
        # afo-run --bead afo-koi --name afo-9mp-claude: afo-9mp is closed, afo-koi is not.
        self.check(worker("afo-9mp-claude", record_id="afo/afo-koi"), "keep", "does not name bead afo-9mp")
        # afo-run --name afo-9mp-claude with no --bead: the record id is the name.
        self.check(worker("afo-9mp-claude", record_id="afo/afo-9mp-claude"), "keep", "does not name bead")
        # No OSC 7501 record at all, or one without a repo part.
        self.check(worker("afo-9mp-claude", record_id=None), "keep", "does not name bead")
        self.check(worker("afo-9mp-claude", record_id="afo-9mp"), "keep", "does not name bead")

    def test_same_bead_id_in_two_queues_is_not_conflated(self) -> None:
        statuses = reap.bead_statuses([
            {"repo": "repo-a", "beads": [{"id": "afo-9mp", "status": "in_progress"}]},
            {"repo": "repo-b", "beads": [{"id": "afo-9mp", "status": "closed"}]},
        ])
        # The worker's own repo decides, whichever queue comes last.
        got, reason = reap.decide(worker("afo-9mp-claude", record_id="repo-a/afo-9mp"), statuses)
        self.assertEqual((got, "in_progress" in reason), ("keep", True), reason)
        got, _ = reap.decide(worker("afo-9mp-claude", record_id="repo-b/afo-9mp"), statuses)
        self.assertEqual(got, "reap")
        # A repo not among the queues, with conflicting statuses: keep.
        got, reason = reap.decide(worker("afo-9mp-claude", record_id="repo-c/afo-9mp"), statuses)
        self.assertEqual((got, "different statuses" in reason), ("keep", True), reason)

    def test_plan_skips_sessions_rex_could_not_read(self) -> None:
        sessions = [{"session": "gone", "error": "not found", "workers": [worker("afo-9mp-claude")]},
                    {"session": "s", "host": "local", "workers": [worker("afo-9mp-claude"), worker("Board2")]}]
        decisions = reap.plan(sessions, QUEUES)
        self.assertEqual([(d["session"], d["tab"], d["action"]) for d in decisions],
                         [("s", "afo-9mp-claude", "reap"), ("s", "Board2", "keep")])
        self.assertEqual(decisions[0]["bead"], "afo-9mp")


class ReapTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "transcripts"
        self.closed: list[str] = []
        self.order: list[str] = []

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def capture(self, text: str | None):
        def fn(d):
            self.order.append("capture")
            return text
        return fn

    def close(self, ok: bool = True):
        def fn(d):
            self.order.append("close")
            self.closed.append(d["window_id"])
            return ok
        return fn

    def decisions(self, *workers):
        return reap.plan([{"session": "agent fleet/ops", "workers": list(workers)}], QUEUES)

    def test_transcript_is_saved_before_the_close(self) -> None:
        [r] = reap.reap(self.decisions(worker("afo-9mp-claude")), capture=self.capture("line 1\nline 2\n"),
                        close=self.close(), transcript_dir=self.dir)
        self.assertEqual(r["result"], "reaped")
        self.assertEqual(self.order, ["capture", "close"])
        path = Path(r["transcript"])
        self.assertEqual(path.read_text(), "line 1\nline 2\n")
        self.assertEqual(path.parent.name, "agent_fleet_ops")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)

    def test_no_transcript_no_close(self) -> None:
        for text in (None, "", "  \n"):
            [r] = reap.reap(self.decisions(worker("afo-9mp-claude")), capture=self.capture(text),
                            close=self.close(), transcript_dir=self.dir)
            self.assertEqual(r["result"], "kept")
            self.assertIn("transcript could not be read", r["reason"])
        self.assertEqual(self.closed, [])

    def test_unwritable_transcript_dir_keeps_the_window(self) -> None:
        blocker = Path(self.tmp.name) / "file"
        blocker.write_text("x")
        [r] = reap.reap(self.decisions(worker("afo-9mp-claude")), capture=self.capture("text"),
                        close=self.close(), transcript_dir=blocker / "sub")
        self.assertEqual(r["result"], "kept")
        self.assertIn("transcript not saved", r["reason"])
        self.assertEqual(self.closed, [])

    def test_dry_run_changes_nothing(self) -> None:
        results = reap.reap(self.decisions(worker("afo-9mp-claude"), worker("afo-koi-claude")),
                            capture=self.capture("text"), close=self.close(), transcript_dir=self.dir, dry_run=True)
        self.assertEqual([r["result"] for r in results], ["would reap", "kept"])
        self.assertEqual(self.order, [])
        self.assertFalse(self.dir.exists())

    def test_earlier_transcript_is_not_overwritten(self) -> None:
        paths = []
        for text in ("first", "second"):
            [r] = reap.reap(self.decisions(worker("afo-9mp-claude")), capture=self.capture(text),
                            close=self.close(), transcript_dir=self.dir)
            paths.append(Path(r["transcript"]))
        self.assertNotEqual(paths[0], paths[1])
        self.assertEqual([p.read_text() for p in paths], ["first", "second"])

    def test_failed_close_is_reported(self) -> None:
        [r] = reap.reap(self.decisions(worker("afo-9mp-claude")), capture=self.capture("text"),
                        close=self.close(ok=False), transcript_dir=self.dir)
        self.assertEqual(r["result"], "close failed")
        self.assertTrue(Path(r["transcript"]).exists())

    def test_missing_window_id_keeps_the_window(self) -> None:
        [r] = reap.reap(self.decisions(worker("afo-9mp-claude", window=None)), capture=self.capture("text"),
                        close=self.close(), transcript_dir=self.dir)
        self.assertEqual(r["result"], "kept")
        self.assertEqual(self.order, [])

    def test_default_transcript_dir_follows_xdg(self) -> None:
        old = os.environ.get("XDG_STATE_HOME")
        try:
            os.environ["XDG_STATE_HOME"] = "/x/state"
            self.assertEqual(reap.default_transcript_dir(), Path("/x/state/afo/transcripts"))
        finally:
            if old is None:
                os.environ.pop("XDG_STATE_HOME", None)
            else:
                os.environ["XDG_STATE_HOME"] = old


if __name__ == "__main__":
    unittest.main()
