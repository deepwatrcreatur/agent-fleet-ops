"""Deterministic scheduler simulation and real PostgreSQL differential tests."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import unittest
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from afo.dst import SimCluster, ephemeral_cluster, simulate
from afo.work_units import WorkUnitSpec, WorkUnitStep


class TestDST(unittest.TestCase):
    def test_reproducibility(self) -> None:
        first, second = SimCluster(42), SimCluster(42)
        self.assertEqual(json.dumps(simulate(first)), json.dumps(simulate(second)))
        self.assertEqual(json.dumps(first.trace), json.dumps(second.trace))
        self.assertEqual(first.work_unit_events, second.work_unit_events)

    def test_sweep(self) -> None:
        for seed in range(10):
            with self.subTest(seed=seed):
                result = simulate(SimCluster(seed), ticks=300)
                for metric in ("stale_rejected", "reclaimed", "crashes", "denied", "churn"):
                    self.assertGreater(result[metric], 0, metric)

    def test_slot_corruption(self) -> None:
        cluster = SimCluster(7)
        cluster.register_node("a", (), 0, 2)
        cluster.nodes["a"].active_slots = 1
        with self.assertRaisesRegex(AssertionError, "seed=7 tick=0 active_slots"):
            cluster.check_invariants()

    def test_placement_expiry_fencing_and_duplicate_receipt(self) -> None:
        c = SimCluster(8)
        c.enqueue(WorkUnitSpec("u", "test", "native", (WorkUnitStep("ok", "exec", ("true",)),),
                               ("gpu", "kvm"), 512))
        c.register_node("a", ("gpu",), 512, 1)
        self.assertIsNone(c.claim_next("a", 1))
        c.register_node("a", ("gpu", "kvm"), 511, 1)
        self.assertIsNone(c.claim_next("a", 1))
        c.register_node("a", ("gpu", "kvm"), 512, 1)
        self.assertEqual(c.claim_next("a", 1), ("u", 1))
        c.clock.advance()
        self.assertEqual(c.reclaim_expired_leases(), [])
        c.check_invariants()
        c.clock.advance()
        self.assertEqual(c.nodes["a"].active_slots, 1)
        self.assertEqual(c.reclaim_expired_leases(), ["u"])
        self.assertEqual(c.claim_next("a", 1), ("u", 2))
        self.assertFalse(c.complete("u", 1, "failed"))
        self.assertTrue(c.complete("u", 2, "succeeded"))
        self.assertFalse(c.complete("u", 2, "failed"))
        c.check_invariants()
        events = c.work_unit_events
        events.append(replace(events[-1], event_id=len(events) + 1))
        with self.assertRaisesRegex(AssertionError, "after terminal receipt"):
            c.check_invariants()

    def test_cli(self) -> None:
        result = subprocess.run(
            [sys.executable, "-B", str(ROOT / "bin/afo-dst"), "--seed", "42", "--ticks", "200", "--json"],
            check=True, capture_output=True, text=True,
        )
        self.assertEqual(json.loads(result.stdout), simulate(SimCluster(42), ticks=200))

    @unittest.skipUnless(all(shutil.which(b) for b in ("initdb", "pg_ctl", "psql")),
                         "PostgreSQL binaries (initdb/pg_ctl/psql) not in PATH")
    def test_postgres_differential(self) -> None:
        reference = SimCluster(42)
        expected = simulate(reference, ticks=20, units=10)
        self.assertGreater(expected["stale_rejected"], 0)
        self.assertGreater(expected["reclaimed"], 0)
        with ephemeral_cluster(42) as cluster:
            self.assertEqual(simulate(cluster, ticks=20, units=10), expected)
            self.assertEqual(cluster.trace, reference.trace)


if __name__ == "__main__":
    unittest.main()
