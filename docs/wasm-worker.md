# Wasm Work Units (`afo-wasm-worker`)

`afo-wasm-worker` runs `runtime = "wasm"` [Work Units](work-units.md) under [`wasmtime`](https://wasmtime.dev) (flags verified against 51.0.1). A module starts with no capabilities, has a deterministic CPU budget, and produces the same compact receipt as other Work Units.

## Spec

```json
{
  "work_unit_id": "wu-wasm-1",
  "task_ref": "afo-wfz",
  "runtime": "wasm",
  "required_caps": ["wasm-component"],
  "min_ram_mb": 128,
  "steps": [
    {
      "id": "transform",
      "kind": "wasm",
      "module": "build/transform.wasm",
      "args": ["--format", "json"],
      "fuel": 50000000,
      "max_memory_mb": 64,
      "timeout_s": 10,
      "env": { "MODE": "strict" },
      "preopen_dirs": [
        { "host": "fixtures", "guest": "/in", "readonly": true },
        { "host": "out", "guest": "/out" }
      ]
    },
    { "id": "scan", "kind": "policy", "deny_regex": "API_KEY=", "paths": ["out"] }
  ],
  "artifacts": ["out/result.json"]
}
```

| `wasm` step field | Default | Meaning |
|---|---|---|
| `module` | required | `.wasm` file, relative to `--cwd` |
| `args` | `[]` | Arguments for the module |
| `fuel` | `1000000` | Instruction budget (`-W fuel=N`); most instructions cost 1 |
| `max_memory_mb` | none | Cap on each linear memory (`-W max-memory-size=N`) |
| `timeout_s` | `30` | Wall-clock limit, which also covers sleeping and compilation |
| `env` | `{}` | The guest's whole environment; visible in the host's process list, so not for secrets |
| `preopen_dirs` | `[]` | Directories to grant, as `{host, guest, readonly?}`; `readonly` defaults to `false` |
| `continue_on_error` | `false` | Run later steps even if this one fails |

Unknown fields are errors, so a misspelt limit cannot be ignored. `policy` steps work as usual. `exec` steps are refused, because they would run on the host.

## Capability model

- **Guest:** no network, host environment, stdin, or filesystem beyond `preopen_dirs`. Clocks and random numbers remain available.
- **Spec:** a spec may come from a shared queue, so its module, preopen, policy and artifact paths must resolve (after following symlinks) inside `--cwd`. The operator of the worker can add roots with `--allow-path DIR`; a spec cannot.
- **`readonly`:** `wasmtime run --dir` has no read-only mode. The guest therefore gets a private, write-protected copy, which is deleted afterwards. Copies are limited to 256 MiB.
- **Writable grants** may not overlap the log directory.
- **No `diff_stat` in receipts:** a guest could plant a `.git/config` that makes git run commands on the host.

## Failures

| Exit code | Cause |
|---|---|
| 1–125 | The module's own exit code; 1 is also used for `wasmtime` errors and for output over 16 MiB |
| 124 | Timed out (or the module's own exit code; see `summary`) |
| 126 | Refused: a path outside the allowed roots, or a missing or invalid module |
| 127 | `wasmtime` is missing or could not be started |
| 134 | Trap, such as `wasm trap: all fuel consumed by WebAssembly`; a module cannot exit with this code itself |

The receipt holds a one-line `summary`. The backtrace is in the full log, which `log_ref` and `log_sha256` identify.

## Quickstart

```sh
nix shell nixpkgs#wasmtime nixpkgs#wabt

# Locally
afo-wasm-worker run --spec wasm_wu.json --cwd . --osc7501

# From the queue
export AFO_PG_DSN="postgresql://localhost/afo_control"
afo-exec-block pg-register --node wasm-1 --cap wasm-component --ram-mb 512
afo-exec-block pg-enqueue --spec wasm_wu.json
afo-wasm-worker pg-worker --node wasm-1 --cwd . --once --osc7501
```

`pg-worker` claims only Work Units whose `runtime` is `wasm`, and does not start without `wasmtime`. Keep `--lease-seconds` (default 300) above the sum of a unit's `timeout_s`, or its lease can be reclaimed while it runs.

`afo-exec-block` runs `wasm` steps in the same sandbox, but its `pg-worker` claims any runtime, and it has no `--allow-path`.

## Tests

```sh
nix shell nixpkgs#wasmtime nixpkgs#wabt nixpkgs#postgresql -c \
  python3 -B -m unittest tests/test_wasm_worker.py -v
```

Modules are assembled from inline WAT. Tests whose tools are missing are skipped.
