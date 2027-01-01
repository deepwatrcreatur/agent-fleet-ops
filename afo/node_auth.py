"""Ed25519 node identity and signed Work Unit receipts.

A node's ID is its raw 32-byte Ed25519 public key in lowercase hex, which is the
same value `iroh` calls a NodeId (EndpointId). Signing and verification go
through the OpenSSL 3.x CLI so the `afo/` package remains stdlib-only.
"""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import tempfile
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping, Sequence

from afo.backends.postgres import (
    LeasedWorkUnit,
    PostgresWorkQueue,
    _dollar_quote,
    _sql_jsonb,
    _sql_text_array,
    default_schema_path,
)

ENVELOPE_VERSION = 1
KIND_NODE_REGISTERED = "node_registered"
KIND_RECEIPT = "work_unit_receipt"

# Fixed DER headers in front of the raw 32-byte key (RFC 8410).
_SPKI_PREFIX = bytes.fromhex("302a300506032b6570032100")
_PKCS8_PREFIX = bytes.fromhex("302e020100300506032b657004220420")

_NODE_ID_RE = re.compile(r"[0-9a-f]{64}")
_SEED_HEX_RE = re.compile(rb"[0-9a-fA-F]{64}")
# No newline allowed: it separates the kind from the payload in the signed bytes.
_KIND_RE = re.compile(r"[A-Za-z0-9_.:-]+")


class NodeAuthError(RuntimeError):
    """Raised when an identity, signature or signed receipt is not valid."""


class OpensslError(NodeAuthError):
    """Raised when the openssl CLI itself cannot do its job."""


