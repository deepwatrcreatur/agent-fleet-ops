# herdr-core (`hc`) backend

`hc` keeps programs running in persistent terminals on a Linux desktop. `afo-run` starts
workers in it, and `afo-board --include-hc` shows them beside Rex sessions. Checked against
`hc` 0.1.23 on the local machine; remote `hc` machines (`--host`) have not been exercised yet.

## Launch: `afo-run`

```sh
afo-run --backend hc --harness claude --bead afo-12 --prompt-file task.md --json
afo-run --backend hc --harness codex --bead afo-13 --prompt "Fix the parser test" -- -m gpt-5.6-sol
afo-run --backend hc --cmd "make test" --bead afo-14
afo-run --backend rex -S mac --session fleet --cwd /Users/me/repo --harness claude --bead afo-15 --prompt-file /Users/me/task.md
```

The terminal runs `<agent> | afo-osc7501-stream` under `bash -o pipefail`, so its exit code is
the agent's.

| Harness | Command | Prompt |
| --- | --- | --- |
| `claude` | `claude -p --verbose --output-format stream-json` | stdin |
| `codex` | `codex exec --json … -` | stdin |
| `agy` | `agy -p --output-format stream-json` | stdin |
| `opencode` | `opencode run --format json` | argument |
| `copilot` | `copilot -p` | argument |
| `deepseek` | `dsh --profile headless` | argument |
| any, with `--cmd` | your shell command | stdin, if given |

- **Permissions:** no approval-bypass flag is added. Headless agents cannot ask, so pass what the
  task needs after `--`, e.g. `-- --permission-mode acceptEdits`.
- **Prompts:** `--prompt` text is visible in the terminal's argv and limited to about 120 kB.
  Prefer `--prompt-file`. Do not put secrets in either `--prompt` or `--cmd`.
- **Environment:** the terminal gets the `hc` core's environment, not the caller's. An agent
  found on your shell's `PATH` may be missing, or a different install, there.
- **Lifetime:** workers use `--outlive-parent`, so they survive the coordinator that started them.
- **Remote (`--host`):** maps to `hc run --on <machine>` or `rex -S <server>`. `--cwd`,
  `--prompt-file` and `afo-osc7501-stream` (found on `PATH`, or `--stream-bin`) are then resolved
  on that machine, and `--repo` is not detected.

### `--json` output

```json
{
  "backend": "hc",
  "id": "t7",
  "bead": "afo-12",
  "harness": "claude",
  "cwd": "/home/me/repo",
  "repo": "repo",
  "name": "afo-12-claude",
  "host": "local",
  "session": null,
  "wait_command": ["hc", "wait", "t7", "--json"]
}
```

`id` is the `hc` address or the Rex block ID (Rex adds `window_id`). `--dry-run` prints the launch
command without running it. Exit codes: 0 launched, 1 launch failed, 2 bad usage.

## Wait and clean up

`wait_command` differs by backend:

- **Rex** returns when the program exits, with its exit code.
- **`hc`** returns as soon as the worker stops working, and itself exits 0. Read `reason`:
  `exit` (see `exit_code`), `status` (see `status`: `done`, `blocked`, `error`), or `timeout`
  (180 s by default; wait again). A `done` status arrives just before the exit.

Finished `hc` terminals stay listed until removed:

```sh
hc read --lines 200 t7   # output
hc rm t7                 # remove a finished terminal (hc kill t7 first if it is live)
```

### Root and child status records

`hc` tracks an OSC 7501 record without an `id` as the terminal's own (root) status, and records
with an `id` as children. Only the root drives `hc ls` and `hc wait`; with child records alone,
`hc wait` returns immediately. `afo-run` therefore passes `--id ''` to `afo-osc7501-stream` on this
backend. Do the same when building a pipeline by hand for `hc`.

## Monitor: `afo-board --include-hc --json`

Adds to the existing snapshot:

- `herdr_workers`: one entry per terminal in `hc ls --all`, live or finished. Fields
  shared with Rex workers: `tab`, `record_id`, `state`, `kind`, `app`, `msg`, `updated_at`, `age`,
  `running`, `exit_code`. Added: `backend`, `id`, `host`, `bead`, `repo`, `harness`, `labels`,
  `cwd`, `progress`, `finished`, `reason`, `needs_attention`.
- `herdr_error`: why `hc` could not be read, else `null`.
- `herdr_lines`: the former raw `hc ls` table, kept for existing consumers.

`state` is the OSC 7501 state, `running` if none was reported, or once finished `exit:<code>` (or
`hc`'s reason, such as `killed`). Running terminals count in `active_workers`.

`attention` includes `hc` entries (`"backend": "hc"`, `"session": "hc"`) that are blocked or in
error, plus finished terminals labelled `bead` or `harness` that failed or were lost. `hc kill`
raises no alert. `hc rm` clears one.

`hc ls` omits labels and messages, so the board makes one `hc get` call per terminal.

## Tests

```sh
python3 -m unittest discover -s tests -v                # fake hc and rex
AFO_LIVE_HC=1 python3 -m unittest discover -s tests -v  # plus a smoke test on the local hc
```

The smoke test launches a five-second command, checks it on the board while live and after exit,
then removes its terminal. `nix flake check` runs only the first form.
