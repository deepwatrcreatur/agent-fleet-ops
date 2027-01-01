-- Cryptographic node identity and signed receipts, layered on sql/work_units.sql.
-- Idempotent: apply after work_units.sql, as often as you like.
--
-- PostgreSQL has no built-in Ed25519, so these columns store evidence that
-- clients verify (afo/node_auth.py); they do not stop a role with raw UPDATE
-- rights from writing rows.

-- For authenticated nodes node_id = public_key_hex = the iroh NodeId. Nodes
-- registered without a key leave both columns NULL.
ALTER TABLE nodes
  ADD COLUMN IF NOT EXISTS public_key_hex TEXT
    CONSTRAINT nodes_public_key_hex_format CHECK (public_key_hex ~ '^[0-9a-f]{64}$'),
  ADD COLUMN IF NOT EXISTS iroh_node_id TEXT
    CONSTRAINT nodes_iroh_node_id_format CHECK (iroh_node_id ~ '^[0-9a-f]{64}$');

-- Detached envelope {version, kind, node_id, signature_b64}. The signed payload
-- is rebuilt from work_unit_id, fencing_token and receipt_json on verification.
ALTER TABLE work_units
  ADD COLUMN IF NOT EXISTS receipt_signature JSONB;

-- Node-level events such as 'node_registered' belong to no Work Unit.
ALTER TABLE work_unit_events
  ALTER COLUMN work_unit_id DROP NOT NULL;
