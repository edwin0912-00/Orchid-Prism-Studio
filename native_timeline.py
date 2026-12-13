"""Small, conservative projections from native conversation JSONL records."""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import unquote, urlsplit


MAX_ITEM_TEXT_BYTES = 65_536
_SAFE_TOOL = re.compile(r"^[A-Za-z0-9_.:-]{1,96}$")
_SAFE_AGENT_PATH = re.compile(r"^/root(?:/[A-Za-z0-9_-]+)+$")
_HIDDEN = {"analysis", "thinking", "reasoning", "redacted_thinking", "chain_of_thought"}
_ACTIVE = {"running", "started", "in_progress", "working", "pending", "queued"}
_APPROVAL = {"waiting_on_approval", "approval_required", "needs_approval", "permission_denied"}
_DONE = {"completed", "done", "finished", "success", "succeeded", "end_turn"}
_FAILED = {"failed", "error", "cancelled", "canceled", "rejected"}
_UTC_TIMESTAMP = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|\+00:00)$"
)


class NativeTimelineError(ValueError):
    """A complete native record conflicts with its attached session binding."""


def _get_id(record: Mapping[str, Any], *keys: str) -> str | None:
    for key in keys:
        value = record.get(key)
        if (type(value) is str and value and len(value) <= 256 and
                "\0" not in value and not any(ord(char) < 32 for char in value)):
            return value
    return None


def _content_text(content: Any) -> str:
    if type(content) is str:
        return content
    if not isinstance(content, list):
        return ""
    chunks = []
    for part in content:
        if not isinstance(part, Mapping):
            continue
        kind = str(part.get("type") or "").casefold()
        if kind in {"text", "input_text", "output_text", "refusal"}:
            text = part.get("text")
            if type(text) is str and text:
                chunks.append(text)
    return "\n".join(chunks)


def _bounded(text: str, redact: Callable[[str], tuple[str, int]]) -> str:
    text = text.encode("utf-8", errors="replace").decode("utf-8").replace("\0", "�")
    text, _ = redact(text)
    encoded = text.encode("utf-8")
    if len(encoded) > MAX_ITEM_TEXT_BYTES:
        encoded = encoded[:MAX_ITEM_TEXT_BYTES]
        while encoded:
            try:
                text = encoded.decode("utf-8")
                break
            except UnicodeDecodeError as error:
                encoded = encoded[:error.start]
        if not encoded:
            return ""
    return text


def _status(state: Any) -> str:
    value = str(state or "").casefold().replace("-", "_")
    if value in _ACTIVE:
        return "running"
    if value in _APPROVAL:
        return "waiting_on_approval"
    if value in _DONE:
        return "completed"
    if value in _FAILED:
        return "failed"
    return "unverified"


def _workspace(record: Mapping[str, Any], provider: str) -> str | None:
    for container in (record, record.get("payload"), record.get("message")):
        if not isinstance(container, Mapping):
            continue
        for key in (("cwd", "workspace") if provider != "antigravity" else ("workspace", "cwd")):
            value = container.get(key)
            if type(value) is str and value:
                return value
    return None


def _check_workspace(record: Mapping[str, Any], provider: str,
                    workspace: str | tuple[str, ...] | None) -> None:
    raw = _workspace(record, provider)
    if raw is None or workspace is None:
        return
    if "\0" in raw:
        raise NativeTimelineError("native workspace identity changed")
    parsed = urlsplit(raw)
    if parsed.scheme:
        if parsed.scheme != "file" or parsed.netloc not in {"", "localhost"}:
            raise NativeTimelineError("native workspace identity changed")
        raw = unquote(parsed.path)
    path = Path(raw)
    roots = (workspace,) if type(workspace) is str else workspace or ()
    if not path.is_absolute() or not roots:
        raise NativeTimelineError("native workspace identity changed")
    try:
        path = path.resolve(strict=False)
        for candidate in roots:
            root = Path(candidate)
            if not root.is_absolute():
                continue
            try:
                path.relative_to(root.resolve(strict=False))
                return
            except ValueError:
                continue
    except OSError as error:
        raise NativeTimelineError("native workspace identity changed") from error
    raise NativeTimelineError("native workspace identity changed")


