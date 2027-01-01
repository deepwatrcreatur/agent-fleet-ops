# Deterministic Work Units & PostgreSQL (`pgwire` + `jsonb`) Control Plane

`afo-exec-block` separates **deterministic execution** (builds, tests, policy scans, artifact digests) from **probabilistic LLM reasoning**, and optionally connects worker nodes to a PostgreSQL (`pgwire` + `jsonb`) placement ledger.

## Why Work Units + `pgwire`

- **Off-context logs:** Full `stdout`/`stderr` from each step is written to disk and referenced by content SHA-256 and `log_ref` (`<block_ref>:<step>#L<start>-L<end>`). Only a compact JSON receipt (~200–400 tokens) returns to the caller or LLM.
- **Native OSC 7501:** Pass `--osc7501` when running inside Rex or `herdr-core` to emit live step progress (`working` / `done` / `error`) to `stderr` while keeping `stdout` pure JSON.
- **Hybrid relational + `jsonb` schema (`sql/work_units.sql`):**
  - Strict SQL columns hold scheduling invariants (`status`, `runtime`, `required_caps TEXT[]`, `min_ram_mb`, `node_id`, `lease_until`, `fencing_token`).
  - GIN-indexed `jsonb` columns hold extensible Work Unit specs (`spec_json`) and compact receipts (`receipt_json`).
  - Append-only `work_unit_events` records every `queued`, `leased`, `lease_expired`, `succeeded`, and `failed` transition for SQL auditability.
- **Atomic capability- and capacity-aware placement:** `claim_next()` locks the claiming node, filters `w.required_caps <@ n.capabilities AND w.min_ram_mb <= n.free_ram_mb AND n.active_slots < n.max_slots` with `FOR UPDATE OF w SKIP LOCKED`, and bumps `fencing_token`.
- **Fenced completion:** `complete()` only commits if `(work_unit_id, fencing_token)` still owns the lease, preventing split-brain overwrites after lease expiry.

## Local execution (no database required)

```json
{
  "work_unit_id": "wu-demo-1",
  "task_ref": "afo-1l6",
  "runtime": "nixos-microvm",
  "required_caps": ["x86_64-linux", "nixos-microvm"],
  "min_ram_mb": 1024,
  "steps": [
    { "id": "test",   "kind": "exec",   "cmd": ["python3", "-m", "unittest", "discover", "-s", "tests"] },
    { "id": "policy", "kind": "policy", "deny_regex": "/home/|/Users/", "paths": ["docs"] }
  ]
}
```

```sh
afo-exec-block run --spec work_unit.json --cwd . --osc7501
```

## PostgreSQL (`pgwire`) placement loop

```sh
export AFO_PG_DSN="postgresql://localhost/afo_control"

# 1. Apply schema (nodes, work_units, work_unit_events)
afo-exec-block pg-init

# 2. Register a worker node with declarative NixOS/host capabilities and free RAM
afo-exec-block pg-register \
  --node kvm-worker-1 \
  --cap x86_64-linux --cap nixos-microvm --cap amd-radv \
  --ram-mb 8192 --max-slots 4

# 3. Enqueue a typed Work Unit
afo-exec-block pg-enqueue --spec work_unit.json

# 4. Run a deterministic worker (or launch inside a Rex block via afo-run --cmd)
afo-exec-block pg-worker --node kvm-worker-1 --once --osc7501

# 5. Inspect stored jsonb receipts
afo-exec-block pg-status --id wu-demo-1
```

## Live Work Unit board

With `psql` on PATH and `AFO_PG_DSN` set, run the live board or capture one snapshot.

```sh
afo-board --pg-dsn "$AFO_PG_DSN"
afo-board --once --json
```

The flag overrides the environment variable. Without either, the board skips
Postgres entirely. The optional `postgres` snapshot includes registered nodes,
slot usage, and totals across all Work Units. It shows up to 50 rows, prioritizing
leased and running units, then the most recently updated units. Connection
failures appear inline while the other sections continue to refresh.
