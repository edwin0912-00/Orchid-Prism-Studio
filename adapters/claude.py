"""Claude provider adapter for Orchid-1."""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime
from pathlib import Path
import stat
from typing import Any, Mapping

ALLOWED_EFFORTS = {"low", "medium", "high", "xhigh", "max"}
FORBIDDEN_CHARS = ("\0", "\n", "\r")

AUTH_SUBSTRINGS = (
    "authentication_error",
    "invalid_api_key",
    "invalid api key",
    "api key invalid",
    "missing api key",
    "401 unauthorized",
    "login required",
    "authentication required",
    "not authenticated",
    "not logged in",
    "please run /login",
    "please run `claude login`",
    "run 'claude login'",
    "run `claude login`",
    "claude login",
    "oauth_error",
    "invalid authentication",
)

QUOTA_SUBSTRINGS = (
    "rate_limit_error",
    "rate limit exceeded",
    "rate_limit_exceeded",
    "rate limit reached",
    "quota exceeded",
    "quota_exceeded",
    "exceeded your quota",
    "credit balance too low",
    "credit balance is too low",
    "insufficient credits",
    "insufficient credit",
    "429 too many requests",
    "too many requests",
)


def _validate_safe_string(val: Any, name: str) -> None:
    if not isinstance(val, str):
        raise ValueError(f"{name} must be a string")
    if any(c in val for c in FORBIDDEN_CHARS):
        raise ValueError(f"{name} contains forbidden character (NUL or newline)")


def build_command(
    executable: str,
    model: str,
    effort: str,
    workspace: str,
    prompt_file: str,
    session_id: str | None = None,
) -> list[str]:
    """Build Claude CLI command line arguments."""
    _validate_safe_string(executable, "executable")
    if not executable.strip():
        raise ValueError("executable must be a non-empty string")

    _validate_safe_string(model, "model")
    if not model.strip():
        raise ValueError("model must be a non-empty string")

    _validate_safe_string(workspace, "workspace")
    if not os.path.isabs(workspace):
        raise ValueError("workspace must be an absolute path")

    _validate_safe_string(prompt_file, "prompt_file")
    if not os.path.isabs(prompt_file):
        raise ValueError("prompt_file must be an absolute path")

    if not isinstance(effort, str) or effort not in ALLOWED_EFFORTS:
        raise ValueError(f"unsupported effort: {effort!r}; allowed: {sorted(ALLOWED_EFFORTS)}")

    if session_id is not None:
        _validate_safe_string(session_id, "session_id")
        stripped_sid = session_id.strip()
        if not stripped_sid:
            raise ValueError("session_id must be a non-empty string when provided")
        if session_id.startswith("-") or stripped_sid.startswith("-"):
            raise ValueError("session_id cannot begin with '-'")

    cmd = [
        executable,
        "--print",
        "--output-format",
        "stream-json",
        "--verbose",
        "--model",
        model,
        "--effort",
        effort,
    ]
    if session_id is not None:
        cmd.extend(["--resume", session_id])
    return cmd


def _check_auth_text(text: str) -> bool:
    if not text:
        return False
    lower = text.lower()
    if any(sub in lower for sub in AUTH_SUBSTRINGS):
        return True
    if re.search(r"\b(?:http|status|code|error)?\s*401\s*(?:unauthorized|auth)", lower):
        return True
    if re.search(r"\b(?:http|status|code)\s*:?\s*401\b", lower):
        return True
    if re.search(r"\banthropic_api_key\b.*(?:not set|missing|invalid|required)", lower):
        return True
    return False


def _check_quota_text(text: str) -> bool:
    if not text:
        return False
    lower = text.lower()
    if any(sub in lower for sub in QUOTA_SUBSTRINGS):
        return True
    if re.search(r"\b(?:http|status|code|error)?\s*429\s*(?:too many requests|rate limit)", lower):
        return True
    if re.search(r"\b(?:http|status|code)\s*:?\s*429\b", lower):
        return True
    if re.search(r"\b529\b.*overloaded", lower):
        return True
    return False


