# Reaping finished worker windows: `afo-board --reap`

`afo-run` opens each Rex worker window with `--keep-open`, so you can read a
worker's last screen after it exits. Those windows then stay until someone
closes them. `afo-board --reap` closes the ones whose work is finished, and
saves each one's transcript first.

```sh
afo-board --reap --dry-run --session agent-fleet-ops --repo agent-fleet-ops   # list, change nothing
afo-board --reap --session agent-fleet-ops --repo agent-fleet-ops             # close and save
```

It runs once and exits. `--json` prints the same results as JSON, and
`--host` reaches a session on another Rex host.

## What is closed

A window is closed only when **all** of these hold. Otherwise it is kept, and
the reason is printed.

| Check | Why |
| --- | --- |
| Its label is afo-run's `<bead>-<harness>`, such as `afo-koi-claude` | Windows you named yourself, Boards and demos are never touched |
| The worker's OSC 7501 record id (`<repo>/<bead>`, set by afo-run) names the same bead | An `afo-run --name` label that happens to look like another bead's is not trusted; a worker with no status record is kept |
| It holds exactly one block | Closing the window would close any block split into it |
| That block's process has exited (Rex reports `last_exit`) | A worker still running, or waiting for input, keeps its window |
| The bead is `closed` in a queue given with `--repo` or `--jsonl` | Closed means the PR merged. A bead that is open, blocked, deferred or missing from the queues keeps its window, so a failed worker stays up until you deal with it. The worker's own repo's queue decides; an id found with different statuses in other queues keeps its window |

The exit code does not matter: a worker that failed and whose bead was then
closed anyway is finished too.

## Transcripts

Before closing, the block's screen and scrollback (`rex capture --trim`) is
written to `$XDG_STATE_HOME/afo/transcripts/<session>/<label>-<block>.txt`
(default `~/.local/state/afo/transcripts`; change it with
`--transcript-dir`). Files are mode 0600 in 0700 directories, and an earlier
transcript is never overwritten (`.1.txt`, `.2.txt` follow). If the capture
is empty or fails, or the file cannot be written, the window stays open.

Transcripts can contain whatever the agent printed, including paths and
command output. Keep them out of Git.

## Limits

- The bead status comes from the local beads-q cache
  (`~/flakes-worktrees/<repo>/beads`), which is refreshed by every `beads-q`
  call. A bead closed since the last call still looks open, so its window is
  kept until the next refresh; that is the safe direction.
- Only Rex. herdr-core (`hc`) terminals are not reaped.
- If no bead is found in any queue given (a wrong `--repo`, or a cache that
  was never created), it stops without closing anything.
