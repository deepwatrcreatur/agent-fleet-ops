import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from afo.services import ServiceReconciler


@unittest.skipUnless(all(shutil.which(b) for b in ("initdb", "pg_ctl", "psql")), "no PostgreSQL")
class ServiceReconcilerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="afosvc-")
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        data = base / "pg"
        sock = base / "sock"
        sock.mkdir()
        subprocess.run(["initdb", "-D", str(data), "-A", "trust", "--no-locale", "-E", "UTF8"], check=True, capture_output=True)
        subprocess.run(
            ["pg_ctl", "-w", "-D", str(data), "-l", str(base / "pg.log"), "-o", f"-k {sock} -h ''", "start"],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        self.addCleanup(subprocess.run, ["pg_ctl", "-D", str(data), "-m", "immediate", "stop"], capture_output=True)
        self.dsn = f"postgresql:///postgres?host={sock}"
        self.rec = ServiceReconciler(self.dsn)
        self.rec.init_schema()
        self.rec.queue.register_node("quartz-beam", capabilities=["x86_64-linux", "beam"], free_ram_mb=4096, max_slots=4)
        self.rec.queue.register_node("emerald-beam", capabilities=["x86_64-linux", "beam", "cpu-fast"], free_ram_mb=4096, max_slots=4)

    def test_scale_up_ha_spread_failover_and_scale_down(self):
        self.rec.apply_service(
            "forge-web",
            desired_replicas=2,
            runtime="beam",
            required_caps=["x86_64-linux", "beam"],
            min_ram_mb=512,
            spec={"image": "forge-web:v1"},
        )
        d1 = self.rec.reconcile_once(lease_seconds=60)
        self.assertEqual(len(d1["started"]), 2)
        # Replicas must spread across both quartz-beam and emerald-beam.
        self.assertEqual({i["node_id"] for i in d1["started"]}, {"quartz-beam", "emerald-beam"})

        # Idempotent second pass changes nothing.
        d2 = self.rec.reconcile_once(lease_seconds=60)
        self.assertEqual((d2["expired"], d2["started"], d2["stopped"]), ([], [], []))

        # Simulate quartz-beam dying + its lease expiring -> reconciler fails it over onto emerald-beam!
        self.rec.queue._run_sql(
            """
            UPDATE nodes SET heartbeat_at = now() - interval '10 minutes' WHERE node_id = 'quartz-beam';
            UPDATE service_instances SET lease_until = now() - interval '5 seconds' WHERE node_id = 'quartz-beam';
            """,
            tuples_only=False,
        )
        d3 = self.rec.reconcile_once(lease_seconds=60)
        self.assertEqual(len(d3["expired"]), 1)
        self.assertEqual(len(d3["started"]), 1)
        self.assertEqual(d3["started"][0]["node_id"], "emerald-beam")
        self.assertGreaterEqual(d3["started"][0]["fencing_token"], 3)

        # Scale down from 2 -> 1 -> 0 cleanly.
        self.rec.apply_service("forge-web", desired_replicas=1, runtime="beam", required_caps=["x86_64-linux", "beam"], spec={"image": "forge-web:v1"})
        d4 = self.rec.reconcile_once()
        self.assertEqual(len(d4["stopped"]), 1)
        self.assertEqual(len(self.rec.list_services("forge-web")[0]["active_instances"]), 1)


if __name__ == "__main__":
    unittest.main()
