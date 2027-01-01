"""Declarative long-running services desired-state reconciler over PostgreSQL (pgwire + jsonb).

Extends the finite Work Unit placement ledger to persistent services (Forge web UI,
review state machines, developer workspaces) using the same capability-aware node
table, leases, and monotonic fencing tokens.
"""
from __future__ import annotations

import json
import secrets
from pathlib import Path
from typing import Any, Mapping, Sequence

from afo.backends.postgres import (
    PostgresError,
    PostgresWorkQueue,
    _dollar_quote,
    _sql_jsonb,
    _sql_text_array,
    default_schema_path,
)

VALID_RUNTIMES = ("wasm", "beam", "nixos-microvm", "native")


class ServiceError(PostgresError):
    """Raised on invalid service specs or reconciliation failures."""


class ServiceReconciler:
    """Reconciles desired `services` rows against live `service_instances` across `nodes`."""

    def __init__(self, dsn: str, *, psql_bin: str = "psql", timeout_s: int = 30) -> None:
        self.queue = PostgresWorkQueue(dsn, psql_bin=psql_bin, timeout_s=timeout_s)

    def init_schema(self, services_schema: str | Path | None = None) -> None:
        base = default_schema_path()
        self.queue.init_schema(base)
        path = Path(services_schema) if services_schema else base.with_name("services.sql")
        self.queue.init_schema(path)

    def apply_service(
        self,
        service_id: str,
        *,
        desired_replicas: int,
        runtime: str,
        spec: Mapping[str, Any],
        required_caps: Sequence[str] = (),
        min_ram_mb: int = 256,
    ) -> dict[str, Any]:
        if not service_id:
            raise ServiceError("service_id is required")
        if desired_replicas < 0:
            raise ServiceError("desired_replicas must be >= 0")
        if runtime not in VALID_RUNTIMES:
            raise ServiceError(f"unsupported runtime: {runtime!r}")
        self.queue._run_sql(
            f"""
            INSERT INTO services (service_id, desired_replicas, runtime, required_caps, min_ram_mb, spec_json, updated_at)
            VALUES (
              {_dollar_quote(service_id)},
              {int(desired_replicas)},
              {_dollar_quote(runtime)},
              {_sql_text_array(required_caps)},
              {int(min_ram_mb)},
              {_sql_jsonb(spec)},
              now()
            )
            ON CONFLICT (service_id) DO UPDATE SET
              desired_replicas = EXCLUDED.desired_replicas,
              runtime          = EXCLUDED.runtime,
              required_caps    = EXCLUDED.required_caps,
              min_ram_mb       = EXCLUDED.min_ram_mb,
              spec_json        = EXCLUDED.spec_json,
              updated_at       = now();
            """,
            tuples_only=False,
        )
        return {
            "service_id": service_id,
            "desired_replicas": int(desired_replicas),
            "runtime": runtime,
            "required_caps": list(required_caps),
            "min_ram_mb": int(min_ram_mb),
        }

    def list_services(self, service_id: str | None = None) -> list[dict[str, Any]]:
        where = f"WHERE s.service_id = {_dollar_quote(service_id)}" if service_id else ""
        raw = self.queue._run_sql(
            f"""
            SELECT COALESCE(
              json_agg(
                json_build_object(
                  'service_id', s.service_id,
                  'desired_replicas', s.desired_replicas,
                  'runtime', s.runtime,
                  'required_caps', s.required_caps,
                  'min_ram_mb', s.min_ram_mb,
                  'spec_json', s.spec_json,
                  'active_instances', COALESCE((
                    SELECT json_agg(
                      json_build_object(
                        'instance_id', i.instance_id,
                        'node_id', i.node_id,
                        'status', i.status,
                        'fencing_token', i.fencing_token
                      ) ORDER BY i.created_at ASC, i.instance_id ASC
                    )
                    FROM service_instances i
                    WHERE i.service_id = s.service_id AND i.status IN ('pending', 'running')
                  ), '[]'::json)
                ) ORDER BY s.service_id ASC
              )::text,
              '[]'
            )
            FROM services s
            {where};
            """
        )
        return json.loads(raw or "[]")

    def reconcile_once(self, *, lease_seconds: int = 60, heartbeat_stale_seconds: int = 120) -> dict[str, Any]:
        """Run one deterministic reconciliation pass: expire stale leases, scale up HA-spread, scale down excess."""
        expired_raw = self.queue._run_sql(
            """
            WITH stale AS (
              UPDATE service_instances
              SET status = 'failed', updated_at = now()
              WHERE status IN ('pending', 'running')
                AND lease_until IS NOT NULL
                AND lease_until < now()
              RETURNING instance_id, service_id, node_id
            )
            SELECT COALESCE(json_agg(row_to_json(stale))::text, '[]') FROM stale;
            """
        )
        expired = json.loads(expired_raw or "[]")

        started: list[dict[str, Any]] = []
        stopped: list[dict[str, Any]] = []

        for svc in self.list_services():
            sid = svc["service_id"]
            desired = int(svc["desired_replicas"])
            active = list(svc["active_instances"])

            if len(active) > desired:
                excess = active[desired:]
                for inst in excess:
                    iid = inst["instance_id"]
                    self.queue._run_sql(
                        f"""
                        UPDATE service_instances
                        SET status = 'stopped', updated_at = now()
                        WHERE instance_id = {_dollar_quote(iid)};
                        """,
                        tuples_only=False,
                    )
                    stopped.append({"service_id": sid, "instance_id": iid, "node_id": inst["node_id"]})
                continue

            needed = desired - len(active)
            if needed <= 0:
                continue

            # Fetch eligible healthy nodes ordered to spread replicas across distinct nodes first.
            nodes_raw = self.queue._run_sql(
                f"""
                SELECT COALESCE(
                  json_agg(n.node_id ORDER BY active_on_node ASC, n.free_ram_mb DESC, n.node_id ASC)::text,
                  '[]'
                )
                FROM (
                  SELECT
                    nodes.node_id,
                    nodes.free_ram_mb,
                    (SELECT count(*) FROM service_instances si
                     WHERE si.service_id = {_dollar_quote(sid)}
                       AND si.node_id = nodes.node_id
                       AND si.status IN ('pending', 'running')) AS active_on_node
                  FROM nodes
                  WHERE {_sql_text_array(svc['required_caps'])} <@ nodes.capabilities
                    AND {int(svc['min_ram_mb'])} <= nodes.free_ram_mb
                    AND nodes.heartbeat_at >= now() - make_interval(secs => {int(heartbeat_stale_seconds)})
                ) n;
                """
            )
            candidates = json.loads(nodes_raw or "[]")
            if not candidates:
                continue

            next_token_raw = self.queue._run_sql(
                f"SELECT COALESCE(MAX(fencing_token), 0) + 1 FROM service_instances WHERE service_id = {_dollar_quote(sid)};"
            )
            next_token = int(next_token_raw or "1")

            for idx in range(needed):
                node_id = candidates[idx % len(candidates)]
                iid = f"{sid}-{secrets.token_hex(4)}"
                self.queue._run_sql(
                    f"""
                    INSERT INTO service_instances (instance_id, service_id, node_id, status, lease_until, fencing_token)
                    VALUES (
                      {_dollar_quote(iid)},
                      {_dollar_quote(sid)},
                      {_dollar_quote(node_id)},
                      'running',
                      now() + make_interval(secs => {int(lease_seconds)}),
                      {next_token}
                    );
                    """,
                    tuples_only=False,
                )
                started.append(
                    {"service_id": sid, "instance_id": iid, "node_id": node_id, "fencing_token": next_token}
                )
                next_token += 1

        return {"expired": expired, "started": started, "stopped": stopped}
