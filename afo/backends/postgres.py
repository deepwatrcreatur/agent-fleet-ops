"""PostgreSQL (pgwire + jsonb) control-plane backend for Work Units.

Speaks real PostgreSQL wire protocol through `psql` so the `afo/` package remains
stdlib-only while supporting any pgwire-compatible database (local Unix socket,
TCP `postgres://...`, CockroachDB, Neon, or a DBOS-style control plane).
"""
from __future__ import annotations

import json
import secrets
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

from afo.work_units import WorkUnitSpec, parse_work_unit


class PostgresError(RuntimeError):
    """Raised when a pgwire query or schema operation fails."""


@dataclass(frozen=True)
class LeasedWorkUnit:
    work_unit_id: str
    fencing_token: int
    spec: WorkUnitSpec


def default_schema_path() -> Path:
    """Locate sql/work_units.sql in either a repo checkout or a Nix store install."""
    here = Path(__file__).resolve()
    for root in here.parents:
        for rel in (
            Path("sql") / "work_units.sql",
            Path("share") / "agent-fleet-ops" / "sql" / "work_units.sql",
        ):
            path = root / rel
            if path.is_file():
                return path
    raise PostgresError("sql/work_units.sql not found beside package")


def _dollar_quote(value: str) -> str:
    """Safely quote an arbitrary UTF-8 string using a unique PostgreSQL dollar tag."""
    while True:
        tag = f"afo_{secrets.token_hex(6)}"
        delim = f"${tag}$"
        if delim not in value:
            return f"{delim}{value}{delim}"


def _sql_jsonb(value: Any) -> str:
    return f"{_dollar_quote(json.dumps(value, separators=(',', ':')))}::jsonb"


def _sql_text_array(items: Sequence[str]) -> str:
    if not items:
        return "ARRAY[]::text[]"
    return "ARRAY[" + ", ".join(_dollar_quote(x) for x in items) + "]::text[]"