def _parse_stdout(stdout: str) -> tuple[list[dict[str, Any]], bool]:
    """Parse stripped stdout as single JSON doc or strict line-by-line JSONL.
    
    Returns (events, is_malformed).
    If stdout is empty/whitespace, returns ([], False).
    If any non-empty line fails to parse as a JSON dict, or contains non-JSON
    text wrapping JSON, is_malformed will be True.
    """
    stripped = stdout.strip() if stdout else ""
    if not stripped:
        return [], False

    # 1. Attempt to parse stripped stdout as a single JSON document (dict or list of dicts).
    try:
        data = json.loads(stripped)
        if isinstance(data, dict):
            return [data], False
        if isinstance(data, list):
            if all(isinstance(item, dict) for item in data):
                return list(data), False
            return [], True
        return [], True
    except json.JSONDecodeError:
        pass

    # 2. Strict line-by-line JSONL parsing.
    events: list[dict[str, Any]] = []
    lines = [line.strip() for line in stripped.splitlines()]
    non_empty_lines = [line for line in lines if line]
    if not non_empty_lines:
        return [], True

    for line in non_empty_lines:
        try:
            item = json.loads(line)
            if isinstance(item, dict):
                events.append(item)
            else:
                return events, True
        except json.JSONDecodeError:
            return events, True

    return events, False