def _base(
    provider: str,
    record: Mapping[str, Any],
    session_id: str,
    line_offset: int,
    raw: bytes,
    redact: Callable[[str], tuple[str, int]],
) -> dict[str, Any]:
    payload = record.get("payload")
    payload = payload if isinstance(payload, Mapping) else {}
    item_id = _get_id(record, "uuid", "item_id", "itemId") or _get_id(
        payload, "uuid", "item_id", "itemId", "id"
    )
    turn_id = _get_id(record, "turn_id", "turnId") or _get_id(payload, "turn_id", "turnId")
    metadata = payload.get("metadata")
    if turn_id is None and isinstance(metadata, Mapping):
        turn_id = _get_id(metadata, "turn_id", "turnId")
    passthrough = payload.get("internal_chat_message_metadata_passthrough")
    if turn_id is None and isinstance(passthrough, Mapping):
        turn_id = _get_id(passthrough, "turn_id", "turnId")
    result = {
        "native_item_id": item_id or f"line:{line_offset}:{hashlib.sha256(raw).hexdigest()[:20]}",
        "native_session_id": session_id,
        "native_turn_id": turn_id,
        "author_kind": "owner",
        "author_display": provider.capitalize(),
        "observed_state": "completed",
    }
    created_at = _created_at(record, payload)
    if created_at is not None:
        result["created_at"] = created_at
    return result


def _message(
    base: dict[str, Any], kind: str, role: str, text: str,
    redact: Callable[[str], tuple[str, int]], *, parent_native_item_id: str | None = None,
) -> dict[str, Any] | None:
    full_hash = hashlib.sha256(redact(text)[0].encode('utf-8')).hexdigest() if role == 'user' else None
    text = _bounded(text, redact)
    if not text.strip():
        return None
    item = dict(base, kind=kind, author_kind="user" if role == "user" else "owner", text=text)
    if full_hash is not None:
        item['native_full_text_sha256'] = full_hash
    if parent_native_item_id:
        item["parent_native_item_id"] = parent_native_item_id
    return item


def _tool_name(value: Any) -> str:
    if type(value) is str and _SAFE_TOOL.fullmatch(value):
        return value
    return "tool"


def _author_label(value: Any) -> str:
    if type(value) is not str or not value:
        return "Subagent"
    basename = value.replace("\\", "/").rsplit("/", 1)[-1]
    label = re.sub(r"[^A-Za-z0-9_.:-]", "_", basename)[:96]
    return label or "Subagent"


def _created_at(record: Mapping[str, Any], payload: Mapping[str, Any]) -> float | None:
    metadata = payload.get("metadata")
    for container in (record, payload, metadata if isinstance(metadata, Mapping) else {}):
        for key in ("timestamp", "created_at", "create_time"):
            value = container.get(key)
            if type(value) is not str or len(value) > 64 or not _UTC_TIMESTAMP.fullmatch(value):
                continue
            try:
                parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
                if parsed.utcoffset() != timedelta(0):
                    continue
                created = parsed.timestamp()
            except (OverflowError, OSError, ValueError):
                continue
            if created > 0:
                return created
    return None


def _tool(
    base: dict[str, Any], name: Any, state: str,
    child_id: str | None = None,
) -> dict[str, Any]:
    item = dict(base, kind="tool", author_kind="owner",
                text=f"{_tool_name(name)}: {state}", observed_state=state)
    if child_id:
        item["native_child_id"] = child_id
    return item


def _usage(base: dict[str, Any], provider: str, scope_key: str,
           value: Any, line_offset: int) -> dict[str, Any] | None:
    if not isinstance(value, Mapping) or not 1 <= len(scope_key) <= 300:
        return None
    fields = {
        'input_tokens': value.get('input_tokens'),
        'output_tokens': value.get('output_tokens'),
        'cached_input_tokens': value.get('cached_input_tokens', 0) if provider == 'codex'
            else value.get('cache_read_input_tokens', 0),
        'cache_write_input_tokens': value.get('cache_write_input_tokens', 0) if provider == 'codex'
            else value.get('cache_creation_input_tokens', 0),
    }
    if any(type(count) is not int or not 0 <= count <= 2**53 - 1
           for count in fields.values()):
        return None
    return dict(base, kind='usage', provider=provider, scope_key=scope_key,
                native_offset=line_offset, **fields)


