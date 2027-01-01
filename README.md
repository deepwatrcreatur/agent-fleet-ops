# agent-fleet-ops

Composable multi-agent fleet orchestration, semantic status adapters, durable work queues, and roaming-resilient transport across Linux and macOS workstations.

## Architecture

Instead of hard-forking upstream TUIs into a monolith, `agent-fleet-ops` composes clean, replaceable layers through typed data contracts:

```mermaid
flowchart TD
    Q["Durable Work Ledger<br/>beads-q (orphan beads-queue branch)"] --> B["afo-board / GitHub Pages & Issues projection"]
    H["Agent Harnesses<br/>claude · codex · agy · opencode · copilot · deepseek-harness"] --> S["afo-osc7501-stream<br/>JSON events → native OSC 7501"]
    S --> R["Rex (multi-host Linux + macOS · typed block RPCs)"]
    S --> HC["herdr-core / hc (Linux-first desktop runtime)"]
    R --> B
    HC --> B
    T["Transport Layer<br/>Tailscale today · iroh QUIC shim (planned)"] -.-> R
    T -.-> HC
```

## What's included today

| Tool / Component | Purpose |
| --- | --- |
| `bin/afo-osc7501-stream` | Translates headless agent streams (`claude`, `codex`, `agy`, `opencode`, `copilot`, `deepseek`, `generic`) into live human output + native **OSC 7501** (`Program Status Protocol`) records, lighting up Rex mobile/desktop badges, `vanducng/rexboard`, and `herdr-core` simultaneously. Transcripts are colored by event kind on a terminal (`--color=auto\|always\|never`, honors `NO_COLOR`). `--emit-resume` also reports how to resume the agent, as **OSC 7577**; see [`docs/osc7577.md`](docs/osc7577.md). |
| `bin/afo-run` | Unified worker launcher: runs any supported agent (or `--cmd`) through `afo-osc7501-stream` in a Rex tab or a labelled `herdr-core` terminal (`--backend rex\|hc`), returning `--json` metadata. See [`docs/herdr-backend.md`](docs/herdr-backend.md). |
| `bin/afo-exec-block` | Deterministic, zero-LLM Work Unit runner emitting compact JSON receipts + off-context `block_ref` logs + live OSC 7501, with an optional PostgreSQL (`pgwire` + `jsonb`) capability- and capacity-aware placement ledger (`sql/work_units.sql`). See [`docs/work-units.md`](docs/work-units.md). |
| `bin/afo-dst` | Seeded Deterministic Simulation Testing (DST) harness hammering lease expiry, node churn, slot limits, and fencing tokens against the Work Unit state machine with optional PostgreSQL differential verification. See [`docs/dst.md`](docs/dst.md). |
| `bin/afo-wasm-worker` | Wasm Work Unit executor (`wasmtime` + WASI deny-by-default directory/env isolation, fuel & memory limits) claiming `runtime = 'wasm'` jobs over PostgreSQL `pgwire` and emitting compact `jsonb` receipts + OSC 7501. See [`docs/wasm-worker.md`](docs/wasm-worker.md). |
| `bin/afo-beam-worker` | BEAM/OTP Work Unit executor (`beam-worker/`, Elixir/OTP `rest_for_one` infrastructure + `:temporary` `Task.Supervisor` children) claiming `runtime = 'beam'` jobs over PostgreSQL `pgwire` with fenced `jsonb` receipts and OSC 7501. See [`docs/beam-worker.md`](docs/beam-worker.md). |
| `bin/afo-microvm-worker` | Disposable Linux CI Work Unit executor (`bwrap`, `incus`, `microvm.nix` drivers; NixOS/Ubuntu guests; deny-by-default network, zero standing secrets, read-only `/nix/store`, out-of-guest sealing) claiming `runtime = 'nixos-microvm'` jobs over PostgreSQL `pgwire`. See [`docs/microvm-worker.md`](docs/microvm-worker.md). |
| `bin/afo-node-auth` | Cryptographic Ed25519 / `iroh` `NodeId` identity & signed Work Unit receipts (`sql/node_auth.sql`, impersonation rejection, post-commit tamper detection) over PostgreSQL `pgwire`. See [`docs/node-auth.md`](docs/node-auth.md). |
| `bin/afo-board` | Repo-agnostic live oversight board joining Rex typed RPCs (`program_status`, `process`), optional `herdr-core` (`hc`) terminals (`--include-hc`), and your `beads-q` queue (`~/flakes-worktrees/<repo>/beads/.beads/issues.jsonl`). `--reap` closes finished worker windows whose bead is closed, saving each transcript first; see [`docs/board-reap.md`](docs/board-reap.md). |
| `scripts/render_queue.py` | Reusable one-way generator projecting `beads-queue:.beads/issues.jsonl` + linked PRs (`Bead: <id>`) into a static GitHub Pages Markdown table at build time (zero bot commits on `main`). |
| `scripts/sync_beads_to_github.py` | Reusable `beads-queue` hygiene validator (duplicate IDs, dangling deps, cycles) + idempotent one-way status/gate label sync to mirrored GitHub Issues (`external_ref: gh-<N>`). |
| `flake.nix` | Reproducible Nix packaging for Linux (`x86_64-linux`, `aarch64-linux`) and macOS (`x86_64-darwin`, `aarch64-darwin`), plus portable NixOS modules (`nixosModules.{default,control-plane,worker}`; see [`docs/nixos-modules.md`](docs/nixos-modules.md)). |