def classify_result(
    returncode: int | None,
    stdout: str,
    stderr: str,
    timed_out: bool = False,
) -> dict[str, Any]:
    """Classify execution results into Orchid-1 standard states."""
    events, is_malformed = _parse_stdout(stdout)

    session_id: str | None = None
    model_observed: str | None = None

    for event in events:
        sid = event.get("session_id") or event.get("sessionId")
        if not sid and isinstance(event.get("data"), dict):
            sid = event["data"].get("session_id") or event["data"].get("sessionId")
        if isinstance(sid, str) and sid.strip():
            session_id = sid.strip()

        m = event.get("model")
        if not m and isinstance(event.get("message"), dict):
            m = event["message"].get("model")
        if not m and isinstance(event.get("data"), dict):
            m = event["data"].get("model")
            if not m and isinstance(event["data"].get("message"), dict):
                m = event["data"]["message"].get("model")
        if isinstance(m, str) and m.strip():
            model_observed = m.strip()

    # 1. Process timeout takes highest precedence
    if timed_out:
        return {
            "state": "needs_reconcile",
            "session_id": session_id,
            "model_observed": model_observed,
            "reason": "process timed out",
        }

    # Normalize only explicit terminal errors; never scan ordinary report prose.
    for event in events:
        error = event.get("error")
        if (event.get("type") == "error" and isinstance(error, dict)
                and (error.get("type") == "overloaded_error" or str(error.get("code")) == "529")):
            return {"state": "failed", "session_id": session_id,
                    "model_observed": model_observed, "reason": "provider temporarily overloaded"}
        if event.get("type") == "result" and event.get("is_error") is True:
            errors = event.get("errors", [])
            if isinstance(errors, list):
                for message in errors:
                    if not isinstance(message, str):
                        continue
                    state = "auth_required" if _check_auth_text(message) else "quota_exhausted" if _check_quota_text(message) else None
                    if state:
                        return {"state": state, "session_id": session_id,
                                "model_observed": model_observed, "reason": state.replace("_", " ")}

    # 2. Failing stderr when returncode != 0 for auth/quota
    if returncode != 0 and stderr:
        if _check_auth_text(stderr):
            return {
                "state": "auth_required",
                "session_id": session_id,
                "model_observed": model_observed,
                "reason": "authentication required",
            }
        if _check_quota_text(stderr):
            return {
                "state": "quota_exhausted",
                "session_id": session_id,
                "model_observed": model_observed,
                "reason": "quota exhausted",
            }

    # 3. Empty stdout handling
    stripped_stdout = stdout.strip() if stdout else ""
    if not stripped_stdout:
        if returncode == 0:
            return {
                "state": "failed",
                "session_id": session_id,
                "model_observed": model_observed,
                "reason": "empty stdout on exit 0",
            }
        else:
            return {
                "state": "failed",
                "session_id": session_id,
                "model_observed": model_observed,
                "reason": "process failed",
            }

    # 4. Strict JSON / JSONL validation
    if is_malformed:
        return {
            "state": "failed",
            "session_id": session_id,
            "model_observed": model_observed,
            "reason": "malformed output",
        }

    # 5. Explicit auth error check on error events or explicit status
    for event in events:
        etype = event.get("type")
        status = event.get("status")
        if status in ("auth_required", "authentication_error", "unauthorized"):
            return {
                "state": "auth_required",
                "session_id": session_id,
                "model_observed": model_observed,
                "reason": "authentication required",
            }
        if etype == "error" or (etype == "result" and status in ("error", "failed")):
            err = event.get("error")
            if isinstance(err, dict):
                err_type = str(err.get("type", "")).lower()
                err_code = str(err.get("code", "")).lower()
                err_msg = str(err.get("message", ""))
                if (
                    "authentication_error" in err_type
                    or err_type in ("unauthorized", "invalid_api_key", "auth_error")
                    or err_code in ("401", "403")
                    or _check_auth_text(err_msg)
                    or _check_auth_text(err_type)
                ):
                    return {
                        "state": "auth_required",
                        "session_id": session_id,
                        "model_observed": model_observed,
                        "reason": "authentication required",
                    }
            elif isinstance(err, str) and _check_auth_text(err):
                return {
                    "state": "auth_required",
                    "session_id": session_id,
                    "model_observed": model_observed,
                    "reason": "authentication required",
                }
            elif etype == "error":
                msg = str(event.get("message", ""))
                if _check_auth_text(msg):
                    return {
                        "state": "auth_required",
                        "session_id": session_id,
                        "model_observed": model_observed,
                        "reason": "authentication required",
                    }

    # 6. Explicit quota error check on error events or explicit status
    for event in events:
        etype = event.get("type")
        status = event.get("status")
        if status in ("quota_exhausted", "rate_limit_error", "quota_exceeded"):
            return {
                "state": "quota_exhausted",
                "session_id": session_id,
                "model_observed": model_observed,
                "reason": "quota exhausted",
            }
        if etype == "error" or (etype == "result" and status in ("error", "failed")):
            err = event.get("error")
            if isinstance(err, dict):
                err_type = str(err.get("type", "")).lower()
                err_code = str(err.get("code", "")).lower()
                err_msg = str(err.get("message", ""))
                if (
                    err_type in ("rate_limit_error", "quota_exceeded", "insufficient_quota")
                    or err_code == "429"
                    or _check_quota_text(err_msg)
                    or _check_quota_text(err_type)
                ):
                    return {
                        "state": "quota_exhausted",
                        "session_id": session_id,
                        "model_observed": model_observed,
                        "reason": "quota exhausted",
                    }
            elif isinstance(err, str) and _check_quota_text(err):
                return {
                    "state": "quota_exhausted",
                    "session_id": session_id,
                    "model_observed": model_observed,
                    "reason": "quota exhausted",
                }
            elif etype == "error":
                msg = str(event.get("message", ""))
                if _check_quota_text(msg):
                    return {
                        "state": "quota_exhausted",
                        "session_id": session_id,
                        "model_observed": model_observed,
                        "reason": "quota exhausted",
                    }

    # 7. Permission / approval check (including explicit permission_denials)
    for event in events:
        etype = event.get("type")
        subtype = event.get("subtype")
        status = event.get("status")
        if etype in ("permission_request", "permission_denial", "permission_denied") or subtype in (
            "permission_request",
            "permission_denial",
        ):
            return {
                "state": "waiting_on_approval",
                "session_id": session_id,
                "model_observed": model_observed,
                "reason": "waiting on approval",
            }
        if status in ("waiting_on_approval", "permission_denied", "permission_request"):
            return {
                "state": "waiting_on_approval",
                "session_id": session_id,
                "model_observed": model_observed,
                "reason": "waiting on approval",
            }
        denials = event.get("permission_denials")
        if denials:
            if isinstance(denials, (list, tuple, set, dict)) and len(denials) > 0:
                return {
                    "state": "waiting_on_approval",
                    "session_id": session_id,
                    "model_observed": model_observed,
                    "reason": "waiting on approval",
                }
            if isinstance(denials, (int, float)) and denials > 0:
                return {
                    "state": "waiting_on_approval",
                    "session_id": session_id,
                    "model_observed": model_observed,
                    "reason": "waiting on approval",
                }
            if isinstance(denials, str) and denials.strip():
                return {
                    "state": "waiting_on_approval",
                    "session_id": session_id,
                    "model_observed": model_observed,
                    "reason": "waiting on approval",
                }

    # 8. Terminal result event
    terminal_result = None
    for event in events:
        if event.get("type") == "result":
            terminal_result = event

    if terminal_result is not None:
        t_status = terminal_result.get("status")
        t_subtype = terminal_result.get("subtype")
        t_is_error = terminal_result.get("is_error", False)
        t_error = terminal_result.get("error")

        is_success = (
            (t_status == "success" or t_subtype == "success")
            and not t_is_error
            and not t_error
            and t_status not in ("failed", "error")
            and (t_subtype is None or t_subtype == "success")
        )

        if is_success:
            if returncode == 0:
                return {
                    "state": "awaiting_review",
                    "session_id": session_id,
                    "model_observed": model_observed,
                    "reason": "execution completed successfully",
                }
            else:
                return {
                    "state": "needs_reconcile",
                    "session_id": session_id,
                    "model_observed": model_observed,
                    "reason": "inconsistent terminal signal",
                }
        else:
            return {
                "state": "failed",
                "session_id": session_id,
                "model_observed": model_observed,
                "reason": "process failed",
            }

    # 9. Returncode == 0 without terminal result event -> inconsistent terminal signal
    if returncode == 0:
        return {
            "state": "needs_reconcile",
            "session_id": session_id,
            "model_observed": model_observed,
            "reason": "inconsistent terminal signal",
        }

    # 10. Process failed with non-zero exit code and no other specific signal
    return {
        "state": "failed",
        "session_id": session_id,
        "model_observed": model_observed,
        "reason": "process failed",
    }


