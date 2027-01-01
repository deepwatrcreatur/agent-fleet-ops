-- agent-fleet-ops control-plane schema for PostgreSQL (pgwire + jsonb).
-- Keeps scheduling invariants, capability filters, and lease fencing in strict
-- SQL columns while storing extensible Work Unit specs and compact typed
-- receipts in GIN-indexed jsonb columns. Large raw logs stay out of the DB,
-- referenced by content hash and Rex block_ref.

CREATE TABLE IF NOT EXISTS nodes (
  node_id        TEXT        PRIMARY KEY,
  capabilities   TEXT[]      NOT NULL DEFAULT '{}',
  free_ram_mb    INTEGER     NOT NULL CHECK (free_ram_mb >= 0),
  active_slots   INTEGER     NOT NULL DEFAULT 0 CHECK (active_slots >= 0),
  max_slots      INTEGER     NOT NULL CHECK (max_slots > 0),
  heartbeat_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
  meta_json      JSONB       NOT NULL DEFAULT '{}'::jsonb
);

CREATE TABLE IF NOT EXISTS work_units (
  work_unit_id   TEXT        PRIMARY KEY,
  task_ref       TEXT        NOT NULL,
  status         TEXT        NOT NULL
                 CHECK (status IN ('queued', 'leased', 'running', 'succeeded', 'failed', 'blocked')),
  runtime        TEXT        NOT NULL
                 CHECK (runtime IN ('wasm', 'beam', 'nixos-microvm', 'native')),
  required_caps  TEXT[]      NOT NULL DEFAULT '{}',
  min_ram_mb     INTEGER     NOT NULL DEFAULT 256 CHECK (min_ram_mb >= 0),
  recovery_class TEXT        NOT NULL DEFAULT 'durable-workflow',
  spec_json      JSONB       NOT NULL,
  receipt_json   JSONB,
  node_id        TEXT        REFERENCES nodes(node_id),
  lease_until    TIMESTAMPTZ,
  fencing_token  BIGINT      NOT NULL DEFAULT 0 CHECK (fencing_token >= 0),
  created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS work_units_queue_idx
  ON work_units (status, runtime, created_at)
  WHERE status = 'queued';

CREATE INDEX IF NOT EXISTS work_units_lease_idx
  ON work_units (lease_until)
  WHERE status IN ('leased', 'running');

CREATE INDEX IF NOT EXISTS work_units_spec_gin
  ON work_units USING GIN (spec_json);

CREATE INDEX IF NOT EXISTS work_units_receipt_gin
  ON work_units USING GIN (receipt_json);

CREATE TABLE IF NOT EXISTS work_unit_events (
  event_id       BIGSERIAL   PRIMARY KEY,
  work_unit_id   TEXT        NOT NULL REFERENCES work_units(work_unit_id) ON DELETE CASCADE,
  fencing_token  BIGINT      NOT NULL DEFAULT 0,
  node_id        TEXT,
  event_type     TEXT        NOT NULL,
  payload_json   JSONB       NOT NULL DEFAULT '{}'::jsonb,
  created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS work_unit_events_wu_idx
  ON work_unit_events (work_unit_id, event_id);