class PostgresWorkQueue:
    """Transactional Work Unit queue and capability-aware placement ledger."""

    def __init__(self, dsn: str, *, psql_bin: str = "psql", timeout_s: int = 30) -> None:
        if not dsn:
            raise PostgresError("database DSN is required")
        self.dsn = dsn
        self.psql_bin = psql_bin
        self.timeout_s = timeout_s

    def _run_sql(self, sql: str, *, tuples_only: bool = True) -> str:
        cmd = [
            self.psql_bin,
            self.dsn,
            "-X",
            "-v",
            "ON_ERROR_STOP=1",
            "-q",
        ]
        if tuples_only:
            cmd.extend(["-t", "-A"])
        try:
            res = subprocess.run(
                cmd,
                input=sql,
                capture_output=True,
                text=True,
                timeout=self.timeout_s,
            )
        except OSError as exc:
            raise PostgresError(f"failed to run {self.psql_bin!r}: {exc}") from exc
        except subprocess.TimeoutExpired as exc:
            raise PostgresError(f"psql timed out after {self.timeout_s}s") from exc
        if res.returncode != 0:
            raise PostgresError(res.stderr.strip() or f"psql exited with code {res.returncode}")
        return res.stdout.strip()

    def init_schema(self, schema_path: str | Path | None = None) -> None:
        path = Path(schema_path) if schema_path is not None else default_schema_path()
        sql = path.read_text(encoding="utf-8")
        self._run_sql(sql, tuples_only=False)

    def register_node(
        self,
        node_id: str,
        *,
        capabilities: Sequence[str],
        free_ram_mb: int,
        max_slots: int = 4,
        meta: Mapping[str, Any] | None = None,
    ) -> None:
        sql = f"""
        INSERT INTO nodes (node_id, capabilities, free_ram_mb, max_slots, heartbeat_at, meta_json)
        VALUES (
          {_dollar_quote(node_id)},
          {_sql_text_array(capabilities)},
          {int(free_ram_mb)},
          {int(max_slots)},
          now(),
          {_sql_jsonb(dict(meta or {}))}
        )
        ON CONFLICT (node_id) DO UPDATE SET
          capabilities = EXCLUDED.capabilities,
          free_ram_mb  = EXCLUDED.free_ram_mb,
          max_slots    = EXCLUDED.max_slots,
          heartbeat_at = now(),
          meta_json    = EXCLUDED.meta_json;
        """
        self._run_sql(sql, tuples_only=False)

    def enqueue(self, spec: WorkUnitSpec) -> str:
        wu_q = _dollar_quote(spec.work_unit_id)
        sql = f"""
        BEGIN;
        INSERT INTO work_units (
          work_unit_id, task_ref, status, runtime,
          required_caps, min_ram_mb, recovery_class, spec_json
        )
        VALUES (
          {wu_q},
          {_dollar_quote(spec.task_ref)},
          'queued',
          {_dollar_quote(spec.runtime)},
          {_sql_text_array(spec.required_caps)},
          {int(spec.min_ram_mb)},
          {_dollar_quote(spec.recovery_class)},
          {_sql_jsonb(spec.to_dict())}
        );
        INSERT INTO work_unit_events (work_unit_id, fencing_token, event_type, payload_json)
        VALUES ({wu_q}, 0, 'queued', {_sql_jsonb({"runtime": spec.runtime, "required_caps": list(spec.required_caps)})});
        COMMIT;
        """
        self._run_sql(sql, tuples_only=False)
        return spec.work_unit_id

    def claim_next(
        self, node_id: str, *, lease_seconds: int = 300, runtime: str | None = None
    ) -> LeasedWorkUnit | None:
        """Atomically claim one eligible queued Work Unit matching node capabilities and capacity.

        If runtime is given, only Work Units of that runtime are eligible.
        """
        node_q = _dollar_quote(node_id)
        secs = int(lease_seconds)
        runtime_filter = f"AND w.runtime = {_dollar_quote(runtime)}" if runtime is not None else ""
        sql = f"""
        WITH locked_node AS (
          SELECT node_id, capabilities, free_ram_mb, active_slots, max_slots
          FROM nodes
          WHERE node_id = {node_q}
          FOR UPDATE
        ),
        candidate AS (
          SELECT w.work_unit_id
          FROM work_units w
          JOIN locked_node n ON true
          WHERE w.status = 'queued'
            {runtime_filter}
            AND w.required_caps <@ n.capabilities
            AND w.min_ram_mb <= n.free_ram_mb
            AND n.active_slots < n.max_slots
          ORDER BY w.created_at, w.work_unit_id
          FOR UPDATE OF w SKIP LOCKED
          LIMIT 1
        ),
        claimed AS (
          UPDATE work_units w
          SET status        = 'leased',
              node_id       = {node_q},
              lease_until   = now() + make_interval(secs => {secs}),
              fencing_token = w.fencing_token + 1,
              updated_at    = now()
          FROM candidate c
          WHERE w.work_unit_id = c.work_unit_id
          RETURNING w.work_unit_id, w.fencing_token, w.spec_json
        ),
        bump_slot AS (
          UPDATE nodes
          SET active_slots = active_slots + 1,
              heartbeat_at = now()
          WHERE node_id = {node_q}
            AND EXISTS (SELECT 1 FROM claimed)
        ),
        audit AS (
          INSERT INTO work_unit_events (work_unit_id, fencing_token, node_id, event_type, payload_json)
          SELECT work_unit_id, fencing_token, {node_q}, 'leased', jsonb_build_object('lease_seconds', {secs})
          FROM claimed
        )
        SELECT json_build_object(
          'work_unit_id', work_unit_id,
          'fencing_token', fencing_token,
          'spec_json', spec_json
        )::text
        FROM claimed;
        """
        out = self._run_sql(sql, tuples_only=True)
        if not out:
            return None
        row = json.loads(out)
        return LeasedWorkUnit(
            work_unit_id=row["work_unit_id"],
            fencing_token=int(row["fencing_token"]),
            spec=parse_work_unit(row["spec_json"]),
        )

    def complete(self, work_unit_id: str, fencing_token: int, receipt: Mapping[str, Any]) -> bool:
        """Persist a Work Unit receipt iff fencing_token still owns the active lease."""
        status = "succeeded" if receipt.get("status") == "succeeded" else "failed"
        wu_q = _dollar_quote(work_unit_id)
        token = int(fencing_token)
        sql = f"""
        WITH updated AS (
          UPDATE work_units
          SET status       = {_dollar_quote(status)},
              receipt_json = {_sql_jsonb(dict(receipt))},
              lease_until  = NULL,
              updated_at   = now()
          WHERE work_unit_id = {wu_q}
            AND fencing_token = {token}
            AND status IN ('leased', 'running')
          RETURNING work_unit_id, node_id, fencing_token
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
          SELECT work_unit_id, fencing_token, node_id, {_dollar_quote(status)}, {_sql_jsonb({"status": status})}
          FROM updated
        )
        SELECT count(*) FROM updated;
        """
        out = self._run_sql(sql, tuples_only=True)
        return out == "1"

    def reclaim_expired_leases(self) -> list[str]:
        """Re-queue Work Units whose leases expired and release stale node slots."""
        sql = """
        WITH expired AS (
          SELECT work_unit_id, node_id, fencing_token
          FROM work_units
          WHERE status IN ('leased', 'running')
            AND lease_until IS NOT NULL
            AND lease_until < now()
          FOR UPDATE SKIP LOCKED
        ),
        requeued AS (
          UPDATE work_units w
          SET status      = 'queued',
              node_id     = NULL,
              lease_until = NULL,
              updated_at  = now()
          FROM expired e
          WHERE w.work_unit_id = e.work_unit_id
          RETURNING w.work_unit_id, e.node_id, e.fencing_token
        ),
        slot_counts AS (
          SELECT node_id, count(*)::int AS cnt
          FROM expired
          WHERE node_id IS NOT NULL
          GROUP BY node_id
        ),
        release_slots AS (
          UPDATE nodes n
          SET active_slots = GREATEST(0, n.active_slots - sc.cnt)
          FROM slot_counts sc
          WHERE n.node_id = sc.node_id
        ),
        audit AS (
          INSERT INTO work_unit_events (work_unit_id, fencing_token, node_id, event_type, payload_json)
          SELECT work_unit_id, fencing_token, node_id, 'lease_expired', '{}'::jsonb
          FROM requeued
        )
        SELECT coalesce(json_agg(work_unit_id ORDER BY work_unit_id), '[]'::json)::text
        FROM requeued;
        """
        out = self._run_sql(sql, tuples_only=True)
        return json.loads(out) if out else []

    def list_work_units(self, work_unit_id: str | None = None) -> list[dict[str, Any]]:
        where = f"WHERE work_unit_id = {_dollar_quote(work_unit_id)}" if work_unit_id else ""
        sql = f"""
        SELECT coalesce(
          json_agg(
            json_build_object(
              'work_unit_id', work_unit_id,
              'task_ref', task_ref,
              'status', status,
              'runtime', runtime,
              'required_caps', required_caps,
              'min_ram_mb', min_ram_mb,
              'node_id', node_id,
              'fencing_token', fencing_token,
              'receipt_json', receipt_json
            )
            ORDER BY created_at, work_unit_id
          ),
          '[]'::json
        )::text
        FROM work_units
        {where};
        """
        out = self._run_sql(sql, tuples_only=True)
        return json.loads(out) if out else []

    def list_events(self, work_unit_id: str | None = None) -> list[dict[str, Any]]:
        where = f"WHERE work_unit_id = {_dollar_quote(work_unit_id)}" if work_unit_id else ""
        sql = f"""
        SELECT coalesce(
          json_agg(
            json_build_object(
              'event_id', event_id,
              'work_unit_id', work_unit_id,
              'fencing_token', fencing_token,
              'node_id', node_id,
              'event_type', event_type,
              'payload_json', payload_json
            )
            ORDER BY event_id
          ),
          '[]'::json
        )::text
        FROM work_unit_events
        {where};
        """
        out = self._run_sql(sql, tuples_only=True)
        return json.loads(out) if out else []


