"""Codex CLI adapter for Orchid-1.

Constructs non-interactive codex exec commands and normalizes JSON/JSONL results.
Uses Python standard library only. Pure offline logic without subprocess or network calls.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any

VALID_EFFORTS = {"low", "medium", "high", "xhigh", "max", "ultra"}

VALID_STATES = {
    "awaiting_review",
    "waiting_on_approval",
    "auth_required",
    "quota_exhausted",
    "needs_reconcile",
    "failed",
}

TERMINAL_SUCCESS_TYPES = {
    "turn.completed",
    "turn_complete",
    "task_complete",
    "session_complete",
    "completed",
}

TERMINAL_FAILURE_TYPES = {
    "turn.failed",
    "turn_failed",
}

APPROVAL_TYPES = {
    "exec_approval_request",
    "apply_patch_approval_request",
    "request_permissions",
    "waiting_on_approval",
    "approval_request",
    "permission_denied",
    "permission_denial",
    "approval_required",
}

AUTH_TYPES = {
    "reauthentication_required",
    "reauth_required",
    "auth_required",
    "authentication_required",
    "unauthorized",
    "login_required",
    "invalid_api_key",
    "token_expired",
    "invalid_token",
}

QUOTA_TYPES = {
    "insufficient_quota",
    "quota_exhausted",
    "quota_exceeded",
    "rate_limit_exceeded",
    "usage_limit_reached",
    "resource_exhausted",
}

AUTH_PATTERNS = [
    re.compile(r"\breauthentication[_\s]required\b", re.IGNORECASE),
    re.compile(r"\b401\s+unauthorized\b", re.IGNORECASE),
    re.compile(r"\bunauthorized\b", re.IGNORECASE),
    re.compile(r"\bplease\s+(?:sign|log)\s*in\s+again\b", re.IGNORECASE),
    re.compile(r"\b(?:login|sign[_\s]in)\s+required\b", re.IGNORECASE),
    re.compile(r"\bnot\s+logged\s+in\b", re.IGNORECASE),
    re.compile(r"\bauthentication[_\s]failed\b", re.IGNORECASE),
    re.compile(r"\bauthentication[_\s]required\b", re.IGNORECASE),
    re.compile(r"\bauth[_\s]required\b", re.IGNORECASE),
    re.compile(r"\binvalid[_\s]api[_\s]key\b", re.IGNORECASE),
    re.compile(r"\btoken[_\s]expired\b", re.IGNORECASE),
    re.compile(r"\binvalid[_\s]token\b", re.IGNORECASE),
]

QUOTA_PATTERNS = [
    re.compile(r"\binsufficient[_\s]quota\b", re.IGNORECASE),
    re.compile(r"\bquota[_\s](?:exhausted|exceeded)\b", re.IGNORECASE),
    re.compile(r"\b429\s+too\s+many\s+requests\b", re.IGNORECASE),
    re.compile(r"\btoo\s+many\s+requests\b", re.IGNORECASE),
    re.compile(r"\brate[_\s]limit(?:ed)?[_\s](?:exceeded|reached)\b", re.IGNORECASE),
    re.compile(r"\bout\s+of\s+credits\b", re.IGNORECASE),
    re.compile(r"\bcredits?\s+(?:exhausted|depleted)\b", re.IGNORECASE),
    re.compile(r"\busage[_\s]limit[_\s](?:reached|exceeded)\b", re.IGNORECASE),
    re.compile(r"\bbilling[_\s]hard[_\s]limit\b", re.IGNORECASE),
    re.compile(r"\bresource[_\s]exhausted\b", re.IGNORECASE),
    re.compile(r"\bexceeded\s+(?:your\s+)?(?:current\s+)?quota\b", re.IGNORECASE),
]

APPROVAL_PATTERNS = [
    re.compile(r"\bwaiting[_\s]on[_\s]approval\b", re.IGNORECASE),
    re.compile(r"\bexec[_\s]approval[_\s]request\b", re.IGNORECASE),
    re.compile(r"\bapply[_\s]patch[_\s]approval[_\s]request\b", re.IGNORECASE),
    re.compile(r"\brequest[_\s]permissions\b", re.IGNORECASE),
    re.compile(r"\bapproval[_\s]request(?:ed)?\b", re.IGNORECASE),
    re.compile(r"\bpermission[_\s]deni(?:ed|al)\b", re.IGNORECASE),
    re.compile(r"\bapproval\s+required\b", re.IGNORECASE),
]

# Fixed bounded reason constants
REASON_TURN_COMPLETED = "turn completed successfully"
REASON_TIMED_OUT = "execution timed out"
REASON_WAITING_ON_APPROVAL = "waiting on approval"
REASON_AUTH_REQUIRED = "authentication required"
REASON_QUOTA_EXHAUSTED = "quota exhausted"
REASON_EMPTY_STDOUT = "empty stdout on exit 0"
REASON_MALFORMED_OUTPUT = "malformed output"
REASON_PROCESS_FAILED = "process failed"
REASON_INCONSISTENT_SIGNAL = "inconsistent terminal signal"


def _bound_reason(text: str, max_len: int = 200) -> str:
    cleaned = " ".join(text.strip().split())
    cleaned = re.sub(r'(bearer\s+)[A-Za-z0-9_\-\.]{8,}', r'\1[REDACTED]', cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r'sk-[A-Za-z0-9_\-]{8,}', '[REDACTED]', cleaned)
    if len(cleaned) > max_len:
        return cleaned[:max_len - 3] + "..."
    return cleaned or "unknown failure"


def _extract_session_id(event: dict[str, Any]) -> str | None:
    for key in ("thread_id", "session_id", "conversation_id", "run_id"):
        val = event.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()

    thread_obj = event.get("thread")
    if isinstance(thread_obj, dict):
        for key in ("id", "thread_id", "session_id"):
            val = thread_obj.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()

    event_type = str(event.get("type") or event.get("event") or "").strip().lower()
    if event_type in {
        "thread.started",
        "thread_started",
        "session_configured",
        "session_start",
        "thread_start",
    }:
        val = event.get("id")
        if isinstance(val, str) and val.strip():
            return val.strip()

    for container_key in ("data", "payload", "params"):
        container = event.get(container_key)
        if isinstance(container, dict):
            for key in ("thread_id", "session_id", "conversation_id", "run_id", "id"):
                val = container.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
            nested_thread = container.get("thread")
            if isinstance(nested_thread, dict):
                val = nested_thread.get("id")
                if isinstance(val, str) and val.strip():
                    return val.strip()

    return None


def _extract_model_observed(event: dict[str, Any]) -> str | None:
    for key in ("model", "model_id", "model_name"):
        val = event.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    for container_key in ("data", "payload", "params"):
        container = event.get(container_key)
        if isinstance(container, dict):
            for key in ("model", "model_id", "model_name"):
                val = container.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
    return None


def build_command(
    executable: str,
    model: str,
    effort: str,
    workspace: str,
    prompt_file: str,
    session_id: str | None = None,
) -> list[str]:
    """Build pure argv command list for Codex execution."""
    if not isinstance(executable, str) or not executable.strip():
        raise ValueError("executable must be a non-empty string")
    if any(c in executable for c in ("\0", "\n", "\r")):
        raise ValueError("executable must not contain NUL or newline characters")

    if not isinstance(model, str) or not model.strip():
        raise ValueError("model must be a non-empty string")
    if any(c in model for c in ("\0", "\n", "\r")):
        raise ValueError("model must not contain NUL or newline characters")

    if not isinstance(workspace, str) or not os.path.isabs(workspace):
        raise ValueError("workspace must be an absolute path")
    if any(c in workspace for c in ("\0", "\n", "\r")):
        raise ValueError("workspace must not contain NUL or newline characters")

    if not isinstance(prompt_file, str) or not os.path.isabs(prompt_file):
        raise ValueError("prompt_file must be an absolute path")
    if any(c in prompt_file for c in ("\0", "\n", "\r")):
        raise ValueError("prompt_file must not contain NUL or newline characters")

    if not isinstance(effort, str) or effort not in VALID_EFFORTS:
        raise ValueError(f"unsupported effort: {effort!r}, must be one of {sorted(VALID_EFFORTS)}")

    if session_id is not None:
        if not isinstance(session_id, str) or not session_id.strip():
            raise ValueError("session_id must be a non-empty string if provided")
        if any(c in session_id for c in ("\0", "\n", "\r")):
            raise ValueError("session_id must not contain NUL or newline characters")
        if session_id.strip().startswith("-"):
            raise ValueError("session_id must not start with '-'")

    effort_cfg = f'model_reasoning_effort="{effort}"'

    if session_id is None:
        return [
            executable,
            "exec",
            "--json",
            "--cd",
            workspace,
            "--model",
            model,
            "-c",
            effort_cfg,
            "-",
        ]
    else:
        return [
            executable,
            "exec",
            "--json",
            "--cd",
            workspace,
            "resume",
            "--model",
            model,
            "-c",
            effort_cfg,
            session_id,
            "-",
        ]


def classify_result(
    returncode: int | None,
    stdout: str,
    stderr: str,
    timed_out: bool = False,
) -> dict:
    """Classify execution results into normalized state, IDs, and bounded reason."""
    stripped_stdout = stdout.strip()
    events: list[dict[str, Any]] = []
    is_malformed = False

    if stripped_stdout:
        full_doc_parsed = False
        try:
            doc = json.loads(stripped_stdout)
            if isinstance(doc, dict):
                events.append(doc)
                full_doc_parsed = True
            elif isinstance(doc, list) and all(isinstance(item, dict) for item in doc):
                events.extend(doc)
                full_doc_parsed = True
            else:
                is_malformed = True
        except json.JSONDecodeError:
            pass

        if not full_doc_parsed and not is_malformed:
            for raw_line in stripped_stdout.splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                    if isinstance(item, dict):
                        events.append(item)
                    elif isinstance(item, list) and all(isinstance(x, dict) for x in item):
                        events.extend(item)
                    else:
                        is_malformed = True
                        break
                except json.JSONDecodeError:
                    is_malformed = True
                    break

    session_id: str | None = None
    model_observed: str | None = None
    has_turn_complete = False
    has_turn_failed = False
    has_approval_request = False
    has_auth_error = False
    has_quota_error = False

    for event in events:
        sid = _extract_session_id(event)
        if sid:
            session_id = sid

        model = _extract_model_observed(event)
        if model:
            model_observed = model

        event_type = str(event.get("type") or event.get("event") or "").strip().lower()
        status = str(event.get("status") or "").strip().lower()

        if event_type in TERMINAL_SUCCESS_TYPES:
            has_turn_complete = True

        if event_type in TERMINAL_FAILURE_TYPES or status in TERMINAL_FAILURE_TYPES:
            has_turn_failed = True

        if (
            event_type in APPROVAL_TYPES
            or status in APPROVAL_TYPES
            or event.get("approval_required") is True
            or event.get("permission_denied") is True
        ):
            has_approval_request = True

        # Check explicit error events or error objects ONLY
        is_error_event = (
            event_type in ("error", "stream_error", "turn.failed", "turn_failed")
            or "error" in event
            or event_type in AUTH_TYPES
            or event_type in QUOTA_TYPES
        )

        if is_error_event:
            error_obj = event.get("error")
            if isinstance(error_obj, dict):
                err_type = str(error_obj.get("type") or "").strip().lower()
                err_msg = str(error_obj.get("message") or "")
                err_code = error_obj.get("code") or error_obj.get("status")

                if err_type in APPROVAL_TYPES:
                    has_approval_request = True
                elif (
                    err_type in AUTH_TYPES
                    or err_code in (401, "401")
                    or any(p.search(err_type) or p.search(err_msg) for p in AUTH_PATTERNS)
                ):
                    has_auth_error = True
                elif (
                    err_type in QUOTA_TYPES
                    or err_code in (429, "429")
                    or any(p.search(err_type) or p.search(err_msg) for p in QUOTA_PATTERNS)
                ):
                    has_quota_error = True
            elif isinstance(error_obj, str) and error_obj:
                if any(p.search(error_obj) for p in AUTH_PATTERNS):
                    has_auth_error = True
                elif any(p.search(error_obj) for p in QUOTA_PATTERNS):
                    has_quota_error = True
                elif any(p.search(error_obj) for p in APPROVAL_PATTERNS):
                    has_approval_request = True

            if event_type in AUTH_TYPES:
                has_auth_error = True
            elif event_type in QUOTA_TYPES:
                has_quota_error = True
            else:
                top_msg = str(event.get("message") or "")
                top_code = event.get("code") or event.get("status_code")
                if top_code in (401, "401") or (top_msg and any(p.search(top_msg) for p in AUTH_PATTERNS)):
                    has_auth_error = True
                elif top_code in (429, "429") or (top_msg and any(p.search(top_msg) for p in QUOTA_PATTERNS)):
                    has_quota_error = True

    # Failing stderr scanning: ONLY when returncode != 0
    if returncode != 0 and stderr:
        combined_stderr = stderr.strip()
        if combined_stderr:
            if not has_auth_error:
                for p in AUTH_PATTERNS:
                    if p.search(combined_stderr):
                        has_auth_error = True
                        break
            if not has_quota_error:
                for p in QUOTA_PATTERNS:
                    if p.search(combined_stderr):
                        has_quota_error = True
                        break
            if not has_approval_request:
                for p in APPROVAL_PATTERNS:
                    if p.search(combined_stderr):
                        has_approval_request = True
                        break

    # 1. Timeout takes precedence
    if timed_out:
        return {
            "state": "needs_reconcile",
            "session_id": session_id,
            "model_observed": model_observed,
            "reason": REASON_TIMED_OUT,
        }

    # 2. Approval requests / permission denials
    if has_approval_request:
        return {
            "state": "waiting_on_approval",
            "session_id": session_id,
            "model_observed": model_observed,
            "reason": REASON_WAITING_ON_APPROVAL,
        }

    # 3. Auth errors
    if has_auth_error:
        return {
            "state": "auth_required",
            "session_id": session_id,
            "model_observed": model_observed,
            "reason": REASON_AUTH_REQUIRED,
        }

    # 4. Quota errors
    if has_quota_error:
        return {
            "state": "quota_exhausted",
            "session_id": session_id,
            "model_observed": model_observed,
            "reason": REASON_QUOTA_EXHAUSTED,
        }

    # 5. Empty exit=0
    if returncode == 0 and not stripped_stdout:
        return {
            "state": "failed",
            "session_id": session_id,
            "model_observed": model_observed,
            "reason": REASON_EMPTY_STDOUT,
        }

    # 6. Malformed JSON / no valid JSON events parsed
    if is_malformed or (stripped_stdout and not events):
        return {
            "state": "failed",
            "session_id": session_id,
            "model_observed": model_observed,
            "reason": REASON_MALFORMED_OUTPUT,
        }

    # 7. Terminal failure event
    if has_turn_failed:
        return {
            "state": "failed",
            "session_id": session_id,
            "model_observed": model_observed,
            "reason": REASON_PROCESS_FAILED,
        }

    # 8. Terminal success with returncode == 0
    if has_turn_complete and returncode == 0:
        return {
            "state": "awaiting_review",
            "session_id": session_id,
            "model_observed": model_observed,
            "reason": REASON_TURN_COMPLETED,
        }

    # 9. Inconsistent terminal signals:
    # - Terminal success observed but returncode != 0
    # - Returncode == 0, but no terminal success event observed
    if has_turn_complete and returncode != 0:
        return {
            "state": "needs_reconcile",
            "session_id": session_id,
            "model_observed": model_observed,
            "reason": REASON_INCONSISTENT_SIGNAL,
        }

    if returncode == 0:
        return {
            "state": "needs_reconcile",
            "session_id": session_id,
            "model_observed": model_observed,
            "reason": REASON_INCONSISTENT_SIGNAL,
        }

    # 10. Returncode != 0 without specific classification
    return {
        "state": "failed",
        "session_id": session_id,
        "model_observed": model_observed,
        "reason": REASON_PROCESS_FAILED,
    }
