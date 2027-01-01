---
name: agent-fleet-ops
description: >-
  Orchestrate multi-agent fleets, launch colorized OSC 7501/7577 worker panes in Rex or
  herdr-core (hc), monitor boards alongside beads-q, offload deterministic build/test/policy
  steps to zero-LLM Work Units (afo-exec-block / afo-wasm-worker) with optional PostgreSQL
  (pgwire + jsonb) capability placement, and run seeded deterministic simulation (afo-dst).
  Use when spawning coding agents (claude, codex, agy, opencode, copilot, deepseek), running
  a fleet board, coordinating multi-agent tasks across Rex/hc or workstations, or verifying
  Work Unit schedulers. Prefer `afo-*` commands over raw `rex window new`, ad-hoc `tmux`,
  or burning LLM turns on noisy build/test loops.
---

# Agent Fleet Ops (`afo`)

`agent-fleet-ops` provides composable CLI primitives for multi-agent orchestration across Rex (`rex`), `herdr-core` (`hc`), `beads-q`, and PostgreSQL (`pgwire` + `jsonb`) Work Units.

## Quick tool selector

| Goal | Command |
| --- | --- |
| Spawn a colorized coding agent in a Rex tab or `hc` terminal with live OSC 7501 badges | `afo-run --backend rex\|hc ...` |
| Pipe a headless agent JSON stream into live ANSI output + OSC 7501 (+ optional OSC 7577) | `afo-osc7501-stream --harness <name> ...` |
| Watch live Rex/`hc` workers alongside `beads-q` queues | `afo-board --session <name> --repo <name> [--include-hc]` |
| Run deterministic build/test/policy steps at 0 LLM tokens with compact JSON receipts | `afo-exec-block run --spec <file> --osc7501` |
| Claim & run PostgreSQL (`pgwire`) Work Units by capability & RAM | `afo-exec-block pg-worker --dsn <dsn> --node <id> [--once]` |
| Run deny-by-default Wasm Work Units (`wasmtime` + WASI fuel/dir limits) | `afo-wasm-worker run\|pg-worker ...` |
| Verify Work Unit scheduler invariants with seeded deterministic simulation | `afo-dst --seed 42 --ticks 300 --json` |

## Standard operating patterns

### 1. Spawning worker agents (always prefer `afo-run` over raw `rex`)

Using `afo-run` automatically pipes the worker through `afo-osc7501-stream` under `bash -o pipefail`, giving the user semantic ANSI colors in the pane, live OSC 7501 badges in Rex desktop/mobile and `afo-board`, and exact exit-code preservation.

```sh
# Codex worker in an isolated git worktree (use workspace-write + prompt file):
afo-run --backend rex --session <session> --harness codex \
  --bead <bead-id> --repo <repo> --cwd <worktree> --prompt-file <prompt.md> --json \
  -- --sandbox workspace-write --skip-git-repo-check

# Claude Code worker in an isolated git worktree:
afo-run --backend rex --session <session> --harness claude \
  --bead <bead-id> --repo <repo> --cwd <worktree> --prompt-file <prompt.md> --json \
  -- --dangerously-skip-permissions

# Linux desktop herdr-core backend:
afo-run --backend hc --harness claude \
  --bead <bead-id> --repo <repo> --cwd <worktree> --prompt-file <prompt.md> --json
```

Wait reactively on the returned `wait_command` (e.g. `rex wait --session <session> --json <block_id>`) instead of polling in a loop.

### 2. Keep `beads-q` and live panes 1:1

- Claim a bead (`beads-q update <id> --claim --actor <harness>`) before launching a worker.
- Never commit `.beads/` to `main` or feature branches.
- Include `Bead: <id>` on its own line in PR descriptions.
- Close or defer beads immediately when work finishes so `afo-board` matches open workers 1:1.

### 3. Offload deterministic loops to `afo-exec-block` / `afo-wasm-worker`

Do not waste LLM context re-reading 10,000-token build or test logs across turns. Wrap repeatable `exec` + `policy` (`deny_regex`) checks in a Work Unit JSON spec and run:

```sh
afo-exec-block run --spec work_unit.json --cwd . --osc7501
```

- `stdout` emits only the compact typed JSON receipt (step summary, exit code, SHA-256, `block_ref#L...` pointer, redacted policy hits).
- `stderr` emits live OSC 7501 status updates so the run shows up in Rex and `afo-board`.
- For multi-host or multi-runtime routing (`wasm`, `beam`, `nixos-microvm`, `native`), use `afo-exec-block pg-init` / `pg-register` / `pg-enqueue` / `pg-worker` (or `afo-wasm-worker pg-worker` for `runtime = "wasm"`).

### 4. Fleet oversight board

```sh
afo-board --session <session> --repo <repo> --include-hc
```

Pass `--once` for a single snapshot or `--json` for structured machine inspection.