def _openssl(args: Sequence[str], stdin: bytes = b"") -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(["openssl", *args], input=stdin, capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise OpensslError(f"failed to run openssl: {exc}") from exc


def _pem(label: str, der: bytes) -> bytes:
    body = base64.encodebytes(der).decode("ascii")
    return f"-----BEGIN {label}-----\n{body}-----END {label}-----\n".encode("ascii")


def _load_private_pem(key_path: str | Path) -> bytes:
    """Read a PEM key, an `afo-iroh keygen` hex seed, or a raw 32-byte seed."""
    try:
        data = Path(key_path).read_bytes()
    except OSError as exc:
        raise NodeAuthError(f"cannot read key file: {exc}") from exc
    if len(data) == 32:
        return _pem("PRIVATE KEY", _PKCS8_PREFIX + data)
    text = data.strip()
    if _SEED_HEX_RE.fullmatch(text):
        return _pem("PRIVATE KEY", _PKCS8_PREFIX + bytes.fromhex(text.decode("ascii")))
    if text.startswith(b"-----BEGIN "):
        return data
    raise NodeAuthError(f"{key_path}: not a PEM key, 64-hex seed or raw 32-byte seed")


def _public_hex(private_pem: bytes) -> str:
    # The empty passphrase makes an encrypted key fail instead of prompting.
    res = _openssl(["pkey", "-passin", "pass:", "-pubout", "-outform", "DER"], private_pem)
    der = res.stdout
    if res.returncode != 0 or len(der) != 44 or not der.startswith(_SPKI_PREFIX):
        raise NodeAuthError("key file does not hold a usable unencrypted Ed25519 private key")
    return der[len(_SPKI_PREFIX):].hex()


def generate_keypair(key_path: str | Path) -> str:
    """Create a 0600 PEM private key and return its node_id. Never overwrites."""
    res = _openssl(["genpkey", "-algorithm", "ED25519"])
    if res.returncode != 0:
        raise OpensslError(f"openssl genpkey failed: {res.stderr.decode(errors='replace').strip()}")
    node_id = _public_hex(res.stdout)
    path = Path(key_path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(res.stdout)
    except OSError as exc:
        raise NodeAuthError(f"cannot create key file: {exc}") from exc
    return node_id


def public_key_hex(key_path: str | Path) -> str:
    """Derive the 64-hex node_id from a private key file."""
    return _public_hex(_load_private_pem(key_path))


def _normalize(value: Any) -> Any:
    """Map values to the form they have after a round trip through jsonb."""
    if isinstance(value, Mapping):
        if not all(isinstance(key, str) for key in value):
            raise NodeAuthError("canonical JSON requires string object keys")
        return {key: _normalize(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normalize(item) for item in value]
    if isinstance(value, float):
        if value == 0:
            return 0.0  # jsonb drops the sign of -0.0
        if "e+" in repr(value):
            return int(Decimal(repr(value)))  # jsonb expands 1e+16 to an integer
    return value


def canonical_json(obj: Any) -> bytes:
    """Deterministic UTF-8 JSON, stable across a PostgreSQL jsonb round trip."""
    try:
        return json.dumps(
            _normalize(obj),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise NodeAuthError(f"value has no canonical JSON form: {exc}") from exc


def _signed_bytes(kind: Any, payload: Any) -> bytes:
    if not isinstance(kind, str) or not _KIND_RE.fullmatch(kind):
        raise NodeAuthError("invalid envelope kind")
    return f"afo-node-auth:v1:{kind}\n".encode() + canonical_json(payload)


def sign_envelope(key_path: str | Path, kind: str, payload: Any) -> dict[str, Any]:
    """Sign payload under a domain-separated kind and return the JSON envelope."""
    message = _signed_bytes(kind, payload)
    private_pem = _load_private_pem(key_path)
    node_id = _public_hex(private_pem)
    # One-shot Ed25519 needs the message in a regular file; the key stays on stdin.
    with tempfile.NamedTemporaryFile(prefix="afo-sign-") as msg:
        msg.write(message)
        msg.flush()
        res = _openssl(
            ["pkeyutl", "-sign", "-rawin", "-inkey", "/dev/stdin", "-passin", "pass:", "-in", msg.name],
            private_pem,
        )
    if res.returncode != 0 or len(res.stdout) != 64:
        raise OpensslError(
            f"openssl signing failed (OpenSSL 3.x required): {res.stderr.decode(errors='replace').strip()}"
        )
    return {
        "version": ENVELOPE_VERSION,
        "kind": kind,
        "node_id": node_id,
        "payload": payload,
        "signature_b64": base64.b64encode(res.stdout).decode("ascii"),
    }


def verify_envelope(
    envelope: Any,
    *,
    expected_node_id: str | None = None,
    expected_kind: str | None = None,
) -> bool:
    """Return True if the envelope is authentic, otherwise raise NodeAuthError."""
    if not isinstance(envelope, Mapping) or "payload" not in envelope:
        raise NodeAuthError("malformed envelope")
    if envelope.get("version") != ENVELOPE_VERSION:
        raise NodeAuthError("unsupported envelope version")
    node_id, kind = envelope.get("node_id"), envelope.get("kind")
    if not isinstance(node_id, str) or not _NODE_ID_RE.fullmatch(node_id):
        raise NodeAuthError("envelope node_id is not a 64-hex Ed25519 public key")
    if expected_node_id is not None and node_id != expected_node_id:
        raise NodeAuthError("envelope was signed by a different node")
    if expected_kind is not None and kind != expected_kind:
        raise NodeAuthError("envelope has an unexpected kind")
    message = _signed_bytes(kind, envelope["payload"])
    try:
        signature = base64.b64decode(envelope.get("signature_b64"), validate=True)
    except (TypeError, ValueError) as exc:
        raise NodeAuthError("envelope signature is not valid base64") from exc
    if len(signature) != 64:
        raise NodeAuthError("envelope signature is not 64 bytes")

    with tempfile.TemporaryDirectory(prefix="afo-verify-") as tmp:
        msg_path, sig_path = Path(tmp) / "msg", Path(tmp) / "sig"
        msg_path.write_bytes(message)
        sig_path.write_bytes(signature)
        res = _openssl(
            ["pkeyutl", "-verify", "-rawin", "-pubin", "-inkey", "/dev/stdin",
             "-in", str(msg_path), "-sigfile", str(sig_path)],
            _pem("PUBLIC KEY", _SPKI_PREFIX + bytes.fromhex(node_id)),
        )
    if res.returncode != 0:
        raise NodeAuthError("signature verification failed")
    return True


def _receipt_payload(work_unit_id: str, fencing_token: int, receipt: Any) -> dict[str, Any]:
    return {"work_unit_id": work_unit_id, "fencing_token": fencing_token, "receipt": receipt}


def _final_status(receipt: Any) -> str:
    succeeded = isinstance(receipt, Mapping) and receipt.get("status") == "succeeded"
    return "succeeded" if succeeded else "failed"


class AuthenticatedWorkQueue:
    """PostgresWorkQueue wrapper whose node identity always comes from a key file."""

    def __init__(self, queue: PostgresWorkQueue | str) -> None:
        self.queue = PostgresWorkQueue(queue) if isinstance(queue, str) else queue

    def init_schema(self) -> None:
        """Apply sql/work_units.sql, then the additive sql/node_auth.sql."""
        base = default_schema_path()
        self.queue.init_schema(base)
        self.queue.init_schema(base.with_name("node_auth.sql"))

    def register_authenticated_node(
        self,
        key_path: str | Path,
        *,
        capabilities: Sequence[str],
        free_ram_mb: int,
        max_slots: int = 4,
        meta: Mapping[str, Any] | None = None,
    ) -> str:
        """Register (or heartbeat) the key's node with a signed audit event."""
        envelope = sign_envelope(key_path, KIND_NODE_REGISTERED, {
            "capabilities": list(capabilities),
            "free_ram_mb": int(free_ram_mb),
            "max_slots": int(max_slots),
            "meta": dict(meta or {}),
            "issued_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        })
        node_id = envelope["node_id"]
        node_q = _dollar_quote(node_id)
        self.queue._run_sql(f"""
        WITH registered AS (
          INSERT INTO nodes (node_id, public_key_hex, iroh_node_id, capabilities,
                             free_ram_mb, max_slots, heartbeat_at, meta_json)
          VALUES ({node_q}, {node_q}, {node_q}, {_sql_text_array(capabilities)},
                  {int(free_ram_mb)}, {int(max_slots)}, now(), {_sql_jsonb(dict(meta or {}))})
          ON CONFLICT (node_id) DO UPDATE SET
            public_key_hex = EXCLUDED.public_key_hex,
            iroh_node_id   = EXCLUDED.iroh_node_id,
            capabilities   = EXCLUDED.capabilities,
            free_ram_mb    = EXCLUDED.free_ram_mb,
            max_slots      = EXCLUDED.max_slots,
            heartbeat_at   = now(),
            meta_json      = EXCLUDED.meta_json
          RETURNING node_id
        )
        INSERT INTO work_unit_events (node_id, event_type, payload_json)
        SELECT node_id, {_dollar_quote(KIND_NODE_REGISTERED)}, {_sql_jsonb(envelope)}
        FROM registered;
        """, tuples_only=False)
        return node_id

    def claim_next(
        self, key_path: str | Path, *, lease_seconds: int = 300, runtime: str | None = None
    ) -> LeasedWorkUnit | None:
        """Claim as the key's node_id, which must be registered with its key."""
        node_id = public_key_hex(key_path)
        # Checked up front: complete_signed would refuse the receipt after the work ran.
        registered = self.queue._run_sql(
            f"SELECT count(*) FROM nodes WHERE node_id = {_dollar_quote(node_id)} AND public_key_hex = node_id;"
        )
        if registered != "1":
            raise NodeAuthError(f"node {node_id} is not registered with its public key")
        return self.queue.claim_next(node_id, lease_seconds=lease_seconds, runtime=runtime)

    def complete_signed(
        self,
        key_path: str | Path,
        work_unit_id: str,
        fencing_token: int,
        receipt: Mapping[str, Any],
    ) -> bool:
        """Sign and persist a receipt iff the signer holds the active lease.

        Returns False for a stale or finished lease, and raises NodeAuthError if
        the lease named by fencing_token is held by another node. Neither case
        changes the database.
        """
        token = int(fencing_token)
        receipt = dict(receipt)
        envelope = sign_envelope(key_path, KIND_RECEIPT, _receipt_payload(work_unit_id, token, receipt))
        del envelope["payload"]
        signer = envelope["node_id"]
        status = _final_status(receipt)
        event = {"status": status, "receipt_signature": envelope}
        wu_q, signer_q, status_q = map(_dollar_quote, (work_unit_id, signer, status))
        out = self.queue._run_sql(f"""
        WITH updated AS (
          UPDATE work_units w
          SET status            = {status_q},
              receipt_json      = {_sql_jsonb(receipt)},
              receipt_signature = {_sql_jsonb(envelope)},
              lease_until       = NULL,
              updated_at        = now()
          FROM nodes n
          WHERE w.work_unit_id = {wu_q}
            AND w.fencing_token = {token}
            AND w.status IN ('leased', 'running')
            AND w.node_id = {signer_q}
            AND n.node_id = w.node_id
            AND n.public_key_hex = {signer_q}
          RETURNING w.work_unit_id, w.node_id, w.fencing_token
        ),
        release_slot AS (
          UPDATE nodes n
          SET active_slots = GREATEST(0, n.active_slots - 1),
              heartbeat_at = now()
          FROM updated u
          WHERE n.node_id = u.node_id
        ),
        audit AS (
          INSERT INTO work_unit_events (work_unit_id, fencing_token, node_id, event_type, payload_json)
          SELECT work_unit_id, fencing_token, node_id, {status_q}, {_sql_jsonb(event)}
          FROM updated
        )
        SELECT count(*) FROM updated;
        """)
        if out == "1":
            return True
        impersonated = self.queue._run_sql(f"""
        SELECT count(*) FROM work_units
        WHERE work_unit_id = {wu_q}
          AND fencing_token = {token}
          AND status IN ('leased', 'running')
          AND node_id <> {signer_q};
        """)
        if impersonated == "1":
            raise NodeAuthError(f"node {signer} does not hold the lease on {work_unit_id}")
        return False

    def verify_stored_receipt(self, work_unit_id: str) -> bool:
        """Verify the stored receipt end to end: True, or NodeAuthError with the reason."""
        out = self.queue._run_sql(f"""
        SELECT json_build_object(
          'status', w.status,
          'node_id', w.node_id,
          'public_key_hex', n.public_key_hex,
          'fencing_token', w.fencing_token,
          'receipt_json', w.receipt_json,
          'receipt_signature', w.receipt_signature
        )::text
        FROM work_units w LEFT JOIN nodes n USING (node_id)
        WHERE w.work_unit_id = {_dollar_quote(work_unit_id)};
        """)
        if not out:
            raise NodeAuthError("Work Unit not found")
        row = json.loads(out)
        if row["receipt_json"] is None:
            raise NodeAuthError("Work Unit has no receipt")
        if not isinstance(row["receipt_signature"], dict):
            raise NodeAuthError("receipt is unsigned")
        if row["node_id"] is None or row["public_key_hex"] != row["node_id"]:
            raise NodeAuthError("lease holder is not registered with its public key")
        payload = _receipt_payload(work_unit_id, row["fencing_token"], row["receipt_json"])
        verify_envelope(
            {**row["receipt_signature"], "payload": payload},
            expected_node_id=row["node_id"],
            expected_kind=KIND_RECEIPT,
        )
        if row["status"] != _final_status(row["receipt_json"]):
            raise NodeAuthError("Work Unit status contradicts its signed receipt")
        return True
