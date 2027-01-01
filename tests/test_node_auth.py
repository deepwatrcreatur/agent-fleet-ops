"""Ed25519 node identity tests: openssl crypto plus live PostgreSQL integration."""
from __future__ import annotations

import json
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from afo.backends.postgres import PostgresWorkQueue, _dollar_quote
from afo.node_auth import (
    AuthenticatedWorkQueue,
    NodeAuthError,
    canonical_json,
    generate_keypair,
    public_key_hex,
    sign_envelope,
    verify_envelope,
)
from afo.work_units import execute_work_unit, parse_work_unit

CLI = ROOT / "bin" / "afo-node-auth"

# RFC 8032 section 7.1, test 1 (published test vector, not a live key).
RFC8032_SEED = "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60"
RFC8032_PUBLIC = "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a"


def run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, "-B", str(CLI), *args], capture_output=True, text=True)


class TestNodeAuthCrypto(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.key = self.tmp / "node.pem"
        self.node_id = generate_keypair(self.key)

    def test_keygen_permissions_node_id_and_no_overwrite(self) -> None:
        self.assertEqual(stat.S_IMODE(self.key.stat().st_mode), 0o600)
        self.assertRegex(self.node_id, r"\A[0-9a-f]{64}\Z")
        self.assertEqual(public_key_hex(self.key), self.node_id)
        before = self.key.read_bytes()
        with self.assertRaises(NodeAuthError):
            generate_keypair(self.key)
        self.assertEqual(self.key.read_bytes(), before)

    def test_reads_afo_iroh_hex_and_raw_seed_files(self) -> None:
        # `afo-iroh keygen` writes the seed as 64 hex characters plus a newline.
        iroh_key = self.tmp / "iroh.key"
        iroh_key.write_text(RFC8032_SEED + "\n", encoding="ascii")
        raw_key = self.tmp / "raw.key"
        raw_key.write_bytes(bytes.fromhex(RFC8032_SEED))
        for key in (iroh_key, raw_key):
            with self.subTest(key=key.name):
                self.assertEqual(public_key_hex(key), RFC8032_PUBLIC)
                envelope = sign_envelope(key, "test", {"n": 1})
                self.assertTrue(verify_envelope(envelope, expected_node_id=RFC8032_PUBLIC))

    def test_rejects_unusable_key_files(self) -> None:
        bad = self.tmp / "bad.key"
        bad.write_text("not a key\n", encoding="ascii")
        x25519 = self.tmp / "x25519.pem"
        subprocess.run(["openssl", "genpkey", "-algorithm", "X25519", "-out", str(x25519)],
                       check=True, capture_output=True)
        for key in (bad, x25519, self.tmp / "missing.key"):
            with self.subTest(key=key.name), self.assertRaises(NodeAuthError):
                public_key_hex(key)

    def test_canonical_json(self) -> None:
        self.assertEqual(canonical_json({"b": [1, True], "a": "é"}), '{"a":"é","b":[1,true]}'.encode())
        for bad in ({"x": float("nan")}, {1: "x"}, {"x": object()}, {"x": "\ud800"}):
            with self.subTest(bad=repr(bad)), self.assertRaises(NodeAuthError):
                canonical_json(bad)

    def test_sign_verify_round_trip_and_tamper_detection(self) -> None:
        envelope = sign_envelope(self.key, "test", {"receipt": {"status": "failed"}})
        self.assertEqual(set(envelope), {"version", "kind", "node_id", "payload", "signature_b64"})
        wire = json.loads(json.dumps(envelope))
        self.assertTrue(verify_envelope(wire, expected_node_id=self.node_id, expected_kind="test"))

        other_id = generate_keypair(self.tmp / "other.pem")
        tampered = {
            "payload": {"receipt": {"status": "succeeded"}},
            "kind": "other",
            "node_id": other_id,
            "version": 2,
            "signature_b64": "AAAA",
        }
        for field, value in tampered.items():
            with self.subTest(field=field), self.assertRaises(NodeAuthError):
                verify_envelope({**envelope, field: value})
        with self.assertRaises(NodeAuthError):
            verify_envelope(envelope, expected_node_id=other_id)
        with self.assertRaises(NodeAuthError):
            verify_envelope(envelope, expected_kind="other")

    def test_wrong_key_cannot_impersonate(self) -> None:
        other = self.tmp / "other.pem"
        generate_keypair(other)
        forged = {**sign_envelope(other, "test", {"n": 1}), "node_id": self.node_id}
        with self.assertRaisesRegex(NodeAuthError, "verification failed"):
            verify_envelope(forged, expected_node_id=self.node_id)

    def test_cli_keygen_and_node_id(self) -> None:
        path = self.tmp / "nested" / "cli.pem"
        res = run_cli("keygen", "--out", str(path))
        self.assertEqual(res.returncode, 0, res.stderr)
        out = json.loads(res.stdout)
        self.assertEqual(out["key_path"], str(path))
        self.assertEqual(run_cli("node-id", "--key", str(path)).stdout.strip(), out["node_id"])
        self.assertEqual(run_cli("keygen", "--out", str(path)).returncode, 2)


HAS_POSTGRES = all(shutil.which(b) for b in ("initdb", "pg_ctl", "psql"))


@unittest.skipUnless(HAS_POSTGRES, "PostgreSQL binaries (initdb/pg_ctl/psql) not in PATH")
class TestNodeAuthPostgres(unittest.TestCase):
    """Real ephemeral PostgreSQL (Unix socket only, zero host state).

    Tests share one database and stay apart through fresh keys, per-test
    capability tags and distinct Work Unit IDs.
    """

    @classmethod
    def setUpClass(cls) -> None:
        # Unix socket paths have a ~104-byte OS limit; keep the temp dir short.
        tmp = tempfile.TemporaryDirectory(prefix="afona-")
        cls.addClassCleanup(tmp.cleanup)
        base = Path(tmp.name)
        pgdata, sockdir = base / "data", base / "sock"
        sockdir.mkdir()
        subprocess.run(["initdb", "-D", str(pgdata), "-A", "trust", "--no-locale", "-E", "UTF8"],
                       check=True, capture_output=True)
        cls.addClassCleanup(subprocess.run, ["pg_ctl", "-D", str(pgdata), "-m", "immediate", "stop"],
                            capture_output=True)
        subprocess.run(["pg_ctl", "-D", str(pgdata), "-l", str(base / "pg.log"),
                        "-o", f"-k {sockdir} -h ''", "start"], check=True, capture_output=True)
        cls.dsn = f"postgresql:///postgres?host={sockdir}"
        cls.queue = PostgresWorkQueue(cls.dsn)
        cls.auth = AuthenticatedWorkQueue(cls.queue)
        # Applying the schema twice proves both files are idempotent.
        for _ in range(2):
            res = run_cli("pg-init", "--dsn", cls.dsn)
            assert res.returncode == 0, res.stderr

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.key_a, self.key_b = self.tmp / "a.pem", self.tmp / "b.pem"
        generate_keypair(self.key_a)
        generate_keypair(self.key_b)
        self.cap = f"cap-{self._testMethodName}"
        self.node_a = self.auth.register_authenticated_node(
            self.key_a, capabilities=[self.cap], free_ram_mb=4096, meta={"tier": "test"})
        self.node_b = self.auth.register_authenticated_node(
            self.key_b, capabilities=["cap-b"], free_ram_mb=4096)

    def _enqueue(self, wu_id: str) -> None:
        self.queue.enqueue(parse_work_unit({
            "work_unit_id": wu_id,
            "task_ref": "afo-7w9",
            "runtime": "native",
            "required_caps": [self.cap],
            "steps": [{"id": "ok", "kind": "exec", "cmd": [sys.executable, "-c", "print('signed ok')"]}],
        }))

    def _row(self, table: str, key: str, value: str) -> dict:
        return json.loads(self.queue._run_sql(
            f"SELECT row_to_json(t) FROM {table} t WHERE {key} = '{value}';"))

    def test_registration_binds_key_and_signs_event(self) -> None:
        row = self._row("nodes", "node_id", self.node_a)
        self.assertEqual(row["public_key_hex"], self.node_a)
        self.assertEqual(row["iroh_node_id"], self.node_a)
        events = [e for e in self.queue.list_events() if e["node_id"] == self.node_a]
        self.assertEqual([e["event_type"] for e in events], ["node_registered"])
        self.assertIsNone(events[0]["work_unit_id"])
        self.assertTrue(verify_envelope(
            events[0]["payload_json"], expected_node_id=self.node_a, expected_kind="node_registered"))

    def test_impersonation_rejected_then_signed_receipt_and_tamper_detection(self) -> None:
        self._enqueue("wu-1")
        self.assertIsNone(self.auth.claim_next(self.key_b))
        leased = self.auth.claim_next(self.key_a)
        assert leased is not None
        self.assertEqual(leased.fencing_token, 1)

        before = self._row("work_units", "work_unit_id", "wu-1")
        events_before = self.queue.list_events()
        with self.assertRaises(NodeAuthError):
            self.auth.complete_signed(self.key_b, "wu-1", 1, {"status": "succeeded", "fake": True})
        self.assertEqual(self._row("work_units", "work_unit_id", "wu-1"), before)
        self.assertEqual(self.queue.list_events(), events_before)
        self.assertEqual(before["status"], "leased")
        self.assertEqual(before["node_id"], self.node_a)
        self.assertIsNone(before["receipt_json"])

        receipt = execute_work_unit(leased.spec, cwd=self.tmp, log_dir=self.tmp / "logs").to_dict()
        self.assertFalse(self.auth.complete_signed(self.key_a, "wu-1", 99, receipt))
        self.assertTrue(self.auth.complete_signed(self.key_a, "wu-1", 1, receipt))
        self.assertFalse(self.auth.complete_signed(self.key_a, "wu-1", 1, receipt))
        self.assertTrue(self.auth.verify_stored_receipt("wu-1"))
        self.assertEqual(self._row("nodes", "node_id", self.node_a)["active_slots"], 0)
        res = run_cli("pg-verify", "--dsn", self.dsn, "--id", "wu-1")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(json.loads(res.stdout),
                         {"work_unit_id": "wu-1", "valid": True, "node_id": self.node_a})

        # Each post-commit mutation must fail on its own, so restore the row in between.
        good = _dollar_quote(json.dumps(self._row("work_units", "work_unit_id", "wu-1")))
        mutations = {
            "receipt": "receipt_json = jsonb_set(receipt_json, '{duration_ms}', '999999')",
            "status": "status = 'failed'",
            "token": "fencing_token = 2",
            "node": f"node_id = '{self.node_b}'",
            "signature": "receipt_signature = NULL",
        }
        for name, assignment in mutations.items():
            with self.subTest(mutation=name):
                self.queue._run_sql(f"UPDATE work_units SET {assignment} WHERE work_unit_id = 'wu-1';")
                with self.assertRaises(NodeAuthError):
                    self.auth.verify_stored_receipt("wu-1")
                res = run_cli("pg-verify", "--dsn", self.dsn, "--id", "wu-1")
                self.assertEqual(res.returncode, 1, res.stderr)
                self.assertFalse(json.loads(res.stdout)["valid"])
                self.queue._run_sql(f"""
                UPDATE work_units w
                SET status = g.status, node_id = g.node_id, fencing_token = g.fencing_token,
                    receipt_json = g.receipt_json, receipt_signature = g.receipt_signature
                FROM jsonb_populate_record(NULL::work_units, {good}::jsonb) g
                WHERE w.work_unit_id = g.work_unit_id;""")
                self.assertTrue(self.auth.verify_stored_receipt("wu-1"))

    def test_receipt_survives_jsonb_normalization(self) -> None:
        self._enqueue("wu-json")
        assert self.auth.claim_next(self.key_a) is not None
        receipt = {"status": "succeeded", "é☃": "naïve \u2028 \"q\" $$ \\", "big": 2**70,
                   "floats": [1.0, 0.1, -0.0, 1e16, 1.5e17, 1e23, 1.7976931348623157e308, 1e-7, 5e-324]}
        self.assertTrue(self.auth.complete_signed(self.key_a, "wu-json", 1, receipt))
        self.assertTrue(self.auth.verify_stored_receipt("wu-json"))

    def test_stale_holder_is_fenced_not_treated_as_impersonation(self) -> None:
        self._enqueue("wu-stale")
        assert self.auth.claim_next(self.key_a, lease_seconds=-5) is not None
        self.assertEqual(self.queue.reclaim_expired_leases(), ["wu-stale"])
        self.auth.register_authenticated_node(self.key_b, capabilities=[self.cap], free_ram_mb=4096)
        second = self.auth.claim_next(self.key_b)
        assert second is not None
        self.assertEqual(second.fencing_token, 2)
        self.assertFalse(self.auth.complete_signed(self.key_a, "wu-stale", 1, {"status": "succeeded"}))
        self.assertEqual(self._row("work_units", "work_unit_id", "wu-stale")["status"], "leased")

    def test_unsigned_receipt_and_unregistered_key(self) -> None:
        self._enqueue("wu-unsigned")
        assert self.auth.claim_next(self.key_a) is not None
        self.assertTrue(self.queue.complete("wu-unsigned", 1, {"status": "succeeded"}))
        for wu_id in ("wu-unsigned", "wu-missing"):
            self.assertEqual(run_cli("pg-verify", "--dsn", self.dsn, "--id", wu_id).returncode, 1)

        # A legacy registration under a hex ID does not count as key-authenticated.
        key_c = self.tmp / "c.pem"
        self.queue.register_node(generate_keypair(key_c), capabilities=[self.cap], free_ram_mb=4096)
        with self.assertRaises(NodeAuthError):
            self.auth.claim_next(key_c)

    def test_cli_register_worker_verify_with_afo_iroh_key(self) -> None:
        key = self.tmp / "iroh.key"
        key.write_text(RFC8032_SEED + "\n", encoding="ascii")
        self._enqueue("wu-cli")
        res = run_cli("pg-register", "--dsn", self.dsn, "--key", str(key), "--cap", self.cap, "--ram-mb", "1024")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(json.loads(res.stdout)["node_id"], RFC8032_PUBLIC)

        worker = ("pg-worker", "--dsn", self.dsn, "--key", str(key), "--cwd", str(self.tmp),
                  "--log-dir", str(self.tmp / "logs"), "--once", "--osc7501")
        res = run_cli(*worker)
        self.assertEqual(res.returncode, 0, res.stderr)
        out = json.loads(res.stdout)
        self.assertTrue(out["committed"])
        self.assertEqual(out["node_id"], RFC8032_PUBLIC)
        self.assertIn("\x1b]7501;", res.stderr)
        self.assertEqual(run_cli("pg-verify", "--dsn", self.dsn, "--id", "wu-cli").returncode, 0)
        self.assertEqual(json.loads(run_cli(*worker).stdout)["status"], "idle")


if __name__ == "__main__":
    unittest.main()
