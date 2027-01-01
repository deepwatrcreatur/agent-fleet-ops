"""Board opt-in, presentation and real PostgreSQL snapshot tests."""
import json
import subprocess
import unittest

from afo.backends.postgres import PostgresWorkQueue
from afo.work_units import parse_work_unit
from tests.test_herdr_backend import FakeToolCase
from tests.test_work_units import HAS_POSTGRES


class BoardPgTest(FakeToolCase):
    def board(self, *args):
        result = self.run_tool("afo-board", "--once", *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        return result.stdout

    def test_disabled(self):
        self.fake("psql", {})
        self.assertEqual(set(json.loads(self.board("--json"))), {
            "generated_at", "active_workers", "attention", "rex_sessions",
            "herdr_workers", "herdr_error", "herdr_lines", "beads_queues",
        })
        self.assertNotIn("Postgres", self.board())
        self.assertFalse((self.dir / "psql.log").exists())

    def test_unreachable(self):
        self.env["AFO_PG_DSN"] = "fallback"
        self.fake("psql", {"": [2, "connection refused: secret"]})
        args = ("--pg-dsn", "password=secret")
        raw = self.board(*args, "--json")
        pg = json.loads(raw)["postgres"]
        self.assertTrue(pg["error"])
        self.assertEqual(pg["work_units"], [])
        text = self.board(*args)
        self.assertIn("Warning: " + pg["error"], text)
        self.assertNotIn("secret", raw + text)
        for call in self.calls("psql"):
            self.assertIn("password=secret", call)

    def test_environment_and_colors(self):
        self.env.update(AFO_PG_DSN="test", COLUMNS="94", NO_COLOR="1")
        colors = {"queued": "36", "leased": "1;33", "running": "1;33",
                  "succeeded": "32", "failed": "1;31", "blocked": "1;31"}
        units = [
            dict(work_unit_id=f"wu-{i}", status=status, runtime="native", node_id="node",
                 required_caps=["gpu"], fencing_token=1, receipt_json=None)
            for i, status in enumerate(colors)
        ]
        units[3]["receipt_json"] = {"steps": [{"summary": "first"}, {"summary": "latest"}]}
        units[4]["receipt_json"] = {"steps": [
            {"status": "failed", "summary": "bad\nstep"}, {"summary": "cleanup"},
        ]}
        self.fake("psql", {"": [0, {
            "nodes": [{"active_slots": 2, "max_slots": 3}],
            "counts": dict.fromkeys(colors, 1), "work_units": units,
        }]})
        plain = self.board("--color=never")
        self.assertNotIn("\x1b", plain)
        self.assertIn("ACTIVE WU: 2", plain.splitlines()[0])
        self.assertNotIn("IDLE", plain)
        for value in ("WORK UNITS (Postgres)", "2/3 slots", "gpu", "latest", "bad step"):
            self.assertIn(value, plain)
        self.assertNotIn("cleanup", plain)
        self.assertNotIn("\x1b", self.board("--color=auto"))
        colored = self.board("--color=always")
        for state, code in colors.items():
            self.assertIn(f"\x1b[{code}m{state}\x1b[0m", colored)
        self.env["COLUMNS"] = "60"
        for line in self.board().split("WORK UNITS (Postgres)")[1].splitlines():
            self.assertLessEqual(len(line), 60)

    @unittest.skipUnless(HAS_POSTGRES, "requires initdb, pg_ctl and psql")
    def test_postgres_snapshot(self):
        data = str(self.dir / "data")
        subprocess.run(["initdb", "-D", data, "-A", "trust", "--no-locale", "-E", "UTF8"],
                       check=True, capture_output=True)
        ctl = ["pg_ctl", "-D", data]
        subprocess.run([*ctl, "-l", str(self.dir / "pg.log"), "-o", f"-k {self.dir} -h ''", "start"],
                       check=True, capture_output=True)
        self.addCleanup(subprocess.run, [*ctl, "-m", "immediate", "stop"], check=True, capture_output=True)
        dsn = f"postgresql:///postgres?host={self.dir}"
        queue = PostgresWorkQueue(dsn)
        queue.init_schema()
        for cap, runtime in (("wasm", "wasm"), ("kvm", "nixos-microvm")):
            queue.register_node(f"node-{cap}", capabilities=[cap], free_ram_mb=1024, max_slots=2)
            queue.enqueue(parse_work_unit({
                "work_unit_id": f"wu-{cap}", "task_ref": "test", "runtime": runtime,
                "required_caps": [cap], "steps": [{"id": "check", "kind": "exec", "cmd": ["true"]}],
            }))
        lease = queue.claim_next("node-kvm")
        self.assertIsNotNone(lease)
        receipt = {"status": "succeeded", "steps": [{"summary": "check passed"}]}
        self.assertTrue(queue.complete(lease.work_unit_id, lease.fencing_token, receipt))
        args = ("--pg-dsn", dsn)
        pg = json.loads(self.board(*args, "--json"))["postgres"]
        self.assertIsNone(pg["error"])
        self.assertEqual([n["node_id"] for n in pg["nodes"]], ["node-kvm", "node-wasm"])
        self.assertEqual(pg["counts"]["queued"], 1)
        self.assertEqual(pg["counts"]["succeeded"], 1)
        self.assertEqual(pg["counts"]["leased"], 0)
        done, queued = pg["work_units"]
        self.assertEqual(done["receipt_json"], receipt)
        self.assertEqual(queued["status"], "queued")
        self.env["COLUMNS"] = "100"
        text = self.board(*args, "--color=never")
        self.assertNotIn("\x1b", text)
        self.assertIn("2 nodes  0/4 slots", text)
        self.assertRegex(text, r"WORK UNIT +STATUS +RUNTIME +NODE +FENCE +SUMMARY")
        self.assertRegex(text, r"wu-kvm +succeeded +nixos-microvm +node-kvm +1 +check passed")
        self.assertRegex(text, r"wu-wasm +queued +wasm +- +0 +wasm")
