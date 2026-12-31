"""Normalized agent events, and parsers for each supported harness's output stream."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from typing import Any, Iterator

HARNESSES = ("claude", "codex", "agy", "opencode", "copilot", "deepseek", "generic")


@dataclass(frozen=True)
class AgentEvent:
    """One thing an agent did or said.

    kind: what it is, for display: init, info, tool, edit, think, text, blocked, done or error.
    state: the OSC 7501 state it puts the agent in: working, blocked, done or error.
    text: untrusted display text; sanitize it before writing it to a terminal.
    blocked_kind: what a blocked agent waits for: permission, question or auth.
    chunk: text is a streamed fragment, to be continued on the same line.
    failed: a tool call or command failed, though the agent itself carries on.
    session_id: on init events, the harness's id for the session, if it is a safe one.
    """

    kind: str
    state: str
    text: str
    blocked_kind: str | None = None
    chunk: bool = False
    failed: bool = False
    session_id: str | None = None


REQUESTS = {
    "permission": ("permission", "permission_request", "approval_required", "approval_request",
                   "permission.asked", "permission.requested", "request_permission",
                   "can_use_tool", "requestapproval", "permission.request"),
    "question": ("question", "question.asked", "askuserquestion", "request_user_input",
                 "user_input.requested", "requestuserinput"),
    "auth": ("auth", "auth_required", "authentication_required", "auth.required"),
}
EDIT_TOOLS = ("edit", "multiedit", "write", "notebookedit", "patch", "apply_patch", "edit_file", "write_file")
# Never starts with a dash, so an id cannot be taken for an option when it is put in a command.
SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
RESUME_COMMANDS = {
    "claude": ("claude", "--resume"),
    "codex": ("codex", "exec", "resume"),
    "agy": ("agy", "--resume"),
    "opencode": ("opencode", "--session"),
}


def resume_argv(harness: str, session_id: str | None) -> list[str] | None:
    """The command that resumes a session, or None if there is no safe one."""
    if harness not in RESUME_COMMANDS or not session_id or not SESSION_ID.fullmatch(session_id):
        return None
    return [*RESUME_COMMANDS[harness], session_id]


def obj(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def objects(value: Any) -> Iterator[dict]:
    if isinstance(value, list):
        yield from (item for item in value if isinstance(item, dict))


def request_kind(event: Any) -> str | None:
    name = str(event).lower().rsplit("/", 1)[-1]
    for kind, names in REQUESTS.items():
        if name in names:
            return kind
    return None


def prompt_kind(text: str) -> str | None:
    if re.search(r"^(?:please )?(?:sign in|log in|authentication required|login required)\b", text, re.I):
        return "auth"
    if re.search(r"^(?:permission required|approval required|approve\b|allow\b.*\?|do you want to allow)|\[y/n\]", text, re.I):
        return "permission"
    if re.match(r"^(?:question:|input required|please enter\b)", text, re.I):
        return "question"
    return None


def working(kind: str, text: str, failed: bool = False) -> AgentEvent:
    return AgentEvent(kind, "working", text, failed=failed)


def initialized(text: str, session_id: Any) -> AgentEvent:
    safe = isinstance(session_id, str) and SESSION_ID.fullmatch(session_id)
    return AgentEvent("init", "working", text, session_id=session_id if safe else None)


def finished(failed: Any, text: str) -> AgentEvent:
    state = "error" if failed else "done"
    return AgentEvent(state, state, text)


def blocked(blocked_kind: str, text: str) -> AgentEvent:
    return AgentEvent("blocked", "blocked", text, blocked_kind)


def output(text: str, kind: str = "text") -> AgentEvent:
    """Free-form output, which may turn out to be a prompt for the user."""
    waiting_for = prompt_kind(text)
    return blocked(waiting_for, text) if waiting_for else working(kind, text)


def tool(name: Any, details: dict) -> AgentEvent:
    summary = next((details[k] for k in ("title", "file_path", "path", "pattern", "command",
                                         "description", "question", "status") if details.get(k)), "")
    text = f"{name}: {summary}" if summary else str(name)
    waiting_for = request_kind(name)
    if waiting_for:
        return blocked(waiting_for, text)
    kind = "edit" if str(name).lower() in EDIT_TOOLS else "tool"
    return working(kind, text, failed=details.get("status") in ("error", "failed"))


def parse_claude(event: dict, tag: Any) -> Iterator[AgentEvent]:
    """Claude Code's stream-json."""
    if tag == "system" and event.get("subtype") == "init":
        yield initialized(f"Initialized {event.get('model', 'agent')} ({str(event.get('session_id', ''))[:8]})",
                          event.get("session_id"))
    elif tag == "assistant":
        for block in objects(obj(event.get("message")).get("content")):
            if block.get("type") == "text":
                yield working("text", str(block.get("text", "")))
            elif block.get("type") == "tool_use":
                yield tool(block.get("name", "tool"), obj(block.get("input")))
    elif tag == "result":
        sub = event.get("subtype", "done")
        metrics = []
        duration, cost = event.get("duration_ms"), event.get("total_cost_usd")
        if isinstance(duration, (int, float)) and abs(duration) < 10**20:
            metrics.append(f"{duration / 1000:.1f}s")
        if isinstance(cost, (int, float)) and abs(cost) < 10**20:
            metrics.append(f"${cost:.4f}")
        summary = f"{sub} ({' '.join(metrics)})" if metrics else str(sub)
        if event.get("result"):
            summary += "\n" + str(event["result"])
        yield finished(event.get("is_error") or sub not in ("success", "done"), summary)


