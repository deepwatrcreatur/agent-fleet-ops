import shutil
import tempfile
import unittest
from pathlib import Path

from afo.credential_broker import BrokerError, CredentialBroker, make_signed_request
from afo.node_auth import NodeAuthError, generate_keypair


@unittest.skipUnless(shutil.which("openssl"), "no openssl")
class CredentialBrokerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="afobroker-")
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.broker_key = base / "broker.key"
        self.worker_key = base / "worker.key"
        self.other_key = base / "other.key"
        self.broker_id = generate_keypair(self.broker_key)
        self.worker_id = generate_keypair(self.worker_key)
        self.other_id = generate_keypair(self.other_key)
        self.broker = CredentialBroker(
            self.broker_key,
            {self.worker_id: {"scopes": ["attic:push", "github:read"], "max_ttl_s": 120}},
        )

    def test_issue_verify_scope_ttl_replay_and_forged_rejection(self):
        now = 1_800_000_000
        req = make_signed_request(self.worker_key, "attic:push", ttl_s=600, now=now)
        issued = self.broker.issue(req, now=now)
        # Broker caps TTL to policy max_ttl_s (120).
        self.assertEqual(issued["claims"]["exp"] - issued["claims"]["iat"], 120)

        claims = CredentialBroker.verify_token(
            issued["token"],
            broker_node_id=self.broker_id,
            required_scope="attic:push",
            now=now + 60,
        )
        self.assertEqual(claims["sub"], self.worker_id)

        # Wrong scope fails closed.
        with self.assertRaises(BrokerError):
            CredentialBroker.verify_token(
                issued["token"],
                broker_node_id=self.broker_id,
                required_scope="github:write",
                now=now + 60,
            )

        # Expired token fails closed.
        with self.assertRaises(BrokerError):
            CredentialBroker.verify_token(
                issued["token"],
                broker_node_id=self.broker_id,
                required_scope="attic:push",
                now=now + 121,
            )

        # Replaying the exact same signed request nonce fails closed.
        with self.assertRaises(BrokerError):
            self.broker.issue(req, now=now)

        # Unauthorized scope for known node fails closed.
        bad_scope = make_signed_request(self.worker_key, "github:admin", now=now)
        with self.assertRaises(BrokerError):
            self.broker.issue(bad_scope, now=now)

        # Unknown node fails closed.
        unknown_req = make_signed_request(self.other_key, "attic:push", now=now)
        with self.assertRaises(BrokerError):
            self.broker.issue(unknown_req, now=now)

        # Forged node_id (signed by other_key claiming worker_id) fails signature check.
        forged = make_signed_request(self.other_key, "attic:push", now=now)
        forged["payload"]["node_id"] = self.worker_id
        with self.assertRaises(NodeAuthError):
            self.broker.issue(forged, now=now)


if __name__ == "__main__":
    unittest.main()