def _explicit_session_ids(provider: str, record: Mapping[str, Any]) -> list[str]:
    payload = record.get("payload")
    payload = payload if isinstance(payload, Mapping) else {}
    if provider == "codex":
        keys = ("thread_id", "session_id", "conversation_id", "run_id")
        values = [record.get(key) for key in keys] + [payload.get(key) for key in keys]
        if record.get("type") == "session_meta":
            meta = payload
            values.append(meta.get("id"))
    elif provider == "claude":
        values = [record.get("sessionId"), record.get("session_id")]
    else:
        values = [record.get("run_id"), record.get("session_id"),
                  payload.get("run_id"), payload.get("session_id")]
    return [value for value in values if type(value) is str and value]


def _known_state_item(base: dict[str, Any], event: str, state: str) -> dict[str, Any]:
    if state == "waiting_on_approval":
        label = _tool_name(event)
        text = (f"{label} requires approval" if label.casefold() not in
                {"tool", "approval", "session", "run", "subagent"} else
                "Provider action requires approval")
        return dict(base, kind="approval", author_kind="owner", text=text,
                    observed_state=state)
    labels = {
        "running": "started",
        "waiting_on_approval": "waiting for approval",
        "completed": "completed",
        "failed": "failed",
        "unverified": "changed",
    }
    return dict(base, kind="status", author_kind="owner",
                text=f"{event}: {labels[state]}", observed_state=state)


