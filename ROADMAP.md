# Roadmap — Startup-Grade Kubernetes Alternative MVP

`agent-fleet-ops` evolves incrementally along a four-milestone path: from composable multi-agent terminal tooling toward a **PostgreSQL (`pgwire` + `jsonb`) + NixOS microVM + Wasm + BEAM + `iroh`** execution fabric capable of running both autonomous coding-agent fleets and a small startup’s production workloads without Kubernetes.

Companion architecture monograph: [Rex Distributed Computing — Agent Sandboxes & Evolutionary Pathway](https://deepwatrcreatur.github.io/rex-distributed-computing/agent-sandboxes.html).

---

## Core division of labor across runtimes

No single runtime tries to do everything. Every job routes to the cheapest, tightest boundary that satisfies its ABI and hardware needs:

| Workload (e.g., in a Workspace-Native Forge) | Runtime | Why |
| --- | --- | --- |
| **Control plane, live workspaces, merge/approval queues, webhook fan-out, fleet hubs** | **BEAM / OTP** (`runtime = "beam"`) | Thousands of concurrent live sessions, fault-isolated `rest_for_one` + `:temporary` supervision trees, clean coordination of multi-step workflows |
| **Fast pre-flight gates, repo-defined hooks, secret/policy scanners, untrusted plugins** | **Wasm** (`runtime = "wasm"`, `wasmtime` + WASI) | Sub-millisecond cold start, deny-by-default capabilities (zero ambient env/network/fs), deterministic fuel limits — catches bad changes before booting a VM |
| **Real CI compilation & integration tests (`nix`, `cargo`, `clang`, `pytest`, databases, web servers, transcoding)** | **Linux / NixOS microVMs** (`runtime = "nixos-microvm"`) | Full Linux ELF toolchain + KVM isolation + shared read-only `/nix/store` over `virtiofs` + zero-capability PID 1, returning compact `afo-exec-block` receipts |
| **Hardware- or OS-locked workloads (Xcode/iOS signing, GPU benchmarks, ScreenCaptureKit)** | **Pinned native hosts** (`runtime = "native"`) | Scheduled by declarative capability tags (`arm64-darwin`, `amd-radv`, `nvidia-cuda`) over the exact same `pgwire` queue |

---

## Milestones

### Milestone 1 — Multi-runtime Work Unit core (**Complete**)
Proves the transactional `pgwire` + `jsonb` scheduling contract, multi-runtime workers, deterministic simulation testing, and live observability.

- [x] **Semantic status & resume:** `afo-osc7501-stream`, `afo-run` (`--backend rex|hc`), OSC 7577 resume records, colorized `afo-board` + `grc` rules.
- [x] **Transport prototype:** standalone `iroh-shim` (`afo-iroh`, QUIC + Ed25519 `NodeId` allowlist in `EndpointHooks::after_handshake`).
- [x] **PostgreSQL (`pgwire` + `jsonb`) control plane & deterministic runner:** `sql/work_units.sql`, `afo-exec-block`, atomic `FOR UPDATE OF w SKIP LOCKED` placement, monotonic fencing tokens, expired-lease reclaim, append-only `work_unit_events`.
- [x] **Seeded Deterministic Simulation (DST):** `afo-dst` + real PostgreSQL differential equivalence test.
- [x] **Wasm backend:** `afo-wasm-worker` (`wasmtime` + WASI capability confinement, fuel & memory limits).
- [x] **BEAM/OTP backend:** `afo-beam-worker` (Elixir/OTP `rest_for_one` infrastructure + `:temporary` `Task.Supervisor` children).
- [x] **Live control-plane board:** `afo-board --pg-dsn` / `AFO_PG_DSN` showing registered nodes, slots, and `work_units`.
- [x] **Packaging & shared agent skill:** Nix flake (`x86_64-linux`, `aarch64-linux`, `x86_64-darwin`, `aarch64-darwin`), 11 hermetic `nix flake check` checks, `skills/agent-fleet-ops/SKILL.md`.

### Milestone 2 — Cryptographic `iroh` identity, real microVM executor & chaos lab (**Next**)
Moves from single-host / trusted-LAN verification to real multi-host cryptographic identity, KVM/Incus isolation, and hardware-level fault injection.

- [ ] **Cryptographic node identity (`nodes.node_id = iroh Ed25519 NodeId`):** tunnel `pgwire` and Rex control traffic through `afo-iroh` so workers authenticate cryptographically rather than passing unverified `--node` strings; sign receipts/heartbeats for SPIFFE-grade provenance without SPIRE or Kubernetes.
- [ ] **Linux/NixOS microVM executor (`afo-microvm-worker`):** claim `runtime = "nixos-microvm"` Work Units, boot an ephemeral stripped virtio-only NixOS microVM (or Incus instance) with shared read-only `/nix/store` + ephemeral git worktree overlay, run `afo-exec-block` inside, and return the fenced `jsonb` receipt.
- [ ] **Multi-desktop rollout (`nix-clan-homelab` `nch-qmj8`):** deploy `inputs.agent-fleet-ops`, shared skill, and global `AFO.md` rules declaratively across shared NixOS workstation profiles and `x86_64-darwin` macOS desktops.
- [ ] **Proxmox + NixOS/Incus chaos lab (`nix-clan-homelab` `nch-p1gl`):** deploy a live PostgreSQL control-plane VM + heterogeneous Incus workers (`wasm`, `beam`, `nixos-microvm`) and verify hard power-off and `tc netem` partition failover with zero duplicate commits.

### Milestone 3 — Long-running services, credential broker & HTTPS ingress (the Kubernetes replacement bridge)
Extends the control plane from finite Work Units to production startup services.

- [ ] **Desired-state `services` table in `pgwire`:** declare long-running services (replica count, `flake.lock` rev, runtime, health probe, rolling-update generation) reconciled by BEAM/OTP supervisors across nodes.
- [ ] **Out-of-guest credential broker & egress proxy:** keep raw API keys/tokens outside microVMs and Wasm modules; scope outbound credentials to verified `NodeId` + `work_unit_id` / `service_id`.
- [ ] **Edge HTTPS ingress over `iroh`:** lightweight public reverse proxy (e.g., Caddy) terminating TLS and forwarding over `afo-iroh` to whichever node currently holds the active service lease across homelab, bare metal, or cloud hosts.

### Milestone 4 — Day-2 startup hardening
Makes the platform safe for paying users and unattended operation.

- [ ] **Durable control-plane HA & backups:** automated PostgreSQL PITR (`pgBackRest` or managed HA Postgres behind the unchanged `pgwire` contract).
- [ ] **Content-addressed artifact & log blob store:** S3/Garage/MinIO storage referenced by SHA-256 from `receipt_json` (keeping Postgres small and fast).
- [ ] **Metrics, alerting & 1-command rollback:** structured telemetry from `work_unit_events` + `flake.lock` generation rollback.

---

## Explicit non-goals
- No bare-metal replacement of Linux or its hardware driver suite.
- No wholesale LLM mechanical translation of the Linux kernel corpus.
- No forcing compilers, databases, or video transcoders into Wasm or BEAM.