### The `afo/` component library

The `bin/afo-*` tools are thin wrappers around an importable, stdlib-only Python package (installed in `$out/lib/python`):

| Module | Contents |
| --- | --- |
| `afo/osc.py` | OSC 7501 and OSC 7577 sanitizing, validation, authentication, and encoding |
| `afo/events.py` | `AgentEvent` model and the per-harness stream parsers |
| `afo/render.py` | ANSI theme, `--color`/`NO_COLOR` handling, and layout helpers shared by the board and worker panes |
| `afo/backends/rex.py`, `herdr.py` | Collect workers from, and launch them in, Rex or `herdr-core` |
| `afo/backends/beads.py` | `beads-q` JSONL reader |
| `afo/work_units.py`, `afo/backends/postgres.py` | Typed Work Unit runner (`exec`/`policy` steps, compact receipts) and PostgreSQL (`pgwire` + `jsonb`) placement/fencing ledger |
| `afo/dst.py` | Virtual-clock seeded DST simulator, invariant checker, and PostgreSQL differential verifier |
| `afo/wasm_runner.py` | `wasmtime` WASI capability/fuel-bounded Work Unit executor for `runtime = 'wasm'` |
| `afo/microvm_runner.py` | Disposable Linux CI sandbox runner (`bwrap`/`incus`/`microvm` drivers) with out-of-guest sealing for `runtime = 'nixos-microvm'` |
| `afo/node_auth.py` | Ed25519 / `iroh` `NodeId` keypair derivation, domain-separated envelope signing/verification, and `AuthenticatedWorkQueue` |

## Quickstart

See [harness recipes and verification status](docs/harnesses.md) for model selection, stream formats, and limitations.

```sh
# Pipe a headless Claude, Codex, agy, or OpenCode worker through native OSC 7501:
claude -p --verbose --output-format stream-json < prompt.md \
  | afo-osc7501-stream --harness claude --id myrepo/task-1 --title "Task 1 (Claude)"

codex exec --json - < prompt.md \
  | afo-osc7501-stream --harness codex --id myrepo/task-2 --title "Task 2 (Codex)"

agy -p --output-format stream-json < prompt.md \
  | afo-osc7501-stream --harness agy --id myrepo/task-3 --title "Task 3 (agy)"

opencode run --format json -m "${MODEL:?Set MODEL to a listed provider/model}" "Inspect repo" \
  | afo-osc7501-stream --harness opencode --id myrepo/task-4 --title "Task 4 (OpenCode)"

# Or launch the same pipeline in its own terminal, on either backend:
afo-run --backend hc --harness claude --bead myrepo-1 --prompt-file prompt.md --json
afo-run --backend rex --session myrepo --harness codex --bead myrepo-2 --prompt-file prompt.md --json

# Run the live Rex + herdr-core + beads-q board:
afo-board --session darwinbox --repo darwinbox --include-hc
```

## Planned tracks (see [`ROADMAP.md`](ROADMAP.md) & `beads-q ready`)

1. **Multi-harness verification:** end-to-end stream adapters and tests for `agy`, `opencode` (including free-model tiers), `copilot`, and `nix-deepseek-harness`.
2. **`iroh` QUIC transport shim:** roaming-safe, zero-Tailscale/zero-Cloudflare P2P + encrypted-relay transport (QUIC connection migration on 1-bar mobile connectivity) usable underneath Rex, T3 Code, or custom bridges.
3. **Companion tools:** see [local rexboard packaging and bvr](docs/companions.md) and [GitHub queue projections](docs/github-sync.md).
4. **OSC 7577 resume records:** see [docs/osc7577.md](docs/osc7577.md) (`--emit-resume` / `AFO_EMIT_RESUME=1`).
