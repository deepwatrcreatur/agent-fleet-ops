# OSC 7501 harness recipes

Local help confirmed the flags below for Claude, Codex, agy, OpenCode and
Copilot. Python fixtures exercise the event shapes in the table. No authenticated
model run, free-tier entitlement, live ACP exchange or terminal badge was verified.

Run from the checkout in Bash. Keep stderr separate and use `pipefail` so a
producer failure also fails the pipeline.

```bash
set -o pipefail
adapter=./bin/afo-osc7501-stream
claude -p --verbose --output-format stream-json < prompt.md | "$adapter" --harness claude --id demo/claude
codex exec --json - < prompt.md | "$adapter" --harness codex --id demo/codex
agy -p --output-format stream-json < prompt.md | "$adapter" --harness agy --id demo/agy
opencode run --format json "Inspect repo" | "$adapter" --harness opencode --id demo/opencode
copilot -p "Inspect repo" | "$adapter" --harness copilot --id demo/copilot
copilot -p "Inspect repo" --output-format json | "$adapter" --harness copilot --id demo/copilot-json
```

For OpenCode, check available models with `opencode models` and confirm the
price with the provider. Set `MODEL` to a currently available free
`provider/model` identifier. Free offerings can rotate. The adapter uses the
same parser for every model.

```bash
opencode run --format json -m "${MODEL:?Set MODEL first}" "Inspect repo" | "$adapter" --harness opencode --id demo/free
```

| Harness | Fixture coverage |
| --- | --- |
| agy | Its own `init` and `result` events; `step_update` events are not displayed. Claude-style events are accepted too. |
| Claude | Stream-json init, assistant text and tool blocks, result success and failure. Claude-style control requests and question tools are recognized when present. |
| Codex | Thread start, command and message items, turn completion and failure. Approval RPCs are recognized if forwarded by a client. |
| OpenCode | Step start, text, tool use, intermediate tool steps, stop, permission and error events. |
| Copilot | Print text, tool events and selected ACP notifications and permission requests. Feed a copy of messages from an ACP client. The adapter cannot conduct an ACP session or grant permission. |
| DeepSeek | OpenAI-compatible single-line SSE data, JSONL choices, plain text, errors and completion. No deepseek-harness executable was available to verify native flags. |
| Generic | Text or JSON summaries and explicit blocked, done or error states. |

Replay synthetic or previously captured data locally with these examples.

```bash
printf '%s\n' 'data: {"choices":[{"delta":{"content":"Hello"}}]}' 'data: [DONE]' | "$adapter" --harness deepseek
printf '%s\n' '{"method":"session/request_permission"}' | "$adapter" --harness copilot
printf '%s\n' '{"state":"blocked","kind":"auth","msg":"Sign in"}' | "$adapter" --harness generic
```

The adapter follows the [Rex OSC 7501 specification](https://www.superlogical.com/rex/docs/build/program-status).
Use one to eight slash-separated ID segments of 1–32 ASCII letters, digits,
underscores, dots, pluses or hyphens, up to 128 bytes total. An app is one segment.
Titles and messages are single-line base64 UTF-8. Local display limits are
60 and 120 characters respectively, subject to protocol byte limits.

Plain-text prompt detection is heuristic. Malformed lines are displayed as
sanitized text. A final blocked request stays blocked at EOF. Explicit stream
errors persist and exit 1. Otherwise EOF while working reports done, even for
an empty or interrupted producer stream. The adapter cannot see upstream exit
codes. Avoid sharing raw `--log` files, which may contain sensitive data.

Run `python3 -m unittest discover -s tests -v` to exercise the parser and wire output.
