# AGENTS.md — agent-fleet-ops

## Mission
Build modular, composable agent-fleet tooling across Linux and macOS workstations:
- **Durable queue:** `beads-q` (`beads-queue` branch, prefix `afo`).
- **Semantic status:** OSC 7501 (`Program Status Protocol`) and OSC 7577 (`Program Resume Protocol`) adapters across `claude`, `codex`, `agy`, `opencode`, `copilot`, and `deepseek-harness`.
- **Pluggable runtimes:** Rex (`rex`) and `herdr-core` (`hc`), without hard-forking upstream TUIs unless necessary.
- **Transport:** `iroh` QUIC transport shim for zero-Tailscale/zero-Cloudflare mobile & cross-host connectivity.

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
