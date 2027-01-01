"""Unit and live PostgreSQL (pgwire + jsonb) integration tests for afo-exec-block."""
from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from afo.backends.postgres import PostgresWorkQueue
from afo.work_units import WorkUnitError, execute_work_unit, parse_work_unit

CLI = ROOT / "bin" / "afo-exec-block"
SCHEMA = ROOT / "sql" / "work_units.sql"


class TestWorkUnitRunner(unittest.TestCase):
    def test_parse_validation_rejects_bad_runtime_and_duplicate_steps(self) -> None:
        with self.assertRaises(WorkUnitError):
            parse_work_unit({
                "work_unit_id": "wu-bad",
                "runtime": "plan9",
                "steps": [{"id": "s1", "kind": "exec", "cmd": ["true"]}],
            })
        with self.assertRaises(WorkUnitError):
            parse_work_unit({
                "work_unit_id": "wu-dup",
                "runtime": "native",
                "steps": [
                    {"id": "dup", "kind": "exec", "cmd": ["true"]},
                    {"id": "dup", "kind": "exec", "cmd": ["true"]},
                ],
            })

    def test_exec_and_policy_pass_with_artifacts_and_osc7501(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp) / "work"
            logs = Path(tmp) / "logs"
            cwd.mkdir()
            (cwd / "out.txt").write_text("clean artifact\n", encoding="utf-8")

            spec = parse_work_unit({
                "work_unit_id": "wu-pass-1",
                "task_ref": "afo-1l6",
                "runtime": "nixos-microvm",
                "required_caps": ["x86_64-linux"],
                "artifacts": ["out.txt"],
                "steps": [
                    {"id": "echo", "kind": "exec", "cmd": [sys.executable, "-c", "print('line1\\nline2\\nALL OK')"]},
                    {"id": "scan", "kind": "policy", "deny_regex": "SECRET_TOKEN", "paths": ["out.txt"]},
                ],
            })
            osc_buf = io.StringIO()
            receipt = execute_work_unit(
                spec,
                cwd=cwd,
                log_dir=logs,
                block_ref="block:test123",
                emit_osc=True,
                osc_stream=osc_buf,
            )
            self.assertEqual(receipt.status, "succeeded")
            self.assertEqual(len(receipt.steps), 2)
            self.assertEqual(receipt.steps[0].summary, "ALL OK")
            self.assertEqual(receipt.steps[0].log_ref, "block:test123:echo#L1-L3")
            self.assertEqual(receipt.steps[0].log_lines, 3)
            self.assertEqual(len(receipt.steps[0].log_sha256 or ""), 64)
            self.assertEqual(receipt.steps[1].status, "passed")
            self.assertEqual(len(receipt.artifacts), 1)
            self.assertEqual(receipt.artifacts[0]["path"], "out.txt")

            osc_out = osc_buf.getvalue()
            self.assertIn("\x1b]7501;state=working:", osc_out)
            self.assertIn("\x1b]7501;state=done:", osc_out)

    def test_failure_stops_early_and_policy_redacts_secret_content(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp) / "work"
            logs = Path(tmp) / "logs"
            cwd.mkdir()
            (cwd / "leak.txt").write_text("safe\nAPI_KEY=super-secret-value-999\n", encoding="utf-8")

            spec = parse_work_unit({
                "work_unit_id": "wu-policy-fail",
                "task_ref": "afo-1l6",
                "runtime": "wasm",
                "steps": [
                    {"id": "scan", "kind": "policy", "deny_regex": "API_KEY=", "paths": ["leak.txt"]},
                    {"id": "never", "kind": "exec", "cmd": [sys.executable, "-c", "print('should not run')"]},
                ],
            })
            receipt = execute_work_unit(spec, cwd=cwd, log_dir=logs)
            self.assertEqual(receipt.status, "failed")
            self.assertEqual(len(receipt.steps), 1)
            self.assertIn("leak.txt:2", receipt.steps[0].summary)
            # Policy summary must never echo the leaked secret back into the receipt.
            self.assertNotIn("super-secret-value-999", receipt.steps[0].summary)

    def test_cli_run_outputs_pure_json_stdout_and_osc_stderr(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            spec_path = Path(tmp) / "wu.json"
            spec_path.write_text(
                json.dumps({
                    "work_unit_id": "wu-cli-1",
                    "task_ref": "afo-1l6",
                    "runtime": "native",
                    "steps": [{"id": "ok", "kind": "exec", "cmd": [sys.executable, "-c", "print('cli ok')"]}],
                }),
                encoding="utf-8",
            )
            res = subprocess.run(
                [sys.executable, str(CLI), "run", "--spec", str(spec_path), "--cwd", tmp, "--osc7501"],
                capture_output=True,
                text=True,
                check=True,
            )
            payload = json.loads(res.stdout)
            self.assertEqual(payload["status"], "succeeded")
            self.assertEqual(payload["steps"][0]["summary"], "cli ok")
            self.assertIn("\x1b]7501;", res.stderr)


HAS_POSTGRES = all(shutil.which(b) for b in ("initdb", "pg_ctl", "psql"))


@unittest.skipUnless(HAS_POSTGRES, "PostgreSQL binaries (initdb/pg_ctl/psql) not in PATH")
class TestPostgresPgwirePlacement(unittest.TestCase):
    """Real ephemeral PostgreSQL integration test (Unix socket only, zero host state)."""

    @classmethod
    def setUpClass(cls) -> None:
        # Unix socket paths have a ~104-byte OS limit; keep the temp dir short.
        cls._tmp = tempfile.TemporaryDirectory(prefix="afopg-")
        base = Path(cls._tmp.name)
        cls.pgdata = base / "data"
        cls.sockdir = base / "sock"
        cls.sockdir.mkdir()

        subprocess.run(
            ["initdb", "-D", str(cls.pgdata), "-A", "trust", "--no-locale", "-E", "UTF8"],
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            [
                "pg_ctl",
                "-D",
                str(cls.pgdata),
                "-l",
                str(base / "pg.log"),
                "-o",
                f"-k {cls.sockdir} -h ''",
                "start",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        cls.dsn = f"postgresql:///postgres?host={cls.sockdir}"
        cls.queue = PostgresWorkQueue(cls.dsn)
        cls.queue.init_schema(SCHEMA)

    @classmethod
    def tearDownClass(cls) -> None:
        subprocess.run(
            ["pg_ctl", "-D", str(cls.pgdata), "-m", "immediate", "stop"],
            capture_output=True,
            text=True,
        )
        cls._tmp.cleanup()

    def test_capability_capacity_placement_fencing_and_reclaim(self) -> None:
        # Register two heterogeneous nodes: small Wasm node vs. large KVM/GPU node.
        self.queue.register_node(
            "node-wasm",
            capabilities=["x86_64-linux", "wasm-component"],
            free_ram_mb=512,
            max_slots=2,
            meta={"tier": "edge"},
        )
        self.queue.register_node(
            "node-kvm",
            capabilities=["x86_64-linux", "nixos-microvm", "amd-radv"],
            free_ram_mb=8192,
            max_slots=1,
            meta={"tier": "workstation"},
        )

        # Enqueue a microVM + GPU Work Unit requiring 2048 MiB RAM.
        wu_gpu = parse_work_unit({
            "work_unit_id": "wu-pg-gpu-1",
            "task_ref": "dbox-xqb",
            "runtime": "nixos-microvm",
            "required_caps": ["nixos-microvm", "amd-radv"],
            "min_ram_mb": 2048,
            "steps": [{"id": "check", "kind": "exec", "cmd": [sys.executable, "-c", "print('gpu ok')"]}],
        })
        self.queue.enqueue(wu_gpu)

        # node-wasm lacks capabilities and RAM, so it must claim nothing.
        self.assertIsNone(self.queue.claim_next("node-wasm"))

        # node-kvm matches and receives fencing_token=1.
        leased = self.queue.claim_next("node-kvm", lease_seconds=60)
        self.assertIsNotNone(leased)
        assert leased is not None
        self.assertEqual(leased.work_unit_id, "wu-pg-gpu-1")
        self.assertEqual(leased.fencing_token, 1)

        # Enqueue a second eligible Work Unit; node-kvm has max_slots=1 so it cannot over-claim.
        wu_gpu2 = parse_work_unit({
            "work_unit_id": "wu-pg-gpu-2",
            "task_ref": "dbox-xqb",
            "runtime": "nixos-microvm",
            "required_caps": ["nixos-microvm"],
            "min_ram_mb": 1024,
            "steps": [{"id": "check", "kind": "exec", "cmd": [sys.executable, "-c", "print('gpu2 ok')"]}],
        })
        self.queue.enqueue(wu_gpu2)
        self.assertIsNone(self.queue.claim_next("node-kvm"))

        # Stale fencing token (0 or 99) must be rejected.
        self.assertFalse(self.queue.complete("wu-pg-gpu-1", 0, {"status": "succeeded"}))
        self.assertFalse(self.queue.complete("wu-pg-gpu-1", 99, {"status": "succeeded"}))

        # Execute deterministically and commit with the valid fencing token.
        with tempfile.TemporaryDirectory() as run_tmp:
            receipt = execute_work_unit(leased.spec, cwd=run_tmp, log_dir=Path(run_tmp) / "logs", block_ref="block:kvm1")
        self.assertTrue(self.queue.complete("wu-pg-gpu-1", leased.fencing_token, receipt.to_dict()))

        # Verify jsonb receipt persisted and slot released so node-kvm can now claim wu-pg-gpu-2 via CLI!
        rows = self.queue.list_work_units("wu-pg-gpu-1")
        self.assertEqual(rows[0]["status"], "succeeded")
        self.assertEqual(rows[0]["receipt_json"]["steps"][0]["summary"], "gpu ok")
        self.assertEqual(rows[0]["receipt_json"]["block_ref"], "block:kvm1")

        # Exercise afo-exec-block pg-worker --once end-to-end on wu-pg-gpu-2.
        res = subprocess.run(
            [
                sys.executable,
                str(CLI),
                "pg-worker",
                "--dsn",
                self.dsn,
                "--node",
                "node-kvm",
                "--once",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        worker_out = json.loads(res.stdout)
        self.assertTrue(worker_out["committed"])
        self.assertEqual(worker_out["receipt"]["work_unit_id"], "wu-pg-gpu-2")
        self.assertEqual(worker_out["receipt"]["status"], "succeeded")

        # Test expired-lease reclamation and fencing_token increment on retry.
        wu_exp = parse_work_unit({
            "work_unit_id": "wu-pg-exp-1",
            "task_ref": "afo-1l6",
            "runtime": "wasm",
            "required_caps": ["wasm-component"],
            "min_ram_mb": 128,
            "steps": [{"id": "ok", "kind": "exec", "cmd": [sys.executable, "-c", "print('retried')"]}],
        })
        self.queue.enqueue(wu_exp)
        first_lease = self.queue.claim_next("node-wasm", lease_seconds=-5)
        assert first_lease is not None
        self.assertEqual(first_lease.fencing_token, 1)

        reclaimed = self.queue.reclaim_expired_leases()
        self.assertEqual(reclaimed, ["wu-pg-exp-1"])

        # Re-claim gets fencing_token=2; old worker with token=1 is fenced out.
        second_lease = self.queue.claim_next("node-wasm", lease_seconds=60)
        assert second_lease is not None
        self.assertEqual(second_lease.fencing_token, 2)
        self.assertFalse(self.queue.complete("wu-pg-exp-1", first_lease.fencing_token, {"status": "succeeded"}))
        self.assertTrue(self.queue.complete("wu-pg-exp-1", second_lease.fencing_token, {"status": "succeeded"}))

        # Audit log captured the full lifecycle transactionally.
        events = [e["event_type"] for e in self.queue.list_events("wu-pg-exp-1")]
        self.assertEqual(events, ["queued", "leased", "lease_expired", "leased", "succeeded"])


if __name__ == "__main__":
    unittest.main()
