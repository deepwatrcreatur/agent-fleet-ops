-- Declarative long-running services & desired-state replica ledger (Milestone 3).
-- Additive schema on top of sql/work_units.sql (references nodes(node_id)).

CREATE TABLE IF NOT EXISTS services (
  service_id       TEXT        PRIMARY KEY,
  desired_replicas INTEGER     NOT NULL CHECK (desired_replicas >= 0),
  runtime          TEXT        NOT NULL CHECK (runtime IN ('wasm', 'beam', 'nixos-microvm', 'native')),
  required_caps    TEXT[]      NOT NULL DEFAULT '{}',
  min_ram_mb       INTEGER     NOT NULL DEFAULT 256 CHECK (min_ram_mb >= 0),
  spec_json        JSONB       NOT NULL,
  created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS service_instances (
  instance_id   TEXT        PRIMARY KEY,
  service_id    TEXT        NOT NULL REFERENCES services(service_id) ON DELETE CASCADE,
  node_id       TEXT        REFERENCES nodes(node_id),
  status        TEXT        NOT NULL CHECK (status IN ('pending', 'running', 'draining', 'stopped', 'failed')),
  lease_until   TIMESTAMPTZ,
  fencing_token BIGINT      NOT NULL DEFAULT 1,
  endpoint_json JSONB       NOT NULL DEFAULT '{}'::jsonb,
  created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS service_instances_active_idx
  ON service_instances (service_id, status)
  WHERE status IN ('pending', 'running');