def parse_agy(event: dict, tag: Any) -> Iterator[AgentEvent]:
    """agy's own init and result events, or Claude-style stream-json."""
    name = event.get("event")
    if name == "init":
        session_id = event.get("conversation_id")
        yield initialized(f"Initialized agent ({str(session_id or '')[:8]})", session_id)
    elif name == "result":
        result = obj(event.get("result"))
        status = str(result.get("status") or "done")
        detail = result.get("error") or result.get("response")
        yield finished(status.lower() not in ("success", "done"), f"{status}\n{detail}" if detail else status)
    else:
        yield from parse_claude(event, tag)


def parse_codex(event: dict, tag: Any) -> Iterator[AgentEvent]:
    if tag == "thread.started":
        yield initialized(f"Thread {event.get('thread_id', '')} started", event.get("thread_id"))
    elif tag == "turn.completed":
        tokens = obj(event.get("usage")).get("output_tokens")
        yield finished(False, f"Completed (output_tokens={tokens})" if tokens is not None else "Turn completed")
    elif tag in ("item.started", "item.completed"):
        item = obj(event.get("item"))
        name = item.get("type")
        if name == "command_execution":
            code = item.get("exit_code")
            failed = code not in (None, 0)
            if tag == "item.started" or failed:
                label = "cmd:" if code is None else f"[cmd exit={code}]"
                yield working("tool", f"{label} {item.get('command', '')}", failed)
        elif tag == "item.completed" and name in ("agent_message", "reasoning"):
            yield working("think" if name == "reasoning" else "text", str(item.get("text", "")))
        elif name == "file_change":
            paths = [str(c.get("path", "")) for c in objects(item.get("changes"))]
            yield working("edit", "edited: " + ", ".join(paths[:3]))
        elif request_kind(name):
            yield tool(name, item)


def parse_opencode(event: dict, tag: Any) -> Iterator[AgentEvent]:
    part = obj(event.get("part"))
    if tag == "step_start":
        yield initialized("Step started", event.get("sessionID") or part.get("sessionID"))
    elif tag == "text" or part.get("type") == "text":
        yield working("text", str(part.get("text") or event.get("text") or ""))
    elif tag == "tool_use" or part.get("type") == "tool":
        yield tool(part.get("tool") or event.get("tool") or "tool", obj(part.get("state")))
    elif tag in ("step_finish", "session.idle"):
        reason = str(part.get("reason") or event.get("reason") or tag)
        if reason in ("stop", "end_turn", "session.idle", "error"):
            yield finished(reason == "error", reason)
        else:
            yield working("info", reason)


