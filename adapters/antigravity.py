"""Antigravity provider adapter for Orchid-1.

Wraps the agy-work CLI tool to start runs or submit revisions,
and classifies terminal execution results into Orchid lifecycle states.
Uses Python standard library only. Pure offline logic without live model or network calls.
"""
from __future__ import annotations

import json
import os
import re
from typing import Any

REQUIRED_MODEL = "gemini-3.8-flash-high"
REQUIRED_EFFORT = "high"

VALID_STATES = (
    "awaiting_review",
    "waiting_on_approval",
    "auth_required",
    "quota_exhausted",
    "needs_reconcile",
    "failed",
)

START_STATUSES = {"running", "started", "queued", "ack", "in_progress", "pending"}
SUCCESS_STATUSES = {"completed", "awaiting_review", "finished", "success"}
APPROVAL_STATUSES = {
    "waiting_on_approval",
    "permission_denied",
    "approval_required",
    "needs_approval",
}
AUTH_STATUSES = {"auth_required", "unauthorized", "authentication_failed", "auth_failed"}
QUOTA_STATUSES = {"quota_exhausted", "rate_limit_exceeded", "resource_exhausted"}
FAILED_STATUSES = {"failed", "error", "cancelled", "rejected"}

AUTH_PATTERNS = [
    r"(?i)\b(?:http\s*|status\s*(?:code\s*)?[:=]?\s*)?401\s+(?:unauthorized|client\s+error)\b",
    r"(?i)\b401\s+unauthorized\b",
    r"(?i)\bstatus\s*(?:code\s*)?[:=]?\s*401\b",
    r"(?i)\b(?:http|error)\s*401\b",
    r"(?i)\bunauthorized\b",
    r"(?i)\bauthentication\s+fail(?:ed|ure)\b",
    r"(?i)\bauth(?:entication)?\s+error\b",
    r"(?i)\btoken\s+(?:is\s+|has\s+)?expired\b",
    r"(?i)\btoken\s+(?:is\s+)?invalid\b",
    r"(?i)\btoken\s+(?:is\s+|has\s+been\s+)?revoked\b",
    r"(?i)\bexpired\s+token\b",
    r"(?i)\brevoked\s+token\b",
    r"(?i)\b(?:auth|access|api|session|bearer|refresh)\s+token\s+(?:is\s+)?invalid\b",
    r"(?i)\binvalid\s+(?:auth|access|api|session|bearer|refresh)\s+token\b",
    r"(?i)\binvalid\s+token\b.*(?:auth|login|credential|401|session|unauthorized)",
    r"(?i)(?:auth|login|credential|401|session|unauthorized).*\binvalid\s+token\b",
    r"(?i)\blogin\s+required\b",
    r"(?i)\bnot\s+logged\s+in\b",
    r"(?i)\bplease\s+log\s*in\b",
    r"(?i)\bre-?authenticate\b",
    r"(?i)\bunauthenticated\b",
    r"(?i)\b(?:invalid|expired|missing)\s+api\s*key\b",
]

QUOTA_PATTERNS = [
    r"(?i)\b(?:http\s*|status\s*(?:code\s*)?[:=]?\s*)?429\s+(?:too\s+many\s+requests|rate\s+limit|client\s+error)\b",
    r"(?i)\b429\s+too\s+many\s+requests\b",
    r"(?i)\bstatus\s*(?:code\s*)?[:=]?\s*429\b",
    r"(?i)\b(?:http|error)\s*429\b",
    r"(?i)\bquota\s+exhausted\b",
    r"(?i)\bquota\s+exceeded\b",
    r"(?i)\bexceeded\s+quota\b",
    r"(?i)\bout\s+of\s+quota\b",
    r"(?i)\binsufficient\s+quota\b",
    r"(?i)\brate\s*limit(?:ed|\s+exceeded)\b",
    r"(?i)\brate_limit_exceeded\b",
    r"(?i)\bresource\s*exhausted\b",
    r"(?i)\bresource_exhausted\b",
]

APPROVAL_PATTERNS = [
    r"(?i)\bwaiting_on_approval\b",
    r"(?i)\bwaiting\s+on\s+approval\b",
    r"(?i)\bpermission\s+denied\b",
    r"(?i)\bpermission_denied\b",
    r"(?i)\bapproval\s+required\b",
    r"(?i)\brequires\s+approval\b",
    r"(?i)\buser\s+approval\s+needed\b",
    r"(?i)\boperation\s+not\s+permitted\b",
]