def parse_record(
    provider: str,
    record: Mapping[str, Any],
    session_id: str,
    line_offset: int,
    raw: bytes,
    redact: Callable[[str], tuple[str, int]],
    *,
    workspace: str | tuple[str, ...] | None = None,
) -> list[dict[str, Any]]:
    """Return only bounded visible messages or structural activity from one line."""
    if provider not in {"codex", "claude", "antigravity"}:
        return []
    _check_workspace(record, provider, workspace)
    explicit_ids = _explicit_session_ids(provider, record)
    if provider != "antigravity" and any(value != session_id for value in explicit_ids):
        raise NativeTimelineError("native session identity changed")

    base = _base(provider, record, session_id, line_offset, raw, redact)
    record_type = str(record.get("type") or record.get("event") or "").casefold()
    payload = record.get("payload")
    payload = payload if isinstance(payload, Mapping) else {}

    if provider == "claude":
        kind = record_type
        message = record.get("message")
        message = message if isinstance(message, Mapping) else {}
        parent = _get_id(record, "parentUuid", "parent_uuid")
        if kind in {"user", "assistant"}:
            content = message.get("content", record.get("content"))
            text = _content_text(content)
            item = _message(base, kind, kind, text, redact, parent_native_item_id=parent)
            result = [item] if item else []
            if kind == 'assistant':
                message_id = _get_id(message, 'id')
                usage = _usage(base, provider, 'message:' + message_id,
                               message.get('usage'), line_offset) if message_id else None
                if usage:
                    result.append(usage)
            parts = content if isinstance(content, list) else []
            for index, part in enumerate(parts):
                if not isinstance(part, Mapping):
                    continue
                part_type = str(part.get("type") or "").casefold()
                if part_type == "tool_use":
                    child = _get_id(part, "agentId", "agent_id", "child_session_id")
                    tool_base = dict(base)
                    if kind == "assistant":
                        tool_base["native_item_id"] = _get_id(part, "id") or (
                            f"{base['native_item_id']}:tool_use:{index}"
                        )
                    result.append(_tool(tool_base, part.get("name"), "running", child))
                elif part_type == "tool_result":
                    tool_base = dict(base)
                    tool_use_id = _get_id(part, "tool_use_id")
                    tool_base["native_item_id"] = (
                        f"{base['native_item_id']}:tool_result:{index}:" +
                        (tool_use_id or "result")
                    )
                    if tool_use_id:
                        tool_base["native_tool_use_id"] = tool_use_id
                    result.append(_tool(tool_base, "tool", "completed"))
            return result
        if kind == "progress":
            state = _status(record.get("status") or record.get("state") or payload.get("status"))
            text = _content_text(record.get("message") or payload.get("message"))
            if text and not _HIDDEN.intersection(text.casefold().split()):
                safe = _bounded(text, redact)
                return [dict(base, kind="status", author_kind="owner", text=safe,
                             observed_state=state)]
            return [_known_state_item(base, "Agent", state)]
        if kind in {"system", "queue-operation", "queue_operation"}:
            status = _status(record.get("subtype") or record.get("status") or record.get("state"))
            if status != "unverified":
                return [_known_state_item(base, "Session", status)]
        return []

    if provider == "codex":
        event_type = record_type
        item_type = str(payload.get("type") or "").casefold()
        if event_type == 'token_usage_record':
            turn_id = _get_id(payload, 'turn_id', 'turnId')
            usage = _usage(base, provider, 'turn:' + turn_id,
                           payload.get('turn_token_usage'), line_offset) if turn_id else None
            return [usage] if usage else []
        if event_type == "response_item":
            message = payload.get("message")
            message = message if isinstance(message, Mapping) else payload
            item_type = str(payload.get("type") or "").casefold()
            role = str(message.get("role") or payload.get("role") or "").casefold()
            if item_type == "message" and role in {"user", "assistant"}:
                text = _content_text(message.get("content", message.get("text")))
                item = _message(base, role, role, text, redact,
                                parent_native_item_id=_get_id(payload, "parent_id", "parent_item_id"))
                return [item] if item else []
            if item_type == "agent_message":
                text = _content_text(payload.get("content"))
                item = _message(base, "assistant", "assistant", text, redact)
                if item:
                    item["author_kind"] = "worker"
                    item["author_display"] = _author_label(payload.get("author"))
                    item["observed_state"] = _status(payload.get("status"))
                    author = payload.get("author")
                    if type(author) is str and len(author) <= 256 and _SAFE_AGENT_PATH.fullmatch(author):
                        item["native_child_id"] = author
                return [item] if item else []
            if item_type in {"function_call", "tool_call", "custom_tool_call"}:
                child = _get_id(payload, "child_thread_id", "child_session_id", "agent_id")
                item = dict(base)
                item["native_item_id"] = _get_id(payload, "id", "call_id") or base["native_item_id"]
                state = _status(payload.get("status"))
                if state == "unverified":
                    state = "running"
                if state == "waiting_on_approval":
                    return [_known_state_item(base, payload.get("name") or payload.get("tool_name") or
                                              "Provider action", state)]
                return [_tool(item, payload.get("name") or payload.get("tool_name"), state, child)]
            if item_type in {"function_call_output", "tool_result", "custom_tool_call_output"}:
                item = dict(base)
                state = _status(payload.get("status"))
                if state == "unverified":
                    state = "completed"
                return [_tool(item, payload.get("name") or "tool", state)]
            return []
        if event_type == "event_msg":
            name = str(payload.get("type") or "").casefold()
            state = _status(payload.get("status") or payload.get("state") or name)
            if name in {"approval_required", "waiting_on_approval", "permission_denied"}:
                return [_known_state_item(base, payload.get("tool_name") or payload.get("name") or
                                          "Provider action", "waiting_on_approval")]
            if name in {"task_started", "turn_started", "turn_begin", "agent_started"}:
                return [_known_state_item(base, "Turn", "running")]
            if name in {"task_complete", "turn_completed", "turn_complete", "agent_finished"}:
                return [_known_state_item(base, "Turn", "completed")]
            if name in {"task_failed", "turn_failed", "agent_failed"}:
                return [_known_state_item(base, "Turn", "failed")]
            if name in {"agent_message", "progress", "agent_progress"}:
                text = _content_text(payload.get("message") or payload.get("text"))
                if text:
                    return [dict(base, kind="status", author_kind="owner",
                                 text=_bounded(text, redact), observed_state="running")]
            if name.startswith(("collab_agent_", "agent_", "item.")):
                child = _get_id(payload, "child_thread_id", "child_session_id", "agent_id")
                safe_name = re.sub(r"[^A-Za-z0-9_.:-]", "_", name)[:96]
                item = _known_state_item(base, safe_name or "Agent", state)
                if child:
                    item["native_child_id"] = child
                    item["author_kind"] = "worker"
                    item["author_display"] = "Subagent"
                return [item]
            return []
        if event_type in {"user", "assistant"}:
            role = str(record.get("role") or event_type).casefold()
            if role in {"user", "assistant"}:
                text = _content_text(record.get("content", record.get("text", record.get("message"))))
                item = _message(base, role, role, text, redact)
                return [item] if item else []
        return []

    # Antigravity bridge transcript/census JSONL. Never copy tool output or
    # requested-model fields into the public timeline.
    if record_type in _HIDDEN or str(payload.get("type") or "").casefold() in _HIDDEN:
        return []
    root_ids = [value for value in (record.get("conversation_id"), record.get("run_id"), record.get("session_id"),
                                    payload.get("conversation_id"), payload.get("run_id"),
                                    payload.get("session_id"))
                if type(value) is str and value]
    child_id = (_get_id(record, "child_id", "agent_id", "agentId") or
                _get_id(payload, "child_id", "agent_id", "agentId"))
    conversation_id = _get_id(record, "conversation_id") or _get_id(payload, "conversation_id")
    parent_id = (_get_id(record, "parent_id", "parentId") or
                 _get_id(payload, "parent_id", "parentId"))
    child_record = bool(conversation_id and conversation_id != session_id and parent_id == session_id)
    if any(value != session_id for value in root_ids) and not child_record:
        raise NativeTimelineError("native session identity changed")
    event_type = record_type or str(payload.get("type") or "").casefold()
    role = str(record.get("role") or payload.get("role") or event_type).casefold()
    if child_record:
        child_id = conversation_id
    if role in {"user", "assistant", "agent_message"}:
        text = _content_text(record.get("text", record.get("content", record.get("message",
                              payload.get("text", payload.get("content", payload.get("message")))))))
        msg_role = "assistant" if role == "agent_message" else role
        item = _message(base, msg_role, msg_role, text, redact)
        if item:
            item["native_child_id"] = child_id if child_record or child_id else None
            if item.get("native_child_id") is None:
                del item["native_child_id"]
            if child_record:
                item["author_kind"] = "worker"
                item["author_display"] = "Subagent"
            return [item]
    if event_type in {"tool", "tool_call", "function_call", "tool_use"}:
        return [_tool(base, record.get("name") or record.get("tool_name") or
                      payload.get("name") or payload.get("tool_name"), "running", child_id)]
    census = record.get("agents") or payload.get("agents")
    if isinstance(census, list):
        projected = []
        for agent in census:
            if not isinstance(agent, Mapping):
                continue
            child = _get_id(agent, "conversation_id", "session_id", "run_id", "agent_id")
            parent = _get_id(agent, "parent_id", "parentId")
            if not child or child == session_id or parent != session_id:
                continue
            state = _status(agent.get("status") or agent.get("state"))
            item = _known_state_item(base, "Subagent", state)
            # A stable child ID is not an event ID: each census row is a new observation.
            item["native_item_id"] = f"census:{line_offset}:{hashlib.sha256(child.encode()).hexdigest()[:20]}"
            item["native_child_id"] = child
            item["author_kind"] = "worker"
            item["author_display"] = "Subagent"
            projected.append(item)
        if projected:
            return projected
    state = _status(record.get("state") or record.get("status") or
                    payload.get("state") or payload.get("status") or event_type)
    if child_id or child_record or state != "unverified":
        label = "Subagent" if child_id or child_record else "Run"
        item = _known_state_item(base, label, state)
        if child_id:
            item["native_child_id"] = child_id
            item["author_kind"] = "worker"
            item["author_display"] = "Subagent"
        return [item]
    return []


__all__ = ["NativeTimelineError", "parse_record", "MAX_ITEM_TEXT_BYTES"]