def parse_deepseek(event: dict, tag: Any) -> Iterator[AgentEvent]:
    """OpenAI-style chat completions, whole or as streamed deltas."""
    if "choices" not in event:
        yield from parse_generic(event, tag)
        return
    for choice in objects(event["choices"]):
        message = obj(choice.get("delta")) or obj(choice.get("message"))
        content = message.get("content") or choice.get("text")
        if content:
            yield working("text", str(content))
        for call in objects(message.get("tool_calls")):
            function = obj(call.get("function"))
            if function.get("name"):
                yield tool(function["name"], function)
        if choice.get("finish_reason") == "stop":
            yield finished(False, "Completed")


def parse_copilot(event: dict, tag: Any) -> Iterator[AgentEvent]:
    """Copilot's own JSON events, or Agent Client Protocol `session/update` notifications."""
    data = obj(event.get("data"))
    update = obj(obj(event.get("params")).get("update"))
    if update:
        tag, data = update.get("sessionUpdate"), update
    if tag in ("tool_call", "tool_call_update", "tool.execution_start", "tool.execution_complete"):
        yield tool(data.get("toolName") or data.get("title") or "tool", data)
    elif tag in ("session.idle", "result"):
        yield finished(event.get("is_error"), str(event.get("result") or tag))
    else:
        yield from parse_generic(event, tag, data)


def parse_generic(event: dict, tag: Any, data: dict | None = None) -> Iterator[AgentEvent]:
    if data is None:
        data = obj(event.get("data"))
    content = data.get("content") or data.get("deltaContent")
    text = obj(content).get("text") or content or next(
        (event[k] for k in ("msg", "message", "text") if event.get(k)), None)
    if text:
        yield output(str(text), "think" if re.search("reasoning|thought", str(tag)) else "text")
    elif event.get("status") or event.get("type"):
        yield output(str(event.get("status") or event["type"]), "info")
    else:
        yield working("info", json.dumps(event, ensure_ascii=False))


PARSERS = {
    "claude": parse_claude,
    "agy": parse_agy,
    "codex": parse_codex,
    "opencode": parse_opencode,
    "copilot": parse_copilot,
    "deepseek": parse_deepseek,
    "generic": parse_generic,
}


def parse_event(harness: str, event: dict) -> Iterator[AgentEvent]:
    """Parse one JSON object; errors and requests for the user look alike across harnesses."""
    tag = event.get("method") or event.get("type")
    if harness == "generic":
        tag = event.get("state") or event.get("status") or tag
    error = event.get("error")
    if error or tag in ("error", "turn.failed", "session.error"):
        detail = obj(obj(error).get("data")).get("message") or obj(error).get("message")
        yield finished(True, str(detail or obj(event.get("data")).get("message") or event.get("message")
                                 or event.get("msg") or error or tag))
        return

    request = obj(event.get("request"))
    kind = request_kind(request.get("subtype") if tag == "control_request" else tag)
    if tag == "blocked" or event.get("state") == "blocked":
        kind = request_kind(event.get("kind")) or "question"
    if kind:
        yield blocked(kind, str(event.get("message") or event.get("msg") or request.get("tool_name") or tag or kind))
    elif harness == "generic" and tag == "done":
        yield finished(False, str(event.get("msg") or event.get("message") or tag))
    else:
        yield from PARSERS[harness](event, tag)


def parse_line(harness: str, line: str) -> Iterator[AgentEvent]:
    """Parse one line of a harness's output, be it JSON or plain text."""
    line = line.strip()
    chunk = False
    if harness == "deepseek":  # may be a server-sent event stream
        if line.startswith((":", "event:", "id:", "retry:")):
            return
        chunk = line.startswith("data:")
        line = line.removeprefix("data:").strip()
        if line == "[DONE]":
            yield finished(False, "Completed")
            return
    if not line:
        return
    try:
        event = json.loads(line)
    except (ValueError, RecursionError):
        event = None
    for parsed in parse_event(harness, event) if isinstance(event, dict) else (output(line),):
        yield replace(parsed, chunk=True) if chunk and parsed.state == "working" else parsed
