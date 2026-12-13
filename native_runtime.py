"""Native provider lifecycle adapters and durable reusable-session records.

The provider owns its daemon/background process.  This module only sends
bounded protocol/CLI requests and records the exact IDs returned by that
provider; it never creates a supervisor or invents a native ID.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import inspect
import json
import os
from pathlib import Path
import re
import select
import stat
import subprocess
import sys
import time
import uuid
from typing import Any, Callable, Mapping

from runtime_registry import companion_path

AGY_WORK = Path.home() / ".local/bin/agy-work"
CODEX_COMPANION = companion_path()
KNOWN_RUNTIMES = {"codex", "claude", "antigravity"}
TERMINAL_STATES = {"failed", "cancelled", "awaiting_review", "accepted", "rejected"}
ACTIVE_STATES = {"dispatching", "submitted", "running", "waiting_on_approval", "needs_reconcile"}


class NativeProtocolError(ValueError):
    """A bounded native protocol response could not prove the requested action."""

    def __init__(self, message: str, *, state: str = "needs_reconcile"):
        super().__init__(message)
        self.state = state


class NativeAuthError(NativeProtocolError):
    def __init__(self, message: str = "native authentication required"):
        super().__init__(message, state="auth_required")


class NativeQuotaError(NativeProtocolError):
    def __init__(self, message: str = "native quota unavailable"):
        super().__init__(message, state="quota_exhausted")


def _safe(value: Any, name: str, *, allow_empty: bool = False, multiline: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise ValueError(f"{name} must be a non-empty string")
    if "\0" in value or (not multiline and ("\n" in value or "\r" in value)):
        raise ValueError(f"{name} contains a forbidden control character")
    return value


def _id(value: Any, name: str) -> str:
    value = _safe(value, name)
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}', value) or value in {'.', '..'}:
        raise ValueError(f"{name} must be a native ID, not a CLI option")
    return value


def _workspace(value: Any) -> str:
    value = _safe(value, "workspace")
    if not os.path.isabs(value):
        raise ValueError("workspace must be absolute")
    return value


def _json_value(value: Any, name: str = "value") -> Any:
    try:
        json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as error:
        raise NativeProtocolError(f"invalid {name}") from error
    return value


def _parse_json(stdout: str | bytes | None) -> tuple[list[dict[str, Any]], bool]:
    if isinstance(stdout, bytes):
        stdout = stdout.decode("utf-8", "replace")
    text = (stdout or "").strip()
    if not text:
        return [], False
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return [parsed], False
        if isinstance(parsed, list) and all(isinstance(item, dict) for item in parsed):
            return parsed, False
        return [], True
    except json.JSONDecodeError:
        events = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                return [], True
            if not isinstance(item, dict):
                return [], True
            events.append(item)
        return events, False


def _response_doc(response: Any) -> tuple[list[dict[str, Any]], bool]:
    """Normalize injected runner responses without accepting arbitrary prose."""
    if isinstance(response, Mapping):
        return [dict(response)], False
    if isinstance(response, (list, tuple)) and all(isinstance(item, Mapping) for item in response):
        return [dict(item) for item in response], False
    if isinstance(response, tuple) and len(response) >= 2:
        return _parse_json(response[1])
    stdout = getattr(response, "stdout", "")
    return _parse_json(stdout)


def _response_text(response: Any) -> tuple[str, str, int | None]:
    """Return bounded transport text for native CLIs whose output is not JSON."""
    stdout = getattr(response, "stdout", "")
    stderr = getattr(response, "stderr", "")
    code = getattr(response, "returncode", None)
    return (stdout.decode("utf-8", "replace") if isinstance(stdout, bytes) else str(stdout or ""),
            stderr.decode("utf-8", "replace") if isinstance(stderr, bytes) else str(stderr or ""),
            code if isinstance(code, int) else None)


def _event_type(event: Mapping[str, Any]) -> str:
    return str(event.get("type") or event.get("event") or event.get("method") or "").strip().lower()


def _find_value(events: list[dict[str, Any]], keys: tuple[str, ...]) -> str | None:
    for event in reversed(events):
        for key in keys:
            value = event.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        for container_key in ("result", "data", "params", "payload", "thread", "turn", "session"):
            container = event.get(container_key)
            if isinstance(container, Mapping):
                for key in keys:
                    value = container.get(key)
                    if isinstance(value, str) and value.strip():
                        return value.strip()
    return None


def _protocol_id(events: list[dict[str, Any]], field: str) -> str | None:
    """Extract a Codex protocol ID from the response result, never JSON-RPC id."""
    aliases = (field, field[0].lower() + field[1:])
    for event in reversed(events):
        containers = [event.get("result"), event.get("data"), event.get("payload"), event]
        for container in containers:
            if not isinstance(container, Mapping):
                continue
            value = None
            for alias in aliases:
                value = container.get(alias)
                if isinstance(value, Mapping):
                    value = value.get("id") or value.get(field) or value.get(alias)
                if isinstance(value, str) and value.strip():
                    return value.strip()
            kind = field.replace('_', '').removesuffix('Id').removesuffix('id').lower()
            for nested_key in (kind,) if kind in {'thread', 'turn', 'session'} else ():
                nested = container.get(nested_key)
                if isinstance(nested, Mapping):
                    value = nested.get("id") or nested.get(field) or nested.get(aliases[-1])
                    if isinstance(value, str) and value.strip():
                        return value.strip()
    return None


def _observed_model(events: list[dict[str, Any]]) -> str | None:
    return _find_value(events, ("model_observed", "actual_model", "observed_model", "model_id", "model_name"))


def _status(events: list[dict[str, Any]]) -> str:
    for event in reversed(events):
        values: list[Any] = [event.get("state"), event.get("status"), event.get("subtype")]
        for container_key in ("result", "data", "payload", "thread", "turn"):
            container = event.get(container_key)
            if isinstance(container, Mapping):
                values.extend((container.get("state"), container.get("status"), container.get("subtype")))
                nested_turns = container.get("turns")
                if isinstance(nested_turns, list):
                    values.extend(item.get("status") or item.get("state") for item in nested_turns if isinstance(item, Mapping))
        for value in values:
            if isinstance(value, str) and value.strip():
                return value.strip().casefold()
        event_type = _event_type(event)
        if event_type:
            if event_type in {"turn.completed", "turn_complete", "completed", "success", "result"}:
                return "completed"
            if event_type in {"turn.failed", "turn_failed", "failed", "error"}:
                return "failed"
            if event_type in {"permission_denied", "approval_required", "waiting_on_approval"}:
                return "waiting_on_approval"
            if event_type in {"cancelled", "canceled", "interrupted"}:
                return "cancelled"
    return "unknown"


def _safe_output(events: list[dict[str, Any]]) -> Any:
    if not events:
        return None
    value: Any = events[-1].get("result")
    if value is None:
        value = events[-1].get("output")
    if value is None:
        value = events[-1]
    if isinstance(value, str) and len(value) > 16384:
        return value[:16381] + "..."
    try:
        return _json_value(value, "native output")
    except NativeProtocolError:
        return None


def _native_session_id(handle: Mapping[str, Any]) -> str:
    runtime = handle.get("runtime")
    if runtime == "codex":
        return _id(handle.get("thread_id") or handle.get("native_session_id"), "thread_id")
    if runtime == "claude":
        return _id(handle.get("native_session_id"), "native_session_id")
    if runtime == "antigravity":
        return _id(handle.get("native_session_id") or handle.get("run_id"), "run_id")
    raise ValueError("unknown native runtime")


def _handle_valid(handle: Mapping[str, Any], *, action: str = "observe") -> dict[str, Any]:
    if not isinstance(handle, Mapping):
        raise ValueError("native handle must be an object")
    result = dict(handle)
    runtime = _id(result.get("runtime"), "runtime")
    if runtime not in KNOWN_RUNTIMES:
        raise ValueError("unsupported native runtime")
    _safe(result.get("profile"), "profile")
    _workspace(result.get("workspace"))
    _native_session_id(result)
    if runtime == "codex":
        _id(result.get("thread_id"), "thread_id")
        if result.get("native_session_id") != result.get("thread_id"):
            raise ValueError("Codex thread/session mismatch")
        if action == "cancel":
            _id(result.get("turn_id"), "turn_id")
    elif runtime == "claude" and action == "cancel" and not result.get("process_start_identity"):
        raise ValueError("Claude process identity required before cancellation")
    elif runtime == "antigravity":
        _id(result.get("run_id"), "run_id")
    for key in ("route_id", "turn_id", "run_id", "execution_id", "owner_daemon_id"):
        if result.get(key) is not None:
            _id(result[key], key)
    identity = result.get("process_start_identity")
    if identity is not None:
        if isinstance(identity, str):
            _id(identity, "process_start_identity")
        elif not isinstance(identity, Mapping):
            raise ValueError("process_start_identity must be a bounded string or object")
        else:
            _json_value(identity, "process_start_identity")
    return result


def resume_identity_changed(provider: str, previous: Mapping[str, Any], fresh: Mapping[str, Any]) -> bool:
    """Require a resumed receipt to identify a new provider execution."""
    if provider == "codex":
        if fresh.get('thread_id') != previous.get('thread_id'):
            return False
        keys = ("turn_id",)
    elif provider == "claude":
        if fresh.get('native_session_id') != previous.get('native_session_id'):
            return False
        keys = ("execution_id",)
    elif provider == "antigravity":
        keys = ("run_id",)
    else:
        return False
    for key in keys:
        old = previous.get(key)
        new = fresh.get(key)
        if old is None:
            continue
        if new is not None and new != old:
            return True
    return False


def _public_session(row: Mapping[str, Any]) -> dict[str, Any]:
    result = dict(row)
    raw = result.pop("handle_json", None)
    if raw is not None:
        try:
            result["handle"] = json.loads(raw)
        except (TypeError, ValueError, json.JSONDecodeError) as error:
            raise ValueError("corrupt native session handle") from error
    result["session_ref"] = result.get("id")
    return result


def validate_session_scope(session, handle):
    """Known reusable-session scope cannot change between native turns."""
    session = dict(session)
    old = json.loads(session.get('handle_json') or '{}')
    scope = {'runtime': session.get('runtime'), 'profile': session.get('profile'),
             'workspace': session.get('workspace'), 'route_id': old.get('route_id'),
             'model': session.get('model') or old.get('requested_model'),
             'effort': session.get('effort') or old.get('effort'),
             'account_pool_id': session.get('account_pool_id') or old.get('account_pool_id'),
             'read_only': old.get('read_only')}
    incoming = {**handle, 'model': handle.get('model') or handle.get('requested_model')}
    for key, value in scope.items():
        if value is not None and incoming.get(key) != value:
            raise ValueError('native session scope mismatch: ' + key)


class NativeSessionStore:
    """Durable session identity with a transactional per-attempt lease."""

    def __init__(self, store: Any):
        if not hasattr(store, "connect"):
            raise TypeError("store must provide connect()")
        self.store = store

    def _require_v2(self, db) -> None:
        has_table = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='native_sessions'"
        ).fetchone()
        if has_table is None:
            raise ValueError("NativeSessionStore requires schema_version=2")

    def bind(self, handle: Mapping[str, Any]) -> dict[str, Any]:
        checked = _handle_valid(handle)
        native_session_id = _native_session_id(checked)
        runtime = checked["runtime"]
        profile = _safe(checked["profile"], "profile")
        workspace = _workspace(checked["workspace"])
        now = time.time()
        session_ref = str(uuid.uuid4())
        encoded = json.dumps(checked, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        with self.store.connect() as db:
            self._require_v2(db)
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                "SELECT * FROM native_sessions WHERE runtime=? AND profile=? AND native_session_id=?",
                (runtime, profile, native_session_id),
            ).fetchone()
            if existing:
                validate_session_scope(existing, checked)
                old = _public_session(existing)
                old_handle = old.get("handle") or {}
                for key in ("workspace", "route_id"):
                    if old_handle.get(key) not in (None, checked.get(key)):
                        raise ValueError("native session identity is bound to a different scope")
                if existing['active_attempt_id'] is not None and old_handle != checked:
                    raise ValueError('cannot replace an active native session handle')
                db.execute(
                    "UPDATE native_sessions SET handle_json=?,updated_at=? WHERE id=?",
                    (encoded, now, existing["id"]),
                )
                row = db.execute("SELECT * FROM native_sessions WHERE id=?", (existing["id"],)).fetchone()
                return _public_session(row)
            db.execute(
                "INSERT INTO native_sessions "
                "(id,runtime,profile,native_session_id,account_pool_id,model,effort,workspace,handle_json,active_attempt_id,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,NULL,?,?)",
                (session_ref, runtime, profile, native_session_id, checked.get("account_pool_id"),
                 checked.get("model") or checked.get("requested_model"), checked.get("effort"),
                 workspace, encoded, now, now),
            )
            return _public_session(db.execute("SELECT * FROM native_sessions WHERE id=?", (session_ref,)).fetchone())

    def get(self, session_ref: str) -> dict[str, Any] | None:
        _id(session_ref, "session_ref")
        with self.store.connect() as db:
            self._require_v2(db)
            row = db.execute("SELECT * FROM native_sessions WHERE id=?", (session_ref,)).fetchone()
            return _public_session(row) if row else None

    def reserve_conversation(self, handle: Mapping[str, Any], command_id: str) -> dict[str, Any]:
        """Atomically bind and reserve an exact native session for one project send."""
        checked = _handle_valid(handle)
        command_id = _id(command_id, 'command_id')
        native_id = _native_session_id(checked)
        now = time.time()
        encoded = json.dumps(checked, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            command = db.execute('SELECT action,state FROM external_commands WHERE id=?',
                                 (command_id,)).fetchone()
            if command is None or command['action'] not in {'conversation.send', 'peer.ask', 'goal.continue'} or command['state'] not in {
                    'admitted', 'submitted', 'unknown'}:
                raise ValueError('native conversation command is not unresolved')
            row = db.execute('''SELECT * FROM native_sessions WHERE runtime=? AND profile=?
                AND native_session_id=?''',
                (checked['runtime'], checked['profile'], native_id)).fetchone()
            if row is None:
                session_ref = str(uuid.uuid4())
                db.execute('''INSERT INTO native_sessions
                    (id,runtime,profile,native_session_id,account_pool_id,model,effort,workspace,
                     handle_json,active_attempt_id,created_at,updated_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?)''',
                    (session_ref, checked['runtime'], checked['profile'], native_id,
                     checked.get('account_pool_id'), checked.get('model') or checked.get('requested_model'),
                     checked.get('effort'), checked['workspace'], encoded, command_id, now, now))
            else:
                validate_session_scope(row, checked)
                if row['active_attempt_id'] not in (None, command_id):
                    raise ValueError('native session is already reserved')
                session_ref = row['id']
                if row['active_attempt_id'] == command_id:
                    previous = json.loads(row['handle_json'])
                    if previous != checked and not resume_identity_changed(checked['runtime'], previous, checked):
                        raise ValueError('reserved native execution identity did not advance')
                    db.execute('''UPDATE native_sessions SET handle_json=?,updated_at=?
                        WHERE id=? AND active_attempt_id=?''',
                        (encoded, now, session_ref, command_id))
                else:
                    db.execute('''UPDATE native_sessions SET active_attempt_id=?,handle_json=?,updated_at=?
                        WHERE id=? AND active_attempt_id IS NULL''',
                        (command_id, encoded, now, session_ref))
            return _public_session(db.execute('SELECT * FROM native_sessions WHERE id=?',
                                              (session_ref,)).fetchone())

    def release_conversation(self, command_id: str) -> None:
        command_id = _id(command_id, 'command_id')
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            command = db.execute('SELECT action,state FROM external_commands WHERE id=?',
                                 (command_id,)).fetchone()
            if command is None or command['action'] not in {'conversation.send', 'peer.ask', 'goal.continue'} or command['state'] not in {
                    'observed', 'reconciled', 'rejected'}:
                raise ValueError('only a terminal project send can release its native session')
            db.execute('UPDATE native_sessions SET active_attempt_id=NULL,updated_at=? WHERE active_attempt_id=?',
                       (time.time(), command_id))

    def lease(self, session_ref: str, attempt_id: str) -> dict[str, Any]:
        _id(session_ref, "session_ref")
        _id(attempt_id, "attempt_id")
        with self.store.connect() as db:
            self._require_v2(db)
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM native_sessions WHERE id=?", (session_ref,)).fetchone()
            if row is None:
                raise ValueError("native session not found")
            active = row["active_attempt_id"]
            if active not in (None, attempt_id):
                raise ValueError("native session already has an active attempt")
            attempt = db.execute("SELECT state,session_ref,runtime FROM attempts WHERE id=?", (attempt_id,)).fetchone()
            if attempt is None:
                raise ValueError("attempt not found")
            if attempt["runtime"] != row["runtime"]:
                raise ValueError("attempt runtime does not match native session")
            if attempt["session_ref"] not in (None, session_ref):
                raise ValueError("attempt is bound to another native session")
            if attempt["state"] not in ACTIVE_STATES:
                raise ValueError("only an active attempt may lease a native session")
            db.execute("UPDATE native_sessions SET active_attempt_id=?,updated_at=? WHERE id=?", (attempt_id, time.time(), session_ref))
            if attempt["session_ref"] is None:
                db.execute("UPDATE attempts SET session_ref=? WHERE id=?", (session_ref, attempt_id))
            return _public_session(db.execute("SELECT * FROM native_sessions WHERE id=?", (session_ref,)).fetchone())

    def release(self, session_ref: str, attempt_id: str) -> dict[str, Any]:
        _id(session_ref, "session_ref")
        _id(attempt_id, "attempt_id")
        with self.store.connect() as db:
            self._require_v2(db)
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM native_sessions WHERE id=?", (session_ref,)).fetchone()
            if row is None:
                raise ValueError("native session not found")
            attempt = db.execute("SELECT state FROM attempts WHERE id=?", (attempt_id,)).fetchone()
            if attempt is None or attempt["state"] not in TERMINAL_STATES:
                raise ValueError("native session lease requires an exact known-terminal attempt")
            if row["active_attempt_id"] not in (None, attempt_id):
                raise ValueError("native session lease belongs to another attempt")
            if row["active_attempt_id"] is None:
                return _public_session(row)
            db.execute("UPDATE native_sessions SET active_attempt_id=NULL,updated_at=? WHERE id=?", (time.time(), session_ref))
            return _public_session(db.execute("SELECT * FROM native_sessions WHERE id=?", (session_ref,)).fetchone())


@dataclass(frozen=True)
class DispatchPacket:
    command_id: str
    attempt_id: str
    workspace: str
    prompt: str
    read_only: bool = False
    principal_file: str | None = None

    @classmethod
    def from_value(cls, packet: Any) -> "DispatchPacket":
        if isinstance(packet, cls):
            value = packet
        elif isinstance(packet, Mapping):
            value = cls(**dict(packet))
        elif all(hasattr(packet, field) for field in ("command_id", "attempt_id", "workspace", "prompt")):
            value = cls(packet.command_id, packet.attempt_id, packet.workspace, packet.prompt,
                        getattr(packet, "read_only", False), getattr(packet, "principal_file", None))
        else:
            raise ValueError("dispatch packet must be an object")
        return cls(
            _id(value.command_id, "command_id"),
            _id(value.attempt_id, "attempt_id"),
            _workspace(value.workspace),
            _safe(value.prompt, "prompt", allow_empty=True, multiline=True),
            bool(value.read_only),
            (None if value.principal_file is None else _workspace(value.principal_file)),
        )


class NativeRuntime:
    """Thin provider adapter using the route's existing native owner."""

    def __init__(self, route: Mapping[str, Any], *, runner: Callable[..., Any] = subprocess.run):
        if not isinstance(route, Mapping):
            raise TypeError("route must be an object")
        provider = route.get("provider") or route.get("runtime")
        if provider not in KNOWN_RUNTIMES:
            raise ValueError("unsupported native provider")
        executable = route.get("executable")
        if not isinstance(executable, str) or not os.path.isabs(executable) or "\0" in executable:
            raise ValueError("route executable must be absolute")
        profile = _safe(route.get("profile"), "profile")
        model = _safe(route.get("model"), "model")
        effort = _safe(route.get("effort"), "effort")
        if not callable(runner):
            raise TypeError("runner must be callable")
        self.route = dict(route)
        self.route.update({"provider": provider, "runtime": provider, "profile": profile, "model": model, "effort": effort})
        self.runner = runner

    @property
    def provider(self) -> str:
        return self.route["provider"]

    def _env(self, principal_file: str | None = None) -> dict[str, str]:
        env = self.route.get("env")
        if env is not None and not isinstance(env, Mapping):
            raise ValueError("route env must be an object")
        result = dict(os.environ)
        if isinstance(env, Mapping):
            result.update({str(key): str(value) for key, value in env.items() if isinstance(key, str) and isinstance(value, str)})
        if self.provider == "codex":
            result["CODEX_HOME"] = self.route["profile"]
        elif self.provider == "claude":
            result["CLAUDE_CONFIG_DIR"] = self.route["profile"]
            if self.route.get("secure_profile"):
                result["CLAUDE_SECURESTORAGE_CONFIG_DIR"] = self.route["secure_profile"]
        # Never let an explicitly configured subscription profile inherit API
        # overrides.  Values themselves are never logged or returned.
        for key in ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_BASE_URL"):
            result.pop(key, None)
        if principal_file is not None:
            result["PRISM_PRINCIPAL_FILE"] = principal_file
            if self.route.get('state_dir'):
                result['PRISM_SERVICE_STATE_DIR'] = str(self.route['state_dir'])
        return result

    def _call(self, argv: list[str], *, input_text: str | None = None, timeout: float = 30,
              principal_file: str | None = None, cwd: str | None = None) -> tuple[list[dict[str, Any]], bool, Any]:
        kwargs = {"capture_output": True, "text": True, "timeout": timeout, "check": False}
        if input_text is not None:
            kwargs["input"] = input_text
        else:
            kwargs['stdin'] = subprocess.DEVNULL
        kwargs["env"] = self._env(principal_file)
        if cwd is not None:
            kwargs["cwd"] = cwd
        try:
            signature = inspect.signature(self.runner)
            parameters = signature.parameters.values()
            accepts_kwargs = any(parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters)
            if not accepts_kwargs:
                kwargs = {key: value for key, value in kwargs.items() if key in signature.parameters}
        except (TypeError, ValueError):
            pass
        try:
            # Never retry a native start after a client-side TypeError: the
            # first call may already have detached provider work.
            response = self.runner(argv, **kwargs)
        except subprocess.TimeoutExpired as error:
            raise NativeProtocolError("native request timed out") from error
        except OSError as error:
            raise NativeProtocolError("native executable unavailable") from error
        events, malformed = _response_doc(response)
        return events, malformed, response

    def _receipt(self, state: str, handle: Mapping[str, Any] | None, events: list[dict[str, Any]], *, observed: bool = False, evidence_ref: str | None = None) -> dict[str, Any]:
        output = _safe_output(events)
        if evidence_ref is None:
            encoded = json.dumps(events, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            evidence_ref = hashlib.sha256(encoded).hexdigest() if events else None
        result: dict[str, Any] = {"state": state, "handle": dict(handle) if handle is not None else None,
                                  "observed": bool(observed), "evidence_ref": evidence_ref}
        if output is not None:
            result["output"] = output
            result["result_hash"] = hashlib.sha256(json.dumps(output, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        return result

    def _pre_effect_rejection(self, reason: str) -> dict[str, Any]:
        """Return a terminal local rejection without carrying an old handle."""
        receipt = self._receipt("failed", None, [{"state": "rejected", "reason": reason}], observed=True)
        receipt.update({"external_effect": False, "pre_effect_rejection": True, "reason": reason})
        return receipt

    def _ensure_ready(self) -> None:
        if self.route.get("trusted") is False or self.route.get("autostart_allowed") is False:
            raise ValueError("route is not trusted for native autostart")
        if self.route.get("enabled") is False:
            raise ValueError("route is disabled")

    def _journal(self, packet, phase, handle=None, error=None):
        if not self.route.get('state_dir'):
            return
        from updater import _atomic_json
        path = Path(self.route['state_dir']) / 'native-commands' / (_id(packet.command_id, 'command_id') + '.json')
        value = json.loads(path.read_text()) if path.is_file() and not path.is_symlink() else {}
        if error is not None:
            value['previous_phase'] = value.get('phase')
        value.update({'command_id': packet.command_id, 'attempt_id': packet.attempt_id, 'phase': phase,
                      'route_id': self.route.get('id'), 'workspace': packet.workspace,
                      'prompt_hash': hashlib.sha256(packet.prompt.encode('utf-8')).hexdigest(),
                      'client_user_message_id': packet.command_id, 'read_only': packet.read_only,
                      'route_pins': {key: self.route.get(key) for key in (
                          'id', 'provider', 'profile', 'executable', 'model', 'effort',
                          'version', 'observed_version', 'executable_sha256')},
                      'observed_at': time.time()})
        if handle is not None:
            value['handle'] = handle
        if error is not None:
            value['error_type'] = type(error).__name__
            value['rpc_error'] = getattr(error, 'rpc_error', None)
        _atomic_json(path, value)

    def _scoped_mcp_config(self, principal_file: str | None) -> dict[str, Any] | None:
        config = self.route.get("mcp_config")
        if config is None and self.route.get("mcp_server") is not None:
            config = {"prism": self.route["mcp_server"]}
        if config is None:
            return None
        if not isinstance(config, Mapping):
            raise ValueError("route mcp_config must be an object")
        result = json.loads(json.dumps(config, ensure_ascii=False, allow_nan=False))
        if "mcpServers" in result:
            servers_key = "mcpServers"
        elif "mcp_servers" in result:
            servers_key = "mcp_servers"
        else:
            # A direct server map is accepted only when explicitly configured.
            servers_key = "mcpServers" if self.provider == "claude" else "mcp_servers"
            result = {servers_key: result}
        if principal_file is not None:
            servers = result.get(servers_key)
            if not isinstance(servers, Mapping) or not servers:
                raise ValueError("scoped worker MCP config has no server")
            injected = False
            for server in servers.values():
                if isinstance(server, Mapping):
                    env = dict(server.get("env") or {})
                    env["PRISM_PRINCIPAL_FILE"] = principal_file
                    env['PYTHONDONTWRITEBYTECODE'] = '1'
                    server["env"] = env
                    if self.provider == 'claude':
                        server['alwaysLoad'] = True
                    injected = True
            if not injected:
                raise ValueError("scoped worker MCP config has no server definition")
            if self.provider == 'codex':
                import tomllib
                profile_config = Path(self.route['profile']) / 'config.toml'
                inherited = tomllib.loads(profile_config.read_text()) if profile_config.is_file() else {}
                result[servers_key] = {**{name: {'enabled': False} for name in inherited.get('mcp_servers', {})},
                                       **servers}
                result['plugins'] = {name: {'enabled': False} for name in inherited.get('plugins', {})}
        return result

    def recover_codex_partial(self, partial: Mapping[str, Any], *, prompt_hash: str | None = None,
                              client_user_message_id: str | None = None,
                              expected_thread_id: str | None = None) -> dict[str, Any] | None:
        """Recover one acknowledged Codex turn by exact read-only evidence."""
        if self.provider != 'codex' or not isinstance(partial, Mapping):
            return None
        thread_id = partial.get('thread_id') or partial.get('native_session_id')
        workspace = partial.get('workspace')
        if not isinstance(thread_id, str) or not isinstance(workspace, str) or not workspace:
            return None
        if expected_thread_id is not None and expected_thread_id != thread_id:
            return None
        if not isinstance(prompt_hash, str) or not re.fullmatch(r'[0-9a-f]{64}', prompt_hash):
            return None
        if client_user_message_id is not None and not isinstance(client_user_message_id, str):
            return None
        try:
            events, malformed = self._codex_rpc([('thread/read', {'threadId': thread_id, 'includeTurns': True})])
        except Exception:
            return None
        thread = next((event.get('result', {}).get('thread') for event in reversed(events)
                       if isinstance(event.get('result'), Mapping) and isinstance(event['result'].get('thread'), Mapping)), None)
        if (malformed or not isinstance(thread, Mapping) or thread.get('id') != thread_id or
                thread.get('cwd') != workspace or thread.get('modelProvider') != 'openai' or
                thread.get('model') != self.route['model']):
            return None
        matches = []
        for turn in thread.get('turns', []):
            if not isinstance(turn, Mapping):
                continue
            native_client_id = turn.get('clientUserMessageId') or turn.get('client_user_message_id')
            item_client_ids = [item.get('clientId') or item.get('client_id') for item in turn.get('items', [])
                               if isinstance(item, Mapping) and isinstance(item.get('clientId') or item.get('client_id'), str)]
            client_ids = ([native_client_id] if isinstance(native_client_id, str) else []) + item_client_ids
            if client_user_message_id is not None and client_user_message_id not in client_ids:
                continue
            user_text = None
            for item in turn.get('items', []):
                if not isinstance(item, Mapping) or item.get('type') not in {'userMessage', 'user_message'}:
                    continue
                content = item.get('content')
                if isinstance(content, str):
                    user_text = content
                elif isinstance(content, list):
                    parts = [part.get('text') for part in content
                             if isinstance(part, Mapping) and part.get('type') == 'text' and isinstance(part.get('text'), str)]
                    if parts:
                        user_text = ''.join(parts)
                if user_text is not None:
                    break
            if user_text is not None and hashlib.sha256(user_text.encode('utf-8')).hexdigest() == prompt_hash:
                matches.append(turn)
        if len(matches) != 1:
            return None
        turn_id = matches[0].get('id')
        if not isinstance(turn_id, str) or not turn_id.strip():
            return None
        result = {
            'runtime': 'codex', 'profile': self.route['profile'], 'workspace': workspace,
            'route_id': self.route.get('id'), 'executable': self.route['executable'],
            'adapter_version': self.route.get('observed_version') or self.route.get('version'),
            'executable_sha256': self.route.get('executable_sha256'),
            'native_session_id': thread_id, 'thread_id': thread_id, 'turn_id': turn_id,
            'requested_model': self.route['model'], 'observed_model': thread['model'],
            'effort': self.route['effort'], 'read_only': partial.get('read_only'),
            'prompt_hash': prompt_hash, 'client_user_message_id': client_user_message_id,
        }
        for key in ('account_pool_id', 'owner_daemon_id', 'process_start_identity', 'daemon_socket',
                    'read_only', 'source_uri', 'command_id'):
            if partial.get(key) is not None:
                result[key] = partial[key]
        return result

    def _generic_cmd(self, action: str, packet: DispatchPacket | None = None, handle: Mapping[str, Any] | None = None) -> list[str]:
        if self.provider == "antigravity":
            from adapters.antigravity import build_command
            if action in {"start", "resume"}:
                prompt_file = str(self.route.get("prompt_file") or Path(packet.workspace) / f".prism-prompt-{packet.attempt_id}")
                if action == "resume":
                    return build_command(self.route["executable"], self.route["model"], self.route["effort"], packet.workspace, prompt_file, _id(handle['run_id'], 'run_id'))
                return build_command(self.route["executable"], self.route["model"], self.route["effort"], packet.workspace, prompt_file)
            # Lifecycle commands address the provider run.  A conversation id
            # is reusable-session metadata and must never replace that run id.
            native_id = _id(handle['run_id'], 'run_id')
            return [self.route["executable"], 'status' if action == 'observe' else action, native_id]
        if self.provider == "claude":
            if action == "start":
                command = [self.route["executable"], "--background",
                           "--model", self.route["model"], "--effort", self.route["effort"]]
                if packet is not None and packet.read_only:
                    command.extend(["--permission-mode", "default", "--tools", "Read,Glob,Grep,ToolSearch", "--allowedTools", "Read", "Glob", "Grep", "ToolSearch",
                                    "mcp__prism__prism_status", "mcp__prism__prism_descriptor",
                                    "mcp__prism__prism_catalog", "mcp__prism__prism_project",
                                    "mcp__prism__prism_context", "mcp__prism__prism_events",
                                    "mcp__prism__prism_source", "mcp__prism__prism_result",
                                    "mcp__prism__prism_action"])
                else:
                    command.extend(['--permission-mode', 'acceptEdits'])
                if packet is not None and packet.principal_file is not None:
                    command.extend(["--strict-mcp-config", "--mcp-config", json.dumps(self._scoped_mcp_config(packet.principal_file), separators=(",", ":"), ensure_ascii=False)])
                command.extend(['--', packet.prompt])
                return command
            native_id = _native_session_id(handle)
            if action == "resume":
                # Native --bg preserves saved options only without new flags;
                # passing --model/MCP/permissions silently requests a copy.
                return [self.route['executable'], '--background', '--resume', native_id, '--', packet.prompt]
            if action == "observe":
                return [self.route["executable"], "logs", native_id]
            if action == "cancel":
                return [self.route["executable"], "stop", native_id]
            if action == "result":
                return [self.route["executable"], "logs", native_id]
        if self.provider == "codex":
            from adapters.codex import build_command
            if action == "start":
                return build_command(self.route["executable"], self.route["model"], self.route["effort"], packet.workspace, "/dev/stdin")
            native_id = _native_session_id(handle)
            return build_command(self.route["executable"], self.route["model"], self.route["effort"], handle["workspace"], "/dev/stdin", native_id)
        raise ValueError("unsupported native provider")

    def _codex_messages(self, requests: list[tuple[str, Any]]) -> tuple[list[str], list[str]]:
        """Build one initialized JSON-RPC exchange from generated protocol methods."""
        payload: list[str] = []
        request_ids: list[str] = []
        init_id = str(uuid.uuid4())
        request_ids.append(init_id)
        payload.append(json.dumps({
            "jsonrpc": "2.0", "id": init_id, "method": "initialize",
            "params": {"clientInfo": {"name": "prism", "version": "0.0.1"}},
        }, separators=(",", ":")))
        # App Server requires the post-initialize notification before the next
        # request. It has no id and therefore is excluded from response matching.
        payload.append(json.dumps({"jsonrpc": "2.0", "method": "initialized"}, separators=(",", ":")))
        for method, params in requests:
            if method == "initialize":
                continue
            request_id = str(uuid.uuid4())
            request_ids.append(request_id)
            message: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
            if params is not None:
                message["params"] = dict(params) if isinstance(params, Mapping) else params
            payload.append(json.dumps(message, separators=(",", ":"), ensure_ascii=False))
        return payload, request_ids

    def _codex_rpc(self, requests: list[tuple[str, Any]], *, timeout: float = 30,
                   principal_file: str | None = None) -> tuple[list[dict[str, Any]], bool]:
        socket_path = self.route.get("daemon_socket") or self.route.get("sock")
        if not isinstance(socket_path, str) or not os.path.isabs(socket_path) or "\0" in socket_path:
            raise NativeProtocolError("Codex daemon socket is not configured from verified route evidence")
        argv = [self.route["executable"], "app-server", "proxy", "--sock", socket_path]
        if self.runner is subprocess.run:
            return self._codex_websocket_rpc(socket_path, requests, timeout=timeout)
        payload, request_ids = self._codex_messages(requests)
        events, malformed, _ = self._call(argv, input_text="\n".join(payload) + "\n", timeout=timeout,
                                           principal_file=principal_file)
        response_ids = {str(event["id"]) for event in events if "id" in event and event.get("id") is not None}
        if response_ids and not response_ids.issubset(set(request_ids)):
            return [], True
        return events, malformed

    def _codex_websocket_rpc(self, socket_path, requests, *, timeout):
        # The native control socket speaks WebSocket, not newline stdio.
        # Reuse the installed websockets implementation for framing/limits.
        try:
            from websockets.sync.client import unix_connect
        except ImportError as error:
            raise NativeProtocolError('service Python requires the installed websockets package') from error
        events = []
        deadline = time.monotonic() + timeout
        with unix_connect(socket_path, uri='ws://localhost/', open_timeout=timeout,
                          proxy=None, compression=None, close_timeout=1,
                          max_size=16 * 1024 * 1024) as connection:
            def request(method, params):
                request_id = str(uuid.uuid4())
                message = {'id': request_id, 'method': method}
                if params is not None:
                    message['params'] = params
                connection.send(json.dumps(message, ensure_ascii=False))
                while time.monotonic() < deadline:
                    value = json.loads(connection.recv(timeout=max(0.01, deadline - time.monotonic())))
                    if not isinstance(value, dict):
                        raise NativeProtocolError('invalid native RPC response')
                    if value.get('id') == request_id:
                        events.append(value)
                        if 'error' in value:
                            error = NativeProtocolError('Codex App Server protocol error: ' + str(value['error'].get('code')))
                            error.rpc_error = value['error']
                            raise error
                        return value.get('result', {})
                raise NativeProtocolError('Codex App Server RPC timed out')
            initialized = request('initialize', {'clientInfo': {'name': 'prism', 'version': '0.0.1'}})
            if initialized.get('codexHome') != self.route['profile']:
                raise NativeProtocolError('native Codex daemon profile mismatch')
            connection.send(json.dumps({'method': 'initialized'}))
            for method, params in requests:
                request(method, params)
        return events, False

    def _codex_stdio_rpc(self, requests: list[tuple[str, Any]], *, timeout: float = 30) -> tuple[list[dict[str, Any]], bool]:
        """Use the bridge-proven temporary stdio App Server for read-only probes."""
        argv = [self.route["executable"], "app-server", "--stdio"]
        if self.runner is subprocess.run:
            return self._codex_rpc_live(argv, requests, timeout=timeout)
        payload, request_ids = self._codex_messages(requests)
        events, malformed, _ = self._call(
            [self.route["executable"], "app-server", "--stdio"],
            input_text="\n".join(payload) + "\n", timeout=timeout,
        )
        response_ids = {str(event["id"]) for event in events if "id" in event and event.get("id") is not None}
        if response_ids and not response_ids.issubset(set(request_ids)):
            return [], True
        return events, malformed

    def _codex_rpc_live(self, argv: list[str], requests: list[tuple[str, Any]], *, timeout: float,
                        principal_file: str | None = None) -> tuple[list[dict[str, Any]], bool]:
        """Perform sequential App Server RPC on one client transport.

        The native daemon owns durable work. This short-lived process only
        proxies initialized requests and is closed after the requested read or
        turn admission, so it is not a second task supervisor.
        """
        env = self._env(principal_file)
        process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, env=env, bufsize=0)
        events: list[dict[str, Any]] = []
        started = time.monotonic()
        buffered = bytearray()

        def send(message: Mapping[str, Any]) -> None:
            if process.stdin is None:
                raise NativeProtocolError("Codex App Server stdin closed")
            process.stdin.write((json.dumps(dict(message), separators=(",", ":"), ensure_ascii=False) + "\n").encode())
            process.stdin.flush()

        def wait_for(request_id: str) -> None:
            if process.stdout is None:
                raise NativeProtocolError("Codex App Server stdout closed")
            while True:
                remaining = timeout - (time.monotonic() - started)
                if remaining <= 0:
                    raise NativeProtocolError("Codex App Server RPC timed out")
                if b'\n' not in buffered:
                    ready, _, _ = select.select([process.stdout], [], [], remaining)
                    if not ready:
                        raise NativeProtocolError("Codex App Server RPC timed out")
                    chunk = os.read(process.stdout.fileno(), 65536)
                    if not chunk:
                        raise NativeProtocolError("Codex App Server closed before the correlated response")
                    buffered.extend(chunk)
                    if len(buffered) > 16 * 1024 * 1024:
                        raise NativeProtocolError("Codex App Server response exceeds bound")
                    continue
                line, _, rest = buffered.partition(b'\n')
                buffered[:] = rest
                try:
                    value = json.loads(line)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    continue
                if not isinstance(value, dict):
                    continue
                events.append(value)
                if str(value.get("id")) == request_id:
                    if value.get("error"):
                        raise NativeProtocolError("Codex App Server returned a protocol error")
                    return

        try:
            init_id = str(uuid.uuid4())
            send({"jsonrpc": "2.0", "id": init_id, "method": "initialize",
                  "params": {"clientInfo": {"name": "prism", "version": "0.0.1"}}})
            wait_for(init_id)
            send({"jsonrpc": "2.0", "method": "initialized"})
            for method, params in requests:
                if method == "initialize":
                    continue
                request_id = str(uuid.uuid4())
                message: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
                if params is not None:
                    message["params"] = dict(params) if isinstance(params, Mapping) else params
                send(message)
                wait_for(request_id)
        finally:
            if process.stdin is not None:
                try:
                    process.stdin.close()
                except OSError:
                    pass
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                # This is the client proxy/temporary probe process only; the
                # shared daemon remains untouched.
                process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=2)
            if process.stdout is not None:
                process.stdout.close()
        return events, False

    def probe(self) -> dict[str, Any]:
        """Read version/capability/account state without starting a task."""
        executable = self.route["executable"]
        commands: list[list[str]]
        if self.provider == "codex":
            commands = [[executable, "--version"], [executable, "app-server", "--help"], [executable, "app-server", "daemon", "--help"], [executable, "app-server", "proxy", "--help"]]
        elif self.provider == "claude":
            bridge = self.route.get("bridge_executable")
            if isinstance(bridge, str) and os.path.isabs(bridge) and Path(bridge).is_file():
                commands = [[sys.executable, bridge, "doctor"], [sys.executable, bridge, "status"]]
            else:
                commands = [[executable, "--version"], [executable, "auth", "status", "--json"]]
        else:
            # The enhanced bridge exposes authentication_status through its
            # Python API, not as an agy-work subcommand.  Callers may inject
            # that exact bridge probe through ``probe_native`` below.
            bridge_python = str(Path.home() / 'Documents/Antigravity-Bridge/runtime/.venv/bin/python')
            code = ('import json; from codex_agy_bridge.cli import AntigravityCli; '
                    'print(json.dumps(AntigravityCli(timeout_seconds=30).authentication_status()))')
            commands = [[bridge_python, '-c', code]]
        events: list[dict[str, Any]] = []
        availability = "unknown"
        model_access = "unknown"
        available_models: list[str] = []
        for command in commands:
            try:
                got, malformed, _ = self._call(command, timeout=(30 if self.provider == "claude" else 10))
            except NativeProtocolError:
                continue
            if not malformed:
                events.extend(got)
                availability = "available"
        if self.provider == "codex":
            # Keep each request correlated to its own initialized stdio
            # exchange.  Some 0.155 server builds emit a rate-limit update
            # notification while a pipelined account/read is still pending.
            for request in (("account/read", {"refreshToken": False}),
                            ("account/rateLimits/read", None),
                            ("model/list", {"includeHidden": False, "limit": 100})):
                try:
                    rpc_events, rpc_malformed = self._codex_stdio_rpc([request], timeout=30)
                except NativeProtocolError:
                    rpc_events, rpc_malformed = [], True
                if not rpc_malformed:
                    events.extend(rpc_events)
                    availability = "available"
                if request[0] == "model/list":
                    catalog = next((event.get("result") for event in rpc_events
                                    if isinstance(event.get("result"), Mapping)
                                    and isinstance(event["result"].get("data"), list)), None)
                    if (not rpc_malformed and isinstance(catalog, Mapping)
                            and not catalog.get("nextCursor") and len(catalog["data"]) <= 100
                            and all(isinstance(item, Mapping) and isinstance(item.get("model"), str)
                                    and item["model"].strip() and len(item["model"]) <= 128
                                    for item in catalog["data"])):
                        available_models = list(dict.fromkeys(item["model"] for item in catalog["data"]))
                        model_access = ("listed" if self.route["model"] in available_models
                                        else "not_listed")
                    # A partial or unreadable catalog cannot authorize the requested model.
                    if model_access != "listed":
                        availability = "unavailable" if model_access == "not_listed" else "unknown"
        # Optional native health hook lets the exact installed bridge supply
        # account/rate-limit data without exposing command output.
        hook = self.route.get("probe_native")
        raw_usage: Any = None
        if callable(hook):
            value = hook()
            if isinstance(value, Mapping):
                raw_usage = dict(value)
                events.append(dict(value))
        account_id = _find_value(events, ("accountId", "account_id", "accountID"))
        identity_verified = False
        claude_verified = False
        claude_usage: dict[str, Any] | None = None
        for event in events:
            containers = [event]
            if isinstance(event.get("identity"), Mapping):
                containers.append(event["identity"])
            for container in containers:
                if container.get("loggedIn") is True and container.get("authMethod") == "claude.ai" and container.get("apiProvider") == "firstParty":
                    is_bridge = bool(self.route.get('bridge_executable'))
                    valid_profile = (not is_bridge or (event.get('config_dir') == self.route['profile'] and
                                     event.get('secure_dir') == self.route.get('secure_profile')))
                    claude_verified = claude_verified or valid_profile
                    identity_verified = claude_verified
                if "weekly_percent" in container or "weekly_percent_left" in container:
                    claude_usage = dict(container)
        ordinary = None
        for event in reversed(events):
            if isinstance(event.get("ordinaryUsageAllowed"), bool):
                ordinary = event["ordinaryUsageAllowed"]
                break
            result = event.get("result")
            if isinstance(result, Mapping) and isinstance(result.get("ordinaryUsageAllowed"), bool):
                ordinary = result["ordinaryUsageAllowed"]
                break
        windows = []
        for event in events:
            containers = [event]
            if isinstance(event.get("result"), Mapping):
                containers.append(event["result"])
            for container in containers:
                if "rateLimitsByLimitId" in container:
                    by_limit = container["rateLimitsByLimitId"]
                    if isinstance(by_limit, Mapping):
                        for limit_id, bucket in by_limit.items():
                            if isinstance(bucket, Mapping):
                                for kind in ("primary", "secondary"):
                                    if isinstance(bucket.get(kind), Mapping):
                                        windows.append({"limit_id": limit_id, "kind": kind, **dict(bucket[kind])})
                    continue
                candidate = container.get("windows") or container.get("rateLimits") or container.get("rate_limits")
                if isinstance(candidate, list):
                    windows.extend(item for item in candidate if isinstance(item, Mapping))
                elif isinstance(candidate, Mapping):
                    for kind in ("primary", "secondary"):
                        if isinstance(candidate.get(kind), Mapping):
                            windows.append({"kind": kind, **dict(candidate[kind])})
        if self.provider == "codex":
            account_type = None
            responses = [event.get("result") for event in events if isinstance(event.get("result"), Mapping)]
            rate_snapshot: dict[str, Any] = {}
            for response in responses:
                if isinstance(response, Mapping) and isinstance(response.get("account"), Mapping):
                    account_type = response["account"].get("type")
                if isinstance(response, Mapping) and ("rateLimits" in response or "rateLimitsByLimitId" in response):
                    rate_snapshot = dict(response)
            raw_usage = {**rate_snapshot, "source": "Codex account/rateLimits/read", "accountId": account_id,
                         "ordinaryUsageAllowed": ordinary, "windows": windows,
                         "account_type": account_type,
                         "responses": responses}
        identity_verified = bool(identity_verified or account_id or any(
            isinstance(event.get("result"), Mapping) and isinstance(event["result"].get("account"), Mapping)
            for event in events
        ))
        if self.provider == 'antigravity':
            identity_verified = any(event.get('status') == 'authenticated' for event in events)
            availability = 'available' if identity_verified else 'unknown'
        if self.provider == "claude":
            raw_usage = claude_usage
            identity_verified = claude_verified
        model_evidence = _observed_model(events)
        return {
            "provider": self.provider,
            "profile": self.route["profile"],
            "identity_verified": identity_verified,
            "availability": availability,
            "model_access": model_access if self.provider == "codex" else None,
            "available_models": available_models if self.provider == "codex" else [],
            "model_access_reason": ("model_not_in_account_catalog" if model_access == "not_listed"
                                    else "model_catalog_unavailable" if self.provider == "codex" and model_access == "unknown"
                                    else None),
            "identity": {"account_id": account_id, "source": "native" if account_id else ("profile" if identity_verified else None)},
            "raw_usage": raw_usage,
            "observed": {
                "executable": executable,
                "profile": self.route["profile"],
                "model": model_evidence,
                "requested_model": self.route["model"],
                "effort": None,
                "requested_effort": self.route["effort"],
                "version": self.route.get("version") or self.route.get("observed_version"),
            },
            "capabilities": list(self.route.get("capabilities", ())),
            "checked_at": time.time(),
        }

    def _start_codex(self, packet: DispatchPacket, *, existing: Mapping[str, Any] | None = None) -> dict[str, Any]:
        if packet.principal_file is not None:
            try:
                if self._scoped_mcp_config(packet.principal_file) is None:
                    return self._receipt("needs_reconcile", None, [{"reason": "per-thread scoped MCP config is unverified"}])
            except (TypeError, ValueError):
                return self._receipt("needs_reconcile", None, [{"reason": "per-thread scoped MCP config is invalid"}])
        if existing is not None and self.route.get("owner_daemon_id") is not None and existing.get("owner_daemon_id") != self.route.get("owner_daemon_id"):
            return self._receipt("needs_reconcile", None, [{"reason": "Codex daemon ownership changed"}], observed=True)
        daemon_cmd = [self.route["executable"], "app-server", "daemon", "start"]
        daemon_events, daemon_malformed, daemon_response = self._call(daemon_cmd, timeout=30)
        _, _, daemon_returncode = _response_text(daemon_response)
        if daemon_returncode not in (None, 0):
            return self._receipt("needs_reconcile", None, [{"reason": "Codex daemon start failed"}])
        if not (self.route.get('daemon_socket') or self.route.get('sock')):
            reported = _find_value(daemon_events, ('socketPath',))
            if isinstance(reported, str):
                path = Path(reported)
                profile = Path(self.route['profile']).resolve()
                if (path.is_absolute() and not path.is_symlink() and path.is_socket() and
                        path.resolve().is_relative_to(profile) and path.stat().st_uid == os.getuid() and
                        stat.S_IMODE(path.stat().st_mode) == 0o600):
                    self.route['daemon_socket'] = reported
        if daemon_malformed and not (self.route.get("daemon_socket") or self.route.get("sock")):
            return self._receipt("needs_reconcile", None, [{"reason": "Codex daemon ownership receipt is unreadable"}])
        # The socket is an explicit route fact. Do not infer a path from human
        # daemon output or invent one from a profile directory.
        if not (self.route.get("daemon_socket") or self.route.get("sock")):
            return self._receipt("needs_reconcile", None, [{"reason": "Codex daemon socket is not configured"}])
        requests = []
        scoped_config = self._scoped_mcp_config(packet.principal_file) if packet.principal_file is not None else None
        self._journal(packet, 'thread_request', existing)
        if existing is None:
            params: dict[str, Any] = {"cwd": packet.workspace, "model": self.route["model"], "modelProvider": "openai",
                                      "allowProviderModelFallback": False, "approvalPolicy": "never", "ephemeral": False}
            params['sandbox'] = 'read-only' if packet.read_only else 'workspace-write'
            if scoped_config is not None:
                params["config"] = scoped_config
            requests.append(("thread/start", params))
            thread_id = None
        else:
            thread_id = _id(existing.get("thread_id"), "thread_id")
            params = {"threadId": thread_id, "cwd": packet.workspace, "model": self.route["model"],
                      "modelProvider": "openai", "approvalPolicy": "never"}
            params['sandbox'] = 'read-only' if packet.read_only else 'workspace-write'
            if scoped_config is not None:
                params["config"] = scoped_config
            requests.append(("thread/resume", params))
        events, malformed = self._codex_rpc(requests, principal_file=packet.principal_file)
        observed_thread = _protocol_id(events, "threadId") or _protocol_id(events, "thread_id")
        if malformed or observed_thread is None or (thread_id is not None and observed_thread != thread_id):
            return self._receipt("needs_reconcile", None if existing is not None else existing, events)
        thread_id = observed_thread
        pending_handle = {'runtime': 'codex', 'profile': self.route['profile'], 'workspace': packet.workspace,
                          'route_id': self.route.get('id'), 'executable': self.route['executable'],
                          'adapter_version': self.route.get('observed_version') or self.route.get('version'),
                          'executable_sha256': self.route.get('executable_sha256'),
                          'native_session_id': thread_id, 'thread_id': thread_id,
                          'requested_model': self.route['model'], 'effort': self.route['effort'],
                          'read_only': packet.read_only, 'command_id': packet.command_id,
                          'prompt_hash': hashlib.sha256(packet.prompt.encode('utf-8')).hexdigest()}
        if existing is not None:
            pending_handle['resume_previous_thread_id'] = existing.get('thread_id')
        self._journal(packet, 'thread_observed', pending_handle)
        identity = next((e['result'] for e in reversed(events) if isinstance(e.get('result'), dict) and 'thread' in e['result']), {})
        if identity.get('model') != self.route['model'] or identity.get('modelProvider') != 'openai':
            return self._receipt('needs_reconcile', None if existing is not None else existing, [{'reason': 'native model/provider identity mismatch'}])
        requests = []
        requests.append(("turn/start", {"threadId": thread_id, "cwd": packet.workspace,
                                         "model": self.route["model"], "effort": self.route["effort"],
                                         "clientUserMessageId": packet.command_id,
                                         'sandboxPolicy': ({'type': 'readOnly', 'networkAccess': False} if packet.read_only else
                                                           {'type': 'workspaceWrite', 'writableRoots': [packet.workspace], 'networkAccess': bool(self.route.get('allow_network', False)),
                                                            'excludeTmpdirEnvVar': False, 'excludeSlashTmp': False}),
                                         "input": [{"type": "text", "text": packet.prompt}]}))
        self._journal(packet, 'turn_request', pending_handle)
        events, malformed = self._codex_rpc(requests, principal_file=packet.principal_file)
        if malformed:
            return self._receipt("needs_reconcile", None, events)
        observed_thread = _find_value(events, ("threadId", "thread_id")) or thread_id
        if observed_thread != thread_id:
            return self._receipt("needs_reconcile", None, events)
        turn_id = _protocol_id(events, "turnId") or _protocol_id(events, "turn_id")
        if turn_id is None:
            return self._receipt("needs_reconcile", None, events)
        if existing is not None and not resume_identity_changed("codex", existing, {"turn_id": turn_id}):
            return self._receipt("needs_reconcile", None, [{"reason": "resumed Codex receipt reused the prior turn ID"}], observed=True)
        observed_model = _observed_model(events)
        if observed_model and observed_model != self.route["model"]:
            return self._receipt("needs_reconcile", {"runtime": "codex", "profile": self.route["profile"], "workspace": packet.workspace,
                                                       "route_id": self.route.get("id"), "native_session_id": thread_id,
                                                       "thread_id": thread_id, "turn_id": turn_id,
                                                       "requested_model": self.route["model"], "observed_model": observed_model}, events, observed=True)
        handle = {"runtime": "codex", "profile": self.route["profile"], "workspace": packet.workspace,
                  "route_id": self.route.get("id"), "executable": self.route["executable"],
                  "adapter_version": self.route.get("observed_version") or self.route.get("version"),
                  "executable_sha256": self.route.get("executable_sha256"),
                  "native_session_id": thread_id, "thread_id": thread_id, "turn_id": turn_id,
                  "requested_model": self.route["model"], "observed_model": identity['model'], "effort": self.route["effort"]}
        if self.route.get('account_pool_id'):
            handle['account_pool_id'] = self.route['account_pool_id']
        owner = _find_value(daemon_events, ("owner_daemon_id", "daemon_id"))
        expected_owner = self.route.get("owner_daemon_id")
        if expected_owner is not None and owner is not None and owner != expected_owner:
            return self._receipt("needs_reconcile", handle, daemon_events, observed=True)
        if owner:
            handle["owner_daemon_id"] = owner
        process_identity = _find_value(daemon_events, ("process_start_identity", "process_identity"))
        if process_identity:
            handle["process_start_identity"] = process_identity
        self._journal(packet, 'turn_observed', handle)
        return self._receipt("running", handle, events, observed=True)

    def _start_generic(self, packet: DispatchPacket, *, existing: Mapping[str, Any] | None = None) -> dict[str, Any]:
        action = "resume" if existing else "start"
        if packet.principal_file is not None:
            try:
                if self._scoped_mcp_config(packet.principal_file) is None:
                    return self._receipt("needs_reconcile", None, [{"reason": "per-run scoped MCP config is unverified"}])
            except (TypeError, ValueError):
                return self._receipt("needs_reconcile", None, [{"reason": "per-run scoped MCP config is invalid"}])
        if self.provider == "antigravity":
            self.route['env'] = {**self.route.get('env', {}),
                                 'AGY_BRIDGE_FILE_EDIT_MODE': 'plan' if packet.read_only else 'accept-edits'}
            prompt_root = Path(self.route.get("state_dir") or packet.workspace) / ".prism-prompts"
            if prompt_root.is_symlink() or os.path.islink(str(prompt_root)):
                return self._receipt("needs_reconcile", None, [{"reason": "prompt directory is a symlink"}])
            prompt_root.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(prompt_root, 0o700)
            prompt_path = prompt_root / f"{packet.attempt_id}{'-resume' if existing else ''}"
            if prompt_path.exists() or prompt_path.is_symlink():
                return self._receipt("needs_reconcile", None, [{"reason": "prompt path already exists"}])
            fd = os.open(str(prompt_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    stream.write(packet.prompt)
            except Exception:
                try:
                    prompt_path.unlink()
                except OSError:
                    pass
                raise
            self.route["prompt_file"] = str(prompt_path)
        cmd = self._generic_cmd(action, packet, existing)
        events, malformed, response = self._call(cmd, input_text=None, timeout=60,
                                                 principal_file=packet.principal_file, cwd=packet.workspace)
        if self.provider == 'claude':
            from adapters.claude import parse_background_receipt, read_native_turn
            stdout, _, returncode = _response_text(response)
            if returncode != 0:
                return self._receipt('needs_reconcile', None, [{'reason': 'native background launch failed without a verified receipt'}])
            census = self._claude_census(packet.workspace)
            receipt = parse_background_receipt(stdout, census, packet.workspace)
            if not receipt.get('session_id'):
                return self._receipt('needs_reconcile', None, [receipt])
            handle = {'runtime': 'claude', 'profile': self.route['profile'], 'workspace': packet.workspace,
                      'native_session_id': receipt['session_id'], 'route_id': self.route.get('id'),
                      'run_id': receipt['short_id'],
                      'executable': self.route['executable'],
                      'adapter_version': self.route.get('observed_version') or self.route.get('version'),
                      'executable_sha256': self.route.get('executable_sha256'),
                      'requested_model': self.route['model'], 'effort': self.route['effort'],
                      'read_only': packet.read_only,
                      'process_start_identity': receipt['process_start_identity']}
            proof = read_native_turn(self.route['profile'], handle)
            if proof.get('native_user_id'):
                handle['execution_id'] = proof['native_user_id']
            self._journal(packet, 'background_observed', handle)
            if existing and not resume_identity_changed('claude', existing, handle):
                return self._receipt('needs_reconcile', None, [{'reason': 'resumed Claude receipt reused the prior execution identity'}], observed=True)
            return self._read_claude(handle, census=census)
        if malformed:
            return self._receipt("needs_reconcile", None, events)
        status = _status(events)
        if self.provider == "antigravity":
            native_id = _find_value(events, ("run_id", "runId", "execution_id", "executionId", "id"))
        else:
            native_id = _find_value(events, ("session_id", "sessionId", "run_id", "execution_id", "id"))
        if native_id is None:
            return self._receipt("needs_reconcile", None, events)
        if existing is not None and self.provider == 'antigravity' and not resume_identity_changed('antigravity', existing, {'run_id': native_id}):
            return self._receipt("needs_reconcile", None, [{"reason": "resumed Antigravity receipt reused the prior run ID"}], observed=True)
        if existing is not None and self.provider != 'antigravity' and native_id != _native_session_id(existing):
            return self._receipt("needs_reconcile", None, events)
        observed_model = _observed_model(events)
        if observed_model and observed_model != self.route["model"]:
            status = "needs_reconcile"
        handle = {"runtime": self.provider, "profile": self.route["profile"], "workspace": packet.workspace,
                  "route_id": self.route.get("id"), "executable": self.route["executable"],
                  "adapter_version": self.route.get("observed_version") or self.route.get("version"),
                  "executable_sha256": self.route.get("executable_sha256"),
                  "requested_model": self.route["model"], "effort": self.route["effort"]}
        if self.provider == "codex":
            handle["native_session_id"] = native_id
            handle.update(thread_id=native_id)
        elif self.provider == "antigravity":
            handle["run_id"] = native_id
            conversation = _find_value(events, ('conversation_id',))
            if conversation:
                handle['native_session_id'] = conversation
                handle['conversation_id'] = conversation
                handle['source_uri'] = f'antigravity://conversations/{conversation}'
            else:
                handle['conversation_pending'] = True
        if observed_model:
            handle["observed_model"] = observed_model
        process_identity = _find_value(events, ("process_start_identity", "process_identity", "pid"))
        if process_identity:
            handle["process_start_identity"] = process_identity
        return self._receipt("running" if status in {"unknown", "running", "started", "queued", "in_progress", "pending"} else status,
                             handle, events, observed=True)

    def start(self, packet: Mapping[str, Any] | DispatchPacket) -> dict[str, Any]:
        packet = DispatchPacket.from_value(packet)
        self._ensure_ready()
        if self.provider == "codex" and self.route.get("native_mode", "app-server") == "app-server":
            try:
                return self._start_codex(packet)
            except Exception as error:
                self._journal(packet, 'unknown', error=error)
                raise
        return self._start_generic(packet)

    def _read_codex_turn(self, handle):
        events, malformed = self._codex_rpc([('thread/read', {'threadId': handle['thread_id'], 'includeTurns': True})])
        thread = next((e.get('result', {}).get('thread') for e in reversed(events)
                       if isinstance(e.get('result'), dict) and isinstance(e['result'].get('thread'), dict)), None)
        if (malformed or thread is None or thread.get('id') != handle['thread_id'] or
                thread.get('cwd') != handle['workspace'] or thread.get('modelProvider') != 'openai' or
                thread.get('model') != self.route['model']):
            return self._receipt('needs_reconcile', handle, [{'reason': 'native thread scope or model mismatch'}], observed=True)
        turn = next((t for t in thread.get('turns', []) if t.get('id') == handle.get('turn_id')), None)
        if turn is None:
            return self._receipt('needs_reconcile', handle, [{'reason': 'exact native turn unavailable'}], observed=True)
        state = {'completed': 'awaiting_review', 'inProgress': 'running', 'interrupted': 'cancelled',
                 'failed': 'failed'}.get(turn.get('status'), 'needs_reconcile')
        replies = [i for i in turn.get('items', []) if i.get('type') == 'agentMessage' and isinstance(i.get('text'), str)]
        messages = [i['text'] for i in replies if i.get('phase') == 'final_answer'] or [i['text'] for i in replies[-1:]]
        output = '\n'.join(messages)[-65536:]
        result = {'state': state, 'output': output, 'turn_id': turn['id'], 'actual_model': thread['model']}
        return self._receipt(state, {**handle, 'observed_model': thread['model']}, [result], observed=True)

    def _claude_census(self, workspace):
        events, malformed, response = self._call([self.route['executable'], 'agents', '--json', '--all', '--cwd', workspace], cwd=workspace)
        stdout, _, returncode = _response_text(response)
        if returncode != 0:
            raise NativeProtocolError('native Claude census failed')
        try:
            records = json.loads(stdout)
        except (ValueError, TypeError) as error:
            raise NativeProtocolError('native Claude census is not JSON') from error
        if not isinstance(records, list):
            raise NativeProtocolError('native Claude census is not a list')
        return records

    def _read_claude(self, handle, census=None):
        from adapters.claude import census_match, classify_census_state, read_native_turn
        records = self._claude_census(handle['workspace']) if census is None else census
        row = next((r for r in records if r.get('sessionId') == handle['native_session_id'] and r.get('cwd') == handle['workspace']), None)
        stopped = row is not None and row.get('pid') is None and classify_census_state(row) in {'done', 'stopped'}
        if not census_match(handle, records) and not stopped:
            return self._receipt('needs_reconcile', handle, [{'reason': 'native Claude process identity changed'}], observed=True)
        proof = read_native_turn(self.route['profile'], handle)
        if proof.get('completed'):
            if proof.get('model_observed') != self.route['model']:
                return self._receipt('needs_reconcile', handle, [{'reason': 'native Claude model mismatch'}], observed=True)
            return self._receipt('awaiting_review', {**handle, 'observed_model': proof['model_observed']},
                                 [{'output': proof['final_output'], 'state': 'awaiting_review'}], observed=True)
        if stopped:
            return self._receipt('cancelled', handle, [proof], observed=True)
        state = classify_census_state(row)
        return self._receipt('cancelled' if state == 'stopped' else 'running' if state in {'active', 'idle'} else 'needs_reconcile',
                             handle, [proof], observed=True)

    def _read_agy(self, handle, action='observe'):
        events, malformed, response = self._call(self._generic_cmd(action, handle=handle), cwd=handle['workspace'])
        record = next((e for e in events if e.get('run_id') == handle['run_id']), None)
        if malformed or _response_text(response)[2] != 0 or record is None:
            return self._receipt('needs_reconcile', handle, [{'reason': 'exact Antigravity run evidence unavailable'}], observed=True)
        conversation = record.get('conversation_id')
        if conversation is not None:
            if not isinstance(conversation, str) or not conversation.strip():
                return self._receipt('needs_reconcile', handle, [{'reason': 'invalid Antigravity conversation identity'}], observed=True)
            saved = handle.get('native_session_id')
            if saved is not None and saved != conversation:
                return self._receipt('needs_reconcile', handle, [{'reason': 'Antigravity conversation identity changed'}], observed=True)
            handle = {**handle, 'native_session_id': conversation, 'conversation_id': conversation,
                      'source_uri': f'antigravity://conversations/{conversation}'}
            handle.pop('conversation_pending', None)
        elif 'native_session_id' not in handle:
            handle = {**handle, 'conversation_pending': True}
        state = {'completed': 'awaiting_review', 'running': 'running', 'queued': 'running',
                 'failed': 'failed', 'canceled': 'cancelled', 'cancelled': 'cancelled',
                 'waiting_on_approval': 'waiting_on_approval'}.get(record.get('status'), 'needs_reconcile')
        if state == 'running' and record.get('attention_required') is True:
            state = 'waiting_on_approval'
        value = record.get('result')
        output = value.get('preview') if isinstance(value, dict) else value
        if isinstance(output, str):
            return self._receipt(state, handle, [{'output': output[:65536], 'state': state}], observed=True)
        return self._receipt(state, handle, [{'state': state, 'conversation_id': record.get('conversation_id')}], observed=True)

    def observe(self, handle: Mapping[str, Any]) -> dict[str, Any]:
        handle = _handle_valid(handle)
        if handle["runtime"] != self.provider:
            raise ValueError("handle runtime does not match route")
        if self.provider == 'claude':
            return self._read_claude(handle)
        if self.provider == 'antigravity':
            return self._read_agy(handle)
        if self.provider == "codex" and self.route.get("native_mode", "app-server") == "app-server":
            expected_owner = self.route.get("owner_daemon_id")
            if expected_owner is not None and handle.get("owner_daemon_id") != expected_owner:
                return self._receipt("needs_reconcile", handle, [{"reason": "Codex daemon ownership changed"}], observed=True)
            return self._read_codex_turn(handle)
        else:
            cmd = self._generic_cmd("observe", handle=handle)
            events, malformed, _ = self._call(cmd, timeout=30, cwd=handle["workspace"])
        if malformed:
            return self._receipt("needs_reconcile", handle, events, observed=True)
        observed_model = _observed_model(events)
        if observed_model and observed_model != self.route["model"]:
            return self._receipt("needs_reconcile", {**handle, "observed_model": observed_model}, events, observed=True)
        return self._receipt(_status(events), handle, events, observed=True)

    def _verified_resume(self, previous, packet, receipt):
        if receipt.get('external_effect') is False:
            return receipt
        fresh = receipt.get('handle')
        if not isinstance(fresh, dict) or not resume_identity_changed(self.provider, previous, fresh):
            self._journal(packet, 'resume_identity_unverified', fresh)
            return self._receipt('needs_reconcile', None, [{'reason': 'same session and new native execution were not verified'}])
        return receipt

    def resume(self, handle: Mapping[str, Any], packet: Mapping[str, Any] | DispatchPacket) -> dict[str, Any]:
        handle = _handle_valid(handle)
        packet = DispatchPacket.from_value(packet)
        if packet.workspace != handle["workspace"]:
            raise ValueError("resume workspace mismatch")
        self._ensure_ready()
        if self.provider == "codex" and self.route.get("native_mode", "app-server") == "app-server":
            try:
                return self._verified_resume(handle, packet, self._start_codex(packet, existing=handle))
            except Exception as error:
                self._journal(packet, 'unknown', error=error)
                raise
        # Claude's native background resume can clone an active session.  Read
        # the exact active-session census first and verify the resulting ID.
        if self.provider == "claude":
            from adapters.claude import census_match, classify_census_state, read_native_turn, resume_policy
            if (handle.get('requested_model') != self.route['model'] or handle.get('effort') != self.route['effort'] or
                    handle.get('read_only') is not packet.read_only):
                return self._pre_effect_rejection('exact Claude resume requires unchanged saved model and permissions')
            census = self._claude_census(packet.workspace)
            row = next((r for r in census if r.get('sessionId') == handle['native_session_id'] and r.get('cwd') == packet.workspace), None)
            if row is None:
                return self._pre_effect_rejection('exact Claude session census is missing')
            state = classify_census_state(row)
            if state not in {'done', 'idle', 'stopped'}:
                return self._pre_effect_rejection('active or unknown Claude session cannot resume')
            latest_handle = {key: value for key, value in handle.items() if key != 'execution_id'}
            latest_turn = read_native_turn(self.route['profile'], latest_handle)
            policy = resume_policy(handle, census, latest_turn=latest_turn)
            if not policy['allowed']:
                return self._pre_effect_rejection(policy['reason'])
            if row.get('pid') is not None:
                if not census_match(handle, census):
                    return self._pre_effect_rejection('Claude process identity changed before exact stop')
                _, _, response = self._call([self.route['executable'], 'stop', _id(row['id'], 'native job id')], cwd=packet.workspace)
                after = self._claude_census(packet.workspace)
                if _response_text(response)[2] != 0 or any(r.get('sessionId') == handle['native_session_id'] and r.get('pid') for r in after):
                    return self._pre_effect_rejection('Claude stop before resume is unverified')
            return self._verified_resume(handle, packet, self._start_generic(packet, existing=handle))
        return self._verified_resume(handle, packet, self._start_generic(packet, existing=handle))

    def cancel(self, handle: Mapping[str, Any]) -> dict[str, Any]:
        handle = _handle_valid(handle, action="cancel")
        if handle["runtime"] != self.provider:
            raise ValueError("handle runtime does not match route")
        if self.provider == 'claude':
            from adapters.claude import census_match
            census = self._claude_census(handle['workspace'])
            before = self._read_claude(handle, census)
            if before['state'] in {'awaiting_review', 'cancelled'}:
                return before
            if not census_match(handle, census):
                return before
            row = next(r for r in census if r.get('sessionId') == handle['native_session_id'])
            _, _, response = self._call([self.route['executable'], 'stop', _id(row['id'], 'native job id')], cwd=handle['workspace'])
            if _response_text(response)[2] != 0:
                return self._receipt('needs_reconcile', handle, [{'reason': 'native Claude stop was rejected'}])
            return self._read_claude(handle)
        if self.provider == "codex" and self.route.get("native_mode", "app-server") == "app-server":
            expected_owner = self.route.get("owner_daemon_id")
            if expected_owner is not None and handle.get("owner_daemon_id") != expected_owner:
                return self._receipt("needs_reconcile", handle, [{"reason": "Codex daemon ownership changed"}], observed=True)
            events, malformed = self._codex_rpc([
                ("turn/interrupt", {"threadId": handle["thread_id"], "turnId": handle["turn_id"]}),
            ])
            return self._read_codex_turn(handle)
        elif self.provider == "claude" and self.route.get("verify_process_identity", True):
            census_cmd = [self.route["executable"], "agents", "--json", "--all", "--cwd", handle["workspace"]]
            census, census_malformed, _ = self._call(census_cmd, timeout=30)
            if census_malformed:
                return self._receipt("needs_reconcile", handle, census, observed=True)
            # If the native census reports this session, require the same
            # process-start identity before issuing the exact session stop.
            identity = _find_value(census, ("process_start_identity", "process_identity", "pid"))
            if identity is not None and identity != str(handle["process_start_identity"]):
                return self._receipt("needs_reconcile", handle, census, observed=True)
            cmd = self._generic_cmd("cancel", handle=handle)
            events, malformed, _ = self._call(cmd, timeout=30, cwd=handle["workspace"])
        else:
            cmd = self._generic_cmd("cancel", handle=handle)
            events, malformed, _ = self._call(cmd, timeout=30, cwd=handle["workspace"])
        if malformed:
            if self.provider == "claude":
                _, _, returncode = _response_text(_)
                if returncode == 0:
                    events = [{"session_id": _native_session_id(handle), "status": "cancelled"}]
                    malformed = False
            if malformed:
                return self._receipt("needs_reconcile", handle, events, observed=True)
        returned = (_protocol_id(events, "threadId") or _protocol_id(events, "thread_id")) if self.provider == "codex" else _find_value(events, ("session_id", "sessionId", "run_id", "id"))
        if returned and returned != _native_session_id(handle):
            return self._receipt("needs_reconcile", handle, events, observed=True)
        state = _status(events)
        return self._receipt("cancelled" if state in {"unknown", "cancelled", "canceled", "interrupted", "completed"} else "needs_reconcile", handle, events, observed=True)

    def result(self, handle: Mapping[str, Any]) -> dict[str, Any]:
        handle = _handle_valid(handle)
        if handle["runtime"] != self.provider:
            raise ValueError("handle runtime does not match route")
        if self.provider == 'claude':
            return self._read_claude(handle)
        if self.provider == 'antigravity':
            return self._read_agy(handle, 'result')
        if self.provider == "codex" and self.route.get("native_mode", "app-server") == "app-server":
            expected_owner = self.route.get("owner_daemon_id")
            if expected_owner is not None and handle.get("owner_daemon_id") != expected_owner:
                return self._receipt("needs_reconcile", handle, [{"reason": "Codex daemon ownership changed"}], observed=True)
            return self._read_codex_turn(handle)
        else:
            cmd = self._generic_cmd("result", handle=handle)
            events, malformed, _ = self._call(cmd, timeout=30, cwd=handle["workspace"])
        if malformed:
            return self._receipt("needs_reconcile", handle, events, observed=True)
        observed_model = _observed_model(events)
        if observed_model and observed_model != self.route["model"]:
            return self._receipt("needs_reconcile", {**handle, "observed_model": observed_model}, events, observed=True)
        state = _status(events)
        if state in {"completed", "success", "awaiting_review"} and _safe_output(events) is not None:
            state = "awaiting_review"
        elif state == "unknown":
            state = "needs_reconcile"
        return self._receipt(state, handle, events, observed=True)


def lifecycle_command(runtime: str, action: str, run_id: str, workspace: str) -> list[str]:
    """Return exact-ID legacy argv for existing callers."""
    run_id = _id(run_id, "run_id")
    workspace = _workspace(workspace)
    if runtime == "antigravity":
        if action not in {"status", "result", "wait", "agents", "cancel"}:
            raise ValueError("unsupported Antigravity lifecycle action")
        if not AGY_WORK.is_file():
            raise FileNotFoundError(AGY_WORK)
        return [str(AGY_WORK), action, run_id]
    if runtime == "codex-companion":
        if action not in {"status", "result", "cancel"}:
            raise ValueError("unsupported Codex companion lifecycle action")
        if CODEX_COMPANION is None or not CODEX_COMPANION.is_file():
            raise FileNotFoundError(CODEX_COMPANION)
        return ["node", str(CODEX_COMPANION), action, run_id, "--json", "--cwd", workspace]
    raise ValueError("runtime has no verified shared lifecycle integration")


__all__ = [
    "DispatchPacket", "NativeAuthError", "NativeProtocolError", "NativeQuotaError",
    "NativeRuntime", "NativeSessionStore", "lifecycle_command", "resume_identity_changed",
]
