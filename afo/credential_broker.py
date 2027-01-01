"""Out-of-guest host credential broker bound strictly to verified Ed25519/iroh NodeIds.

Guests never receive raw static GitHub/Attic/DB secrets. Instead:
1. A registered worker node signs a short-lived `credential_request` envelope
   (`node_id`, `scope`, `nonce`, `issued_at`) with its Ed25519 private key via
   `afo.node_auth.sign_envelope`.
2. The host broker verifies the Ed25519 envelope, checks replay/clock skew, and
   enforces the per-NodeId allowlist in broker policy (fail-closed).
3. The broker mints a short-lived, scope-bound, broker-signed bearer token
   (`afo-cred:v1`) that host-side proxies/ingress verify without exposing the
   underlying upstream credential to the guest.
"""
from __future__ import annotations

import base64
import json
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from afo.node_auth import (
    NodeAuthError,
    public_key_hex,
    sign_envelope,
    verify_envelope,
)

KIND_CRED_REQUEST = "credential_request"
KIND_CRED_TOKEN = "credential_token"


class BrokerError(NodeAuthError):
    """Raised when a credential request or broker token is unauthorized or invalid."""


@dataclass(frozen=True)
class PolicyEntry:
    scopes: frozenset[str]
    max_ttl_s: int = 300


def make_signed_request(
    key_path: str | Path,
    scope: str,
    *,
    ttl_s: int = 300,
    now: float | None = None,
    nonce: str | None = None,
) -> dict[str, Any]:
    """Create a NodeId-authenticated credential request envelope."""
    if not scope or not isinstance(scope, str):
        raise BrokerError("scope is required")
    node_id = public_key_hex(key_path)
    payload = {
        "node_id": node_id,
        "scope": scope,
        "ttl_s": int(ttl_s),
        "nonce": nonce or secrets.token_hex(16),
        "issued_at": int(time.time() if now is None else now),
    }
    return sign_envelope(key_path, KIND_CRED_REQUEST, payload)


class CredentialBroker:
    """Host-side short-lived scoped credential issuer bound to Ed25519/iroh NodeIds."""

    def __init__(
        self,
        broker_key_path: str | Path,
        policy: Mapping[str, Mapping[str, Any]],
        *,
        max_skew_s: int = 60,
    ) -> None:
        self.broker_key_path = Path(broker_key_path)
        self.broker_node_id = public_key_hex(self.broker_key_path)
        self.max_skew_s = int(max_skew_s)
        self._seen_nonces: set[tuple[str, str]] = set()
        self.policy: dict[str, PolicyEntry] = {}
        for node_id, entry in policy.items():
            scopes = frozenset(entry.get("scopes") or ())
            max_ttl = int(entry.get("max_ttl_s", 300))
            self.policy[node_id] = PolicyEntry(scopes=scopes, max_ttl_s=max_ttl)

    def issue(self, request: Mapping[str, Any], *, now: float | None = None) -> dict[str, Any]:
        """Verify a NodeId-signed request envelope and mint a short-lived scoped token."""
        ts = int(time.time() if now is None else now)
        if not isinstance(request, Mapping):
            raise BrokerError("malformed credential request")
        payload = request.get("payload")
        if not isinstance(payload, Mapping):
            raise BrokerError("malformed credential request payload")

        node_id = payload.get("node_id")
        scope = payload.get("scope")
        nonce = payload.get("nonce")
        issued_at = payload.get("issued_at")
        requested_ttl = int(payload.get("ttl_s", 300))

        if not isinstance(node_id, str) or not isinstance(scope, str) or not isinstance(nonce, str):
            raise BrokerError("missing required request fields")
        if not isinstance(issued_at, int) or abs(ts - issued_at) > self.max_skew_s:
            raise BrokerError("credential request timestamp outside replay window")

        verify_envelope(request, expected_node_id=node_id, expected_kind=KIND_CRED_REQUEST)

        replay_key = (node_id, nonce)
        if replay_key in self._seen_nonces:
            raise BrokerError("replayed credential request nonce")

        entry = self.policy.get(node_id)
        if entry is None or scope not in entry.scopes:
            raise BrokerError(f"node {node_id[:12]}... is not authorized for scope {scope!r}")

        self._seen_nonces.add(replay_key)
        ttl = max(1, min(requested_ttl, entry.max_ttl_s))
        claims = {
            "iss": self.broker_node_id,
            "sub": node_id,
            "scope": scope,
            "iat": ts,
            "exp": ts + ttl,
            "jti": secrets.token_hex(12),
        }
        envelope = sign_envelope(self.broker_key_path, KIND_CRED_TOKEN, claims)
        raw = json.dumps(envelope, sort_keys=True, separators=(",", ":")).encode("utf-8")
        token = "afo-cred:v1:" + base64.urlsafe_b64encode(raw).decode("ascii")
        return {"token": token, "claims": claims}

    @staticmethod
    def verify_token(
        token: str,
        *,
        broker_node_id: str,
        required_scope: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Verify a broker-issued token's signature, expiry, issuer, and scope (fail-closed)."""
        if not isinstance(token, str) or not token.startswith("afo-cred:v1:"):
            raise BrokerError("invalid token prefix")
        try:
            envelope = json.loads(
                base64.urlsafe_b64decode(token[len("afo-cred:v1:"):].encode("ascii")).decode("utf-8")
            )
        except Exception as exc:
            raise BrokerError(f"malformed token encoding: {exc}") from exc

        verify_envelope(envelope, expected_node_id=broker_node_id, expected_kind=KIND_CRED_TOKEN)

        claims = envelope.get("payload")
        if not isinstance(claims, Mapping) or claims.get("iss") != broker_node_id:
            raise BrokerError("unexpected token issuer")

        ts = int(time.time() if now is None else now)
        exp = claims.get("exp")
        if not isinstance(exp, int) or ts > exp:
            raise BrokerError("credential token expired")
        if required_scope is not None and claims.get("scope") != required_scope:
            raise BrokerError(f"token scope {claims.get('scope')!r} does not satisfy {required_scope!r}")
        return dict(claims)
