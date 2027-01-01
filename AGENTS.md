# AGENTS.md — agent-fleet-ops

## Mission
Build modular, composable agent-fleet tooling across Linux and macOS workstations:
- **Durable queue:** `beads-q` (`beads-queue` branch, prefix `afo`).
- **Semantic status:** OSC 7501 (`Program Status Protocol`) and OSC 7577 (`Program Resume Protocol`) adapters across `claude`, `codex`, `agy`, `opencode`, `copilot`, and `deepseek-harness`.
- **Pluggable runtimes:** Rex (`rex`) and `herdr-core` (`hc`), without hard-forking upstream TUIs unless necessary.
- **Transport:** `iroh` QUIC transport shim for zero-Tailscale/zero-Cloudflare mobile & cross-host connectivity.
- **Control plane & Work Units:** Deterministic, zero-LLM execution (`afo-exec-block`) paired with a PostgreSQL (`pgwire` + `jsonb`) capability- and capacity-aware placement ledger (`sql/work_units.sql`).

## Architectural Intent & Explicit Non-Goals
See the companion architecture document ([Rex Distributed Computing — Sandboxes & Pathway](https://deepwatrcreatur.github.io/rex-distributed-computing/agent-sandboxes.html)) for the full rationale. In short:

- **What we are building (3-stage evolutionary path):**
  1. Keep Linux + KVM on physical hosts and stripped virtio-only NixOS microVMs (ideally with zero-capability PID 1) for unmodified ELF toolchains; put `pgwire` + `jsonb` above them for fleet scheduling, leases, fencing, and audit, and Rex blocks for live typed execution without SSH.
  2. Add Wasm (WIT) and BEAM/OTP executors under the same `pgwire` Work Unit contract for workloads that do not need a full Linux VM, and keep raw logs/artifacts on the Rex/`iroh` data plane (never bloated into LLM context or SQL rows).
  3. Keep the `pgwire` + `jsonb` and Work Unit contracts stable so specialized transactional engines or virtio-only capability guests can plug in later without rewriting workers, boards, or callers.
- **Explicit non-goals (do not propose or build these):**
  - Do **not** attempt a bare-metal replacement of Linux or its physical hardware driver ecosystem.
  - Do **not** propose feeding the Linux kernel corpus to LLMs for wholesale mechanical translation (verification, hardware errata, and security model redesign make that the wrong target; keep LLM engineering focused on bounded, simulation-testable layers).
  - Do **not** force every workload into a single runtime (`wasm`, `beam`, `nixos-microvm`, and hardware-pinned `native` hosts each earn their place).

## Work queue (beads)
The live work queue lives on the orphan **`beads-queue` branch** (only `.beads/`, prefix `afo`), never on `main`:

```sh
beads-q ready --json
beads-q show <id>
beads-q update <id> --claim --actor <you>
beads-q comments add <id> "<branch and files>" --actor <you>
beads-q close <id> --reason "<what was done, PR link>" --actor <you>
```

- Claim via `beads-q` before starting; close only after the PR merges, citing the PR.
- Feature branches and PRs never touch `.beads/`.
- Name the bead on its own line in every PR description: `Bead: <id>` (or `Bead: none (<reason>)`).
- Never commit secrets, API keys, private hostnames, or personal logs.
- Keep scripts stdlib-only where practical, validate with `nix flake check` and unit tests before opening a PR.