def collect_postgres_work_units(dsn: str) -> dict[str, Any]:
    """Read capacity, totals and recent rows in one consistent board snapshot."""
    sql = """
    WITH recent AS (
      SELECT work_unit_id, status, runtime, required_caps, node_id,
             fencing_token, receipt_json, updated_at
      FROM work_units
      ORDER BY (status IN ('leased', 'running')) DESC, updated_at DESC, work_unit_id
      LIMIT 50
    ), capacity AS (
      SELECT node_id, active_slots, max_slots FROM nodes ORDER BY node_id
    ), totals AS (
      SELECT status, count(*) AS n FROM work_units GROUP BY status
    )
    SELECT json_build_object(
      'nodes', (SELECT json_agg(capacity) FROM capacity),
      'work_units', (SELECT json_agg(recent) FROM recent),
      'counts', (SELECT json_object_agg(status, n) FROM totals)
    );
    """
    states = ("queued", "leased", "running", "failed", "succeeded", "blocked")
    try:
        data = json.loads(PostgresWorkQueue(dsn, timeout_s=5)._run_sql(sql))
    except (PostgresError, json.JSONDecodeError):
        # libpq diagnostics may contain credentials, hostnames or socket paths.
        return {"nodes": [], "work_units": [], "counts": {},
                "error": "Postgres unavailable. Check psql, connection settings and schema."}
    return {
        "nodes": data["nodes"] or [],
        "work_units": data["work_units"] or [],
        "counts": {**dict.fromkeys(states, 0), **(data["counts"] or {})},
        "error": None,
    }