# Native background sessions print a short id while the agents census carries
# the full session UUID and process-start evidence.  These helpers are pure
# parsers; the caller owns the CLI/census subprocesses and passes their bounded
# results in.
MAX_NATIVE_HISTORY_BYTES = 16 * 1024 * 1024
_BACKGROUND_ID = re.compile(r"(?i)\bbackgrounded\s*[·•:]?\s*([A-Za-z0-9][A-Za-z0-9_-]{3,63})")


def _census_records(census: Any) -> list[dict[str, Any]]:
    if isinstance(census, Mapping):
        census = census.get("agents", census.get("sessions", []))
    if not isinstance(census, list):
        return []
    return [dict(record) for record in census if isinstance(record, Mapping)]


def _safe_workspace(value: Any) -> str | None:
    if not isinstance(value, str) or not value or "\0" in value:
        return None
    return value


def _identity(record: Mapping[str, Any]) -> dict[str, int] | None:
    pid = record.get("pid")
    started = record.get("startedAt", record.get("started_at"))
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    if isinstance(started, bool) or not isinstance(started, (int, float)) or started <= 0:
        return None
    return {"pid": pid, "started_at": int(started)}


def classify_census_state(record: Mapping[str, Any]) -> str:
    """Classify only explicit census state; never infer success from idleness."""
    state = str(record.get("state") or "").strip().casefold()
    status = str(record.get("status") or "").strip().casefold()
    terminal = {"done", "completed", "finished", "success", "exited"}
    stopped = {"stopped", "killed", "cancelled", "canceled", "terminated"}
    active = {"running", "active", "working", "started", "in_progress", "in-progress"}
    idle = {"idle", "waiting", "pending"}
    # Claude's census can report state=working while status=idle for a
    # resumable background session.  A terminal state still wins over a stale
    # idle status; otherwise status is the provider's current activity field.
    if state in terminal:
        return "done"
    if state in stopped:
        return "stopped"
    if status in terminal:
        return "done"
    if status in stopped:
        return "stopped"
    if status in active:
        return "active"
    if status in idle:
        return "idle"
    if state in active:
        return "active"
    if state in idle:
        return "idle"
    return "unknown"


def _matching_census_record(handle: Mapping[str, Any], census: Any) -> dict[str, Any] | None:
    records = _census_records(census)
    session_id = handle.get("session_id") or handle.get("native_session_id")
    workspace = _safe_workspace(handle.get("workspace"))
    expected_identity = handle.get("process_start_identity")
    if not isinstance(session_id, str) or not session_id.strip() or workspace is None:
        return None
    matches = []
    for record in records:
        if record.get("sessionId") != session_id:
            continue
        if record.get("cwd") != workspace:
            continue
        actual_identity = _identity(record)
        if not isinstance(expected_identity, Mapping) or actual_identity is None:
            continue
        expected_pid = expected_identity.get("pid")
        expected_started = expected_identity.get("started_at", expected_identity.get("startedAt"))
        if expected_pid != actual_identity["pid"] or expected_started != actual_identity["started_at"]:
            continue
        matches.append(record)
    return matches[0] if len(matches) == 1 else None


def census_match(handle: Mapping[str, Any], records: Any) -> bool:
    """Require exact full session, workspace, pid and process-start timestamp."""
    return _matching_census_record(handle, records) is not None