REASON_AWAITING_REVIEW = "run completed, awaiting review"
REASON_TIMED_OUT = "process execution timed out"
REASON_WAITING_ON_APPROVAL = "waiting on approval"
REASON_AUTH_REQUIRED = "authentication required"
REASON_QUOTA_EXHAUSTED = "quota exhausted"
REASON_EMPTY_STDOUT = "empty stdout on exit 0"
REASON_MALFORMED_OUTPUT = "malformed output"
REASON_RECONCILE_REQUIRED = "run started, reconcile required"
REASON_RUN_FAILED = "run failed"


def _validate_safe_string(val: Any, name: str) -> str:
    """Validate string input against control characters (NUL, newlines)."""
    if not isinstance(val, str):
        raise ValueError(f"{name} must be a string, got {type(val).__name__}")
    if "\0" in val:
        raise ValueError(f"{name} must not contain NUL (\\0) bytes")
    if "\n" in val or "\r" in val:
        raise ValueError(f"{name} must not contain newline characters")
    return val


def _parse_strict_json_or_jsonl(stdout: str) -> tuple[list[dict[str, Any]], bool]:
    """Parse stripped stdout as single JSON doc or strict line-by-line JSONL.

    Returns (payloads, malformed).
    If non-empty line fails JSON parse or contains non-JSON text wrapping JSON,
    malformed is True.
    """
    if not stdout or not stdout.strip():
        return [], False

    stripped = stdout.strip()

    # 1. Try parsing full stripped stdout as single JSON document
    try:
        doc = json.loads(stripped)
        if isinstance(doc, dict):
            return [doc], False
        if isinstance(doc, list):
            if doc and all(isinstance(x, dict) for x in doc):
                return doc, False
            return [], True
        return [], True
    except json.JSONDecodeError:
        pass

    # 2. Try parsing strictly line-by-line JSONL
    payloads: list[dict[str, Any]] = []
    lines = [line.strip() for line in stripped.splitlines() if line.strip()]
    if not lines:
        return [], False

    for line in lines:
        try:
            item = json.loads(line)
            if isinstance(item, dict):
                payloads.append(item)
            else:
                return [], True
        except json.JSONDecodeError:
            return [], True

    return payloads, False


def build_command(
    executable: str,
    model: str,
    effort: str,
    workspace: str,
    prompt_file: str,
    session_id: str | None = None,
) -> list[str]:
    """Build argv command line for Antigravity agy-work invocation.

    Validates inputs strictly according to Orchid specifications:
    - executable: non-empty string, no NUL or newlines
    - model: strict pin to 'gemini-3.8-flash-high', no NUL or newlines
    - effort: strict pin to 'high', no NUL or newlines
    - workspace: must be absolute path, no NUL or newlines
    - prompt_file: must be absolute path, no NUL or newlines
    - session_id: optional prior run ID; must not start with '-', no NUL or newlines
    """
    _validate_safe_string(executable, "executable")
    if not executable.strip():
        raise ValueError("executable must be a non-empty string")

    _validate_safe_string(model, "model")
    if model != REQUIRED_MODEL:
        raise ValueError(
            f"unsupported model: {model!r}; must be strictly pinned to {REQUIRED_MODEL!r}"
        )

    _validate_safe_string(effort, "effort")
    if effort != REQUIRED_EFFORT:
        raise ValueError(
            f"unsupported effort: {effort!r}; must be strictly pinned to {REQUIRED_EFFORT!r}"
        )

    _validate_safe_string(workspace, "workspace")
    if not os.path.isabs(workspace):
        raise ValueError(f"workspace must be an absolute path: {workspace!r}")

    _validate_safe_string(prompt_file, "prompt_file")
    if not os.path.isabs(prompt_file):
        raise ValueError(f"prompt_file must be an absolute path: {prompt_file!r}")

    if session_id is not None:
        _validate_safe_string(session_id, "session_id")
        if not session_id.strip():
            raise ValueError("session_id must be a non-empty string when provided")
        if session_id.strip().startswith("-"):
            raise ValueError(f"session_id must not start with '-': {session_id!r}")

    if session_id is None:
        return [
            executable,
            "start",
            "--workspace",
            workspace,
            "--prompt-file",
            prompt_file,
            "--model",
            REQUIRED_MODEL,
            "--agents",
            "1",
        ]
    else:
        return [
            executable,
            "revise",
            session_id,
            "--prompt-file",
            prompt_file,
        ]


