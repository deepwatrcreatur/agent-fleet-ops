# BEAM Work Units (`afo-beam-worker`)

`afo-beam-worker` runs `runtime = "beam"` [Work Units](work-units.md) under an Erlang/OTP supervision tree. It is an Elixir project ([`beam-worker/`](../beam-worker)) without Hex dependencies, and needs Elixir 1.18 or later. It produces the same compact receipts as other Work Units.

## Supervision

```
AfoBeam.Supervisor (rest_for_one)
├── AfoBeam.TaskSupervisor    permanent
│   └── Work Unit             :temporary
└── AfoBeam.Worker            permanent
```

OTP restarts the infrastructure, but never a Work Unit. A unit's effects may not be idempotent, and a local supervisor cannot know which of them happened. Only the PostgreSQL control plane retries, and each retry has a higher `fencing_token`.

| Event | Result |
|---|---|
| A step fails | Failed receipt committed |
| The unit crashes (exception or exit) | Failed receipt committed: completed steps, then the crashed one with exit code 134. `continue_on_error` does not apply |
| The unit is killed, or `--lease-seconds` run out | Unit stopped, nothing committed; its lease expires |
| `Worker` crashes | `Worker` restarts and stops the unit left behind; its lease expires |
| `TaskSupervisor` crashes | Its units die, and both processes restart; the lease expires |
| The whole VM dies | OS processes of `exec` steps are killed; the lease expires |

An expired lease keeps its node slot until `afo-exec-block pg-reclaim` queues the unit again. Run that periodically; the worker does not.

## Spec

```json
{
  "work_unit_id": "wu-beam-1",
  "task_ref": "afo-1bn",
  "runtime": "beam",
  "required_caps": ["beam"],
  "steps": [
    { "id": "hash", "kind": "beam_eval", "op": "fanout_map", "fn": "sha256", "items": ["a", "b"], "max_concurrency": 8 },
    { "id": "check", "kind": "beam_check", "op": "json_transform", "input": { "v": [1, 2] }, "path": ["v", 0], "expect": 1 },
    { "id": "build", "kind": "exec", "cmd": ["make", "test"], "timeout_s": 120 },
    { "id": "scan", "kind": "policy", "deny_regex": "API_KEY=" }
  ]
}
```

`exec` and `policy` steps work as in `afo-exec-block`, except that `exec` merges stdout and stderr in the order written, has empty stdin, and does not see `AFO_PG_DSN`. Processes that a command leaves running are killed when it ends. As with `afo-exec-block`, `exec` steps are not sandboxed, so only trusted users should be able to queue work.

`beam_eval` and `beam_check` are synonyms. They select a built-in operation; a spec cannot supply code, and unknown fields are errors.

| `op` | Fields | Output |
|---|---|---|
| `ping` | | `"pong"` |
| `json_transform` | `input`, `path` (keys and indexes), `pick` (keys), `expect` | The selected value, as JSON with sorted keys |
| `fanout_map` | `items` (up to 10,000), `fn`, `max_concurrency`, `delay_ms`, `expect` | Results in order; each item has its own BEAM process |
| `crash` | `mode`: `raise` (default), `exit`, `kill` | None; for testing fault isolation |

`fn` is `double` or `square` for numbers, and `length`, `sha256` or `upcase` for strings. A step with `expect` fails if its output differs. Receipts have no `diff_stat`.

## PostgreSQL

Like `afo/backends/postgres.py`, `AfoBeam.Postgres` speaks pgwire through `psql` and quotes values with random dollar-quote tags, so it accepts any DSN that `psql` does.

- **Claim:** one statement locks the node, picks a queued `beam` unit that fits its capabilities, RAM and slots (`FOR UPDATE OF w SKIP LOCKED`), increments `fencing_token`, and records a `leased` event.
- **Complete:** stores the `jsonb` receipt, frees the slot and records an event, but only if the fencing token still owns the lease. Otherwise the output has `"committed": false`.

`pg-worker` registers its node if it does not exist (capability `beam`, 512 MiB, 1 slot). `--cap`, `--ram-mb` and `--max-slots` replace an existing registration. Each worker process runs one unit at a time; to use more slots, start more workers.

`afo-exec-block` does not know the `beam_*` step kinds, so its `pg-enqueue` rejects them; use `afo-beam-worker pg-enqueue`. Its `pg-worker` claims any runtime, so give BEAM units `"required_caps": ["beam"]` to keep them off its nodes.

## Quickstart

```sh
nix shell --inputs-from . nixpkgs#beamPackages.elixir nixpkgs#postgresql

# Locally
afo-beam-worker run --spec beam_wu.json --cwd . --osc7501

# From the queue
export AFO_PG_DSN="postgresql://localhost/afo_control"
afo-exec-block pg-init
afo-beam-worker pg-enqueue --spec beam_wu.json
afo-beam-worker pg-worker --node beam-1 --cwd . --once --osc7501
```

Results are JSON on stdout, one object per line; OSC 7501 records and logs go to stderr. Exit codes: 0 success or idle, 1 failed or uncommitted Work Unit, 2 usage or environment error.

The launcher uses `beam-worker/ebin/` if it has compiled modules. Otherwise it compiles once into `$XDG_CACHE_HOME/agent-fleet-ops/beam-worker/`. A package should ship `ebin/`:

```sh
elixirc -o ebin $(find lib -name '*.ex')
```

## Tests

```sh
(cd beam-worker && mix test)
python3 -B -m unittest tests/test_beam_worker.py -v
```

The ExUnit suite starts a temporary PostgreSQL server on a Unix socket, and skips those tests if `initdb`, `pg_ctl` or `psql` is missing.