def resume_policy(handle: Mapping[str, Any], records: Any, *, latest_turn: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Gate resume so an active session is never cloned by ``--resume``."""
    record = _matching_census_record(handle, records)
    if record is None:
        exact = [row for row in _census_records(records)
                 if row.get('sessionId') == (handle.get('session_id') or handle.get('native_session_id'))
                 and row.get('cwd') == handle.get('workspace') and row.get('pid') is None
                 and classify_census_state(row) in {'done', 'stopped'}]
        if len(exact) != 1:
            return {"allowed": False, "requires_stop": False, "state": "unknown", "reason": "exact active-session evidence missing"}
        record = exact[0]
    state = classify_census_state(record)
    if state == "active":
        return {"allowed": False, "requires_stop": False, "state": state, "reason": "session is active; resume would clone it"}
    if state in {"idle", "done", "stopped"}:
        if latest_turn is None or latest_turn.get("completed") is not True:
            return {"allowed": False, "requires_stop": False, "state": state,
                    "reason": "latest native user turn is not terminal; inspect or retry the task"}
        return {"allowed": True, "requires_stop": record.get('pid') is not None, "state": state,
                "reason": "latest native user turn is terminal"}
    return {"allowed": False, "requires_stop": False, "state": state, "reason": "native session state is unknown"}


def parse_background_receipt(stdout: str, census: Any, workspace: str) -> dict[str, Any]:
    """Bind Claude's short ``--background`` receipt to full census evidence."""
    if not isinstance(stdout, str) or not isinstance(workspace, str) or not workspace or "\0" in workspace:
        return {"state": "needs_reconcile", "completed": False, "reason": "invalid background receipt input"}
    match = _BACKGROUND_ID.search(stdout)
    if not match:
        return {"state": "needs_reconcile", "completed": False, "reason": "background receipt has no session id"}
    short_id = match.group(1)
    candidates = []
    for record in _census_records(census):
        if record.get("cwd") != workspace:
            continue
        if record.get("id") == short_id or record.get("sessionId") == short_id:
            candidates.append(record)
    if len(candidates) != 1:
        return {"state": "needs_reconcile", "completed": False, "reason": "background session census is missing or ambiguous"}
    record = candidates[0]
    session_id = record.get("sessionId")
    identity = _identity(record)
    if not isinstance(session_id, str) or not session_id.strip() or identity is None:
        return {"state": "needs_reconcile", "completed": False, "reason": "background census lacks full identity"}
    return {
        "state": classify_census_state(record),
        "completed": False,
        "session_id": session_id,
        "short_id": short_id,
        "workspace": workspace,
        "process_start_identity": identity,
        "native_record": {key: record.get(key) for key in ("id", "sessionId", "cwd", "kind", "startedAt", "status", "state") if key in record},
        "observed": True,
    }


def _timestamp_ms(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and value > 0:
        return int(value if value > 10_000_000_000 else value * 1000)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return int(parsed.timestamp() * 1000)
    return None


def _contains_execution_id(value: Any, execution_id: str) -> bool:
    if isinstance(value, Mapping):
        return any(_contains_execution_id(item, execution_id) for item in value.values())
    if isinstance(value, list):
        return any(_contains_execution_id(item, execution_id) for item in value)
    return value == execution_id


def _safe_history_file(profile: Path, session_id: str) -> Path | None:
    if not profile.is_absolute() or profile.is_symlink() or not profile.is_dir():
        return None
    projects = profile / "projects"
    if projects.is_symlink() or not projects.is_dir():
        return None
    matches = []
    for candidate in projects.glob(f"*/{session_id}.jsonl"):
        try:
            relative = candidate.relative_to(profile)
            current = profile
            for part in relative.parts[:-1]:
                current = current / part
                info = os.lstat(current)
                if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                    raise OSError("unsafe history directory")
            info = os.lstat(candidate)
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise OSError("unsafe history file")
            if info.st_size > MAX_NATIVE_HISTORY_BYTES:
                raise OSError("history file exceeds bound")
            matches.append(candidate)
        except (OSError, ValueError):
            return None
    return matches[0] if len(matches) == 1 else None


def _text_from_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts = []
    for item in content:
        if isinstance(item, Mapping) and item.get("type") == "text" and isinstance(item.get("text"), str):
            parts.append(item["text"])
    return "".join(parts)


def _user_prompt(record):
    if record.get('type') != 'user':
        return False
    content = (record.get('message') or {}).get('content')
    return isinstance(content, str) or (isinstance(content, list) and any(
        isinstance(item, dict) and item.get('type') in {'text', 'image'} for item in content))


def read_native_turn(profile: str | Path, handle: Mapping[str, Any]) -> dict[str, Any]:
    """Read exact Claude JSONL history without parsing ANSI ``logs`` output."""
    session_id = (handle.get("session_id") or handle.get("native_session_id")) if isinstance(handle, Mapping) else None
    workspace = handle.get("workspace") if isinstance(handle, Mapping) else None
    execution_id = handle.get("execution_id") if isinstance(handle, Mapping) else None
    if not isinstance(session_id, str) or not session_id.strip() or not isinstance(workspace, str) or not workspace:
        return {"state": "needs_reconcile", "completed": False, "reason": "session/workspace identity missing"}
    path = _safe_history_file(Path(profile), session_id)
    base = {"state": "needs_reconcile", "completed": False, "session_id": session_id, "workspace": workspace}
    if path is None:
        base["reason"] = "exact native JSONL history unavailable"
        return base
    records: list[dict[str, Any]] = []
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "rb") as source:
            before = os.fstat(source.fileno())
            for raw in source:
                if len(raw) > MAX_NATIVE_HISTORY_BYTES:
                    raise OSError("history line exceeds bound")
                record = json.loads(raw.decode("utf-8"))
                if not isinstance(record, dict):
                    raise OSError("history record is not an object")
                records.append(record)
            after = os.fstat(source.fileno())
            if before.st_ino != after.st_ino or before.st_dev != after.st_dev or before.st_size != after.st_size or before.st_nlink != 1:
                raise OSError("history changed during read")
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        base["reason"] = "native JSONL history is malformed or changed"
        return base
    records = [record for record in records if record.get("sessionId") == session_id]
    if not records:
        base["reason"] = "session history has no exact session records"
        return base
    if any(record.get("cwd") not in (None, workspace) for record in records):
        base["reason"] = "session history workspace mismatch"
        return base
    started = None
    identity = handle.get("process_start_identity") if isinstance(handle, Mapping) else None
    if isinstance(identity, Mapping):
        started = _timestamp_ms(identity.get("started_at", identity.get("startedAt")))
    user_records = []
    for record in records:
        timestamp = _timestamp_ms(record.get("timestamp"))
        eligible = (_contains_execution_id(record, execution_id) if execution_id else
                    started is not None and timestamp is not None and timestamp >= started)
        if _user_prompt(record) and eligible:
            user_records.append((timestamp or 0, record))
    if not user_records:
        base["reason"] = "no user turn at or after native process start"
        return base
    user_timestamp, user_record = user_records[-1] if user_records else (0, None)
    base['native_user_id'] = user_record.get('uuid')
    base['native_user_text_sha256'] = hashlib.sha256(
        _text_from_content((user_record.get('message') or {}).get('content')).encode('utf-8')).hexdigest()
    base['post_start_user_count'] = len(user_records)
    next_user = min((_timestamp_ms(r.get('timestamp')) or 0 for r in records
                     if _user_prompt(r) and (_timestamp_ms(r.get('timestamp')) or 0) > user_timestamp), default=float('inf'))
    assistants = []
    for record in records:
        timestamp = _timestamp_ms(record.get("timestamp")) or 0
        if record.get("type") != "assistant" or timestamp < user_timestamp or timestamp >= next_user:
            continue
        message = record.get("message") if isinstance(record.get("message"), Mapping) else record
        assistants.append((timestamp, record, message))
    if not assistants:
        base["reason"] = "native turn has no assistant result"
        return base
    _, assistant_record, message = assistants[-1]
    stop_reason = message.get("stop_reason") or assistant_record.get("stop_reason")
    output = _text_from_content(message.get("content"))
    completed = stop_reason in {"end_turn", "result"}
    base.update({
        "completed": completed,
        "state": "completed" if completed else "needs_reconcile",
        "native_user_id": user_record.get("uuid") if isinstance(user_record, Mapping) else None,
        "native_assistant_id": assistant_record.get("uuid"),
        "model_observed": message.get("model"),
        "stop_reason": stop_reason,
        "final_output": output[:16384],
    })
    if not completed:
        base["reason"] = "native assistant result is not end_turn/result"
    return base