def classify_result(
    returncode: int | None,
    stdout: str,
    stderr: str,
    timed_out: bool = False,
) -> dict[str, Any]:
    """Classify execution outcome into Orchid lifecycle state and metadata.

    Returns dict with exact fields:
    - state: one of ("awaiting_review", "waiting_on_approval", "auth_required",
                     "quota_exhausted", "needs_reconcile", "failed")
    - session_id: str | None
    - model_observed: str | None
    - reason: fixed bounded string without secrets or copied raw output
    """
    stdout_str = (stdout or "").strip()
    stderr_str = (stderr or "").strip()

    payloads, malformed = _parse_strict_json_or_jsonl(stdout_str)

    # Extract session_id from payloads or stderr regex
    session_id: str | None = None
    for p in payloads:
        sid = p.get("session_id") or p.get("run_id") or p.get("conversation_id")
        if not sid and "id" in p and isinstance(p["id"], str):
            sid = p["id"]
        if isinstance(sid, str) and sid.strip():
            session_id = sid.strip()

    if session_id is None and stderr_str:
        match = re.search(
            r"(?i)\b(?:run[_-]?id|session[_-]?id)\s*[:=]\s*([a-zA-Z0-9_\-\.]+)",
            stderr_str,
        )
        if match:
            session_id = match.group(1)

    # Determine terminal status from payloads
    terminal_status: str | None = None
    for p in reversed(payloads):
        s = p.get("status") or p.get("state") or p.get("result")
        if isinstance(s, str) and s.strip():
            terminal_status = s.strip().lower()
            break
        t = p.get("type")
        if isinstance(t, str) and t.strip().lower() in (
            SUCCESS_STATUSES
            | FAILED_STATUSES
            | START_STATUSES
            | APPROVAL_STATUSES
            | AUTH_STATUSES
            | QUOTA_STATUSES
        ):
            terminal_status = t.strip().lower()
            break

    # Extract model_observed ONLY if explicit response model evidence exists.
    # Start ack status ("running", "started", "queued", "ack", etc.) MUST return model_observed = None!
    # Bridge state.model is the REQUESTED model, not actual response identity.
    model_observed: str | None = None
    if terminal_status not in START_STATUSES:
        for p in reversed(payloads):
            m = p.get("model_observed") or p.get("actual_model")
            if isinstance(m, str) and m.strip():
                model_observed = m.strip()
                break

    # Rule 1: timed_out always produces needs_reconcile
    if timed_out:
        return {
            "state": "needs_reconcile",
            "session_id": session_id,
            "model_observed": model_observed,
            "reason": REASON_TIMED_OUT,
        }

    # Inspect error events and error fields
    has_auth_status = terminal_status in AUTH_STATUSES or any(
        (p.get("status") in AUTH_STATUSES or p.get("state") in AUTH_STATUSES)
        for p in payloads
    )
    has_auth_code = any(
        p.get("code") in (401, "401") or p.get("status_code") in (401, "401")
        for p in payloads
    )

    has_quota_status = terminal_status in QUOTA_STATUSES or any(
        (p.get("status") in QUOTA_STATUSES or p.get("state") in QUOTA_STATUSES)
        for p in payloads
    )
    has_quota_code = any(
        p.get("code") in (429, "429") or p.get("status_code") in (429, "429")
        for p in payloads
    )

    has_approval_status = terminal_status in APPROVAL_STATUSES or any(
        (p.get("status") in APPROVAL_STATUSES or p.get("state") in APPROVAL_STATUSES)
        for p in payloads
    )

    # Collect error text ONLY from error payloads or failing stderr
    error_texts: list[str] = []
    for p in payloads:
        st = str(p.get("status") or p.get("state") or "").strip().lower()
        typ = str(p.get("type") or "").strip().lower()
        is_error_event = (
            st in FAILED_STATUSES
            or typ in ("error", "failed")
            or "error" in p
            or "errors" in p
        )
        if is_error_event:
            err = p.get("error")
            if isinstance(err, str) and err.strip():
                error_texts.append(err.strip())
            elif isinstance(err, dict):
                for k in ("message", "type", "code", "detail"):
                    v = err.get(k)
                    if isinstance(v, str) and v.strip():
                        error_texts.append(v.strip())
            if st in FAILED_STATUSES or typ in ("error", "failed"):
                for k in ("reason", "message", "detail"):
                    v = p.get(k)
                    if isinstance(v, str) and v.strip():
                        error_texts.append(v.strip())

    # Only check failing stderr when returncode != 0
    if returncode != 0 and stderr_str:
        error_texts.append(stderr_str)

    has_auth_pattern = any(
        any(re.search(pat, text) for pat in AUTH_PATTERNS)
        for text in error_texts
    )
    has_quota_pattern = any(
        any(re.search(pat, text) for pat in QUOTA_PATTERNS)
        for text in error_texts
    )
    has_approval_pattern = any(
        any(re.search(pat, text) for pat in APPROVAL_PATTERNS)
        for text in error_texts
    )

    # Rule 2: Auth errors
    if has_auth_code or has_auth_status or has_auth_pattern:
        return {
            "state": "auth_required",
            "session_id": session_id,
            "model_observed": model_observed,
            "reason": REASON_AUTH_REQUIRED,
        }

    # Rule 3: Quota errors
    if has_quota_code or has_quota_status or has_quota_pattern:
        return {
            "state": "quota_exhausted",
            "session_id": session_id,
            "model_observed": model_observed,
            "reason": REASON_QUOTA_EXHAUSTED,
        }

    # Rule 4: Permission denials or waiting on approval
    if has_approval_status or has_approval_pattern:
        return {
            "state": "waiting_on_approval",
            "session_id": session_id,
            "model_observed": model_observed,
            "reason": REASON_WAITING_ON_APPROVAL,
        }

    # Rule 5: Strict JSON malformed check
    if malformed:
        return {
            "state": "failed",
            "session_id": session_id,
            "model_observed": model_observed,
            "reason": REASON_MALFORMED_OUTPUT,
        }

    # Rule 6: Empty stdout check
    if not stdout_str:
        if returncode == 0:
            return {
                "state": "failed",
                "session_id": session_id,
                "model_observed": model_observed,
                "reason": REASON_EMPTY_STDOUT,
            }
        else:
            return {
                "state": "failed",
                "session_id": session_id,
                "model_observed": model_observed,
                "reason": REASON_RUN_FAILED,
            }

    # Rule 7: Antigravity start ack is NOT terminal success
    if terminal_status in START_STATUSES:
        return {
            "state": "needs_reconcile",
            "session_id": session_id,
            "model_observed": None,
            "reason": REASON_RECONCILE_REQUIRED,
        }

    # Rule 8: Structured terminal success with returncode == 0
    if terminal_status in SUCCESS_STATUSES:
        if any(p.get("error") or p.get("errors") for p in payloads):
            return {"state": "failed", "session_id": session_id,
                    "model_observed": model_observed, "reason": "bridge reported execution error"}
        if payloads and "result" in payloads[-1] and not payloads[-1]["result"]:
            return {"state": "needs_reconcile", "session_id": session_id,
                    "model_observed": model_observed, "reason": "completed state without result evidence"}
        if returncode == 0:
            return {
                "state": "awaiting_review",
                "session_id": session_id,
                "model_observed": model_observed,
                "reason": REASON_AWAITING_REVIEW,
            }
        else:
            return {
                "state": "failed",
                "session_id": session_id,
                "model_observed": model_observed,
                "reason": REASON_RUN_FAILED,
            }

    # Rule 9: Explicit terminal failure in payload
    if terminal_status in FAILED_STATUSES:
        return {
            "state": "failed",
            "session_id": session_id,
            "model_observed": model_observed,
            "reason": REASON_RUN_FAILED,
        }

    # Rule 10: Exit code 0 without structured terminal success
    if returncode == 0:
        return {
            "state": "failed",
            "session_id": session_id,
            "model_observed": model_observed,
            "reason": REASON_RUN_FAILED,
        }

    # Rule 11: Non-zero exit code without specific classification
    if returncode is not None:
        return {
            "state": "failed",
            "session_id": session_id,
            "model_observed": model_observed,
            "reason": REASON_RUN_FAILED,
        }

    # Rule 12: Indeterminate status without returncode
    return {
        "state": "needs_reconcile",
        "session_id": session_id,
        "model_observed": model_observed,
        "reason": REASON_RECONCILE_REQUIRED,
    }
