"""Provider health normalization and fail-closed route eligibility.

The original API is deliberately kept small: ``normalize_quota`` and
``route_health`` still accept the v1 weekly projection.  Native probes may
also attach a ``windows`` list.  A window is only usable when its source,
confidence, timestamp, and used/remaining/limit relationship are explicit.
"""
import math


def _is_finite_num(val):
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val)


def normalize_quota(used_percent, window_minutes=10080, resets_at=None, checked_at=None, scope_id=None):
    if scope_id is None:
        raise ValueError("scope_id is required")
    if not isinstance(scope_id, str):
        raise TypeError("scope_id must be a string")
    if not scope_id.strip():
        raise ValueError("scope_id cannot be empty")

    if isinstance(window_minutes, bool) or not isinstance(window_minutes, (int, float)):
        raise TypeError("window_minutes must be a number, not bool")
    if not math.isfinite(window_minutes) or window_minutes <= 0:
        raise ValueError("window_minutes must be a positive finite number")

    if checked_at is None:
        raise ValueError("checked_at is required")
    if isinstance(checked_at, bool) or not isinstance(checked_at, (int, float)):
        raise TypeError("checked_at must be a number, not bool")
    if not math.isfinite(checked_at):
        raise ValueError("checked_at must be a finite number")

    if resets_at is not None:
        if isinstance(resets_at, bool) or not isinstance(resets_at, (int, float)):
            raise TypeError("resets_at must be a number, not bool")
        if not math.isfinite(resets_at):
            raise ValueError("resets_at must be a finite number")

    if used_percent is not None:
        if isinstance(used_percent, bool) or not isinstance(used_percent, (int, float)):
            raise TypeError("used_percent must be a number, not bool")
        if not math.isfinite(used_percent):
            raise ValueError("used_percent must be a finite number")
        if not (0.0 <= used_percent <= 100.0):
            raise ValueError("used_percent must be between 0.0 and 100.0")
        remaining_percent = max(0.0, 100.0 - float(used_percent))
    else:
        remaining_percent = None

    return {
        "used_percent": used_percent,
        "remaining_percent": remaining_percent,
        "window_minutes": window_minutes,
        "resets_at": resets_at,
        "checked_at": checked_at,
        "scope_id": scope_id,
    }


WINDOW_FIELDS = (
    "window_id", "kind", "model_scope", "used", "remaining", "limit",
    "reset_at", "checked_at", "source", "confidence",
)


def _valid_text(value):
    return isinstance(value, str) and bool(value.strip()) and "\0" not in value


def normalize_window(window, *, default_checked_at=None, source=None, confidence=None):
    """Return a bounded public usage-window record or ``None``.

    ``used``/``remaining`` are intentionally unit-preserving.  Native
    percentage windows use ``limit=100``; a provider may supply another
    numeric limit without this module inventing a currency or unit.
    """
    if not isinstance(window, dict):
        return None
    out = {key: window.get(key) for key in WINDOW_FIELDS}
    for key in ("window_id", "kind", "model_scope"):
        if not _valid_text(out[key]):
            return None
    if out["checked_at"] is None:
        out["checked_at"] = default_checked_at
    if out["source"] is None:
        out["source"] = source
    if out["confidence"] is None:
        out["confidence"] = confidence
    if not _valid_text(out["source"]) or not _valid_text(out["confidence"]):
        return None
    for key in ("used", "remaining", "limit", "reset_at", "checked_at"):
        value = out[key]
        if value is None:
            continue
        if not _is_finite_num(value):
            return None
    limit = out["limit"]
    used = out["used"]
    remaining = out["remaining"]
    if limit is None or limit <= 0 or used is None or remaining is None:
        return None
    if used < 0 or remaining < 0 or used > limit or remaining > limit:
        return None
    if abs((float(used) + float(remaining)) - float(limit)) > 1e-5:
        return None
    if out["checked_at"] is None:
        return None
    if out["reset_at"] is not None and out["reset_at"] < 0:
        return None
    return out


def normalize_windows(windows, *, checked_at=None, source=None, confidence=None):
    """Normalize all native windows and reject duplicate/conflicting rows.

    Rows with the same ``window_id`` must be byte-for-byte equivalent on the
    measured fields.  Conflicting observations are represented by an empty
    result plus a conflict marker for the caller.
    """
    if not isinstance(windows, (list, tuple)):
        return [], "missing"
    normalized = []
    by_id = {}
    for raw in windows:
        row = normalize_window(raw, default_checked_at=checked_at,
                               source=source, confidence=confidence)
        if row is None:
            return [], "invalid"
        old = by_id.get(row["window_id"])
        if old is not None:
            comparable = ("kind", "model_scope", "used", "remaining", "limit",
                          "reset_at", "checked_at", "source", "confidence")
            if any(old[key] != row[key] for key in comparable):
                return [], "conflicting"
            continue
        by_id[row["window_id"]] = row
        normalized.append(row)
    normalized.sort(key=lambda row: row["window_id"])
    return normalized, None


def _window_state(snapshot, now, max_age):
    windows = snapshot.get("windows")
    if not isinstance(windows, list) or not windows:
        return "unknown"
    if snapshot.get("usage_state") in {"invalid", "missing", "future", "conflicting"}:
        return "unknown"
    if snapshot.get("ordinary_usage_allowed") is False:
        return "quota_exhausted"
    # Hand-authored window records from older callers predate the native
    # ordinary-usage flag.  Native collector records always include it, so an
    # omitted key can retain compatibility while an explicit null stays
    # unknown.
    if "ordinary_usage_allowed" in snapshot and snapshot.get("ordinary_usage_allowed") is None:
        return "unknown"

    normalized, conflict = normalize_windows(windows)
    if conflict is not None:
        return "unknown"
    any_positive = False
    stale = False
    exhausted = False
    for row in normalized:
        checked = row["checked_at"]
        if checked > now:
            return "unknown"
        if now - checked > max_age:
            stale = True
        if row["reset_at"] is not None and row["reset_at"] <= now and row["remaining"] > 0:
            stale = True
        if row["remaining"] <= 0:
            # A fresh exhausted secondary/short window can block an immediate
            # call even while the weekly pool has room.  Callers may choose a
            # route with a different pool; this route is not auto-ready.
            exhausted = True
        any_positive = True
    if stale:
        return "stale"
    if exhausted:
        return "quota_exhausted"
    return "ready" if any_positive else "quota_exhausted"


def route_health(snapshot, now, max_age=60):
    if not _is_finite_num(now) or not isinstance(snapshot, dict):
        return "unknown"
    checked_at = snapshot.get("checked_at")
    if not _is_finite_num(checked_at) or checked_at > now:
        return "unknown"
    if not _is_finite_num(max_age) or max_age < 0:
        return "unknown"

    # Explicit auth_required / identity check (retains reason even if stale)
    if snapshot.get("identity_verified") is False or snapshot.get("availability") == "auth_required":
        return "auth_required"

    # Explicit unavailable check (retains reason even if stale)
    if snapshot.get("availability") in ("unavailable", "missing", "incompatible"):
        return "unavailable"

    # Staleness check on identity/snapshot checked_at
    if (now - checked_at) > max_age:
        return "stale"

    # A valid quota window proves capacity, not account or model eligibility.
    if snapshot.get("availability") != "available" or snapshot.get("identity_verified") is not True:
        return "unknown"

    # Native multi-window usage has precedence over the compatibility quota.
    if "windows" in snapshot:
        return _window_state(snapshot, now, max_age)

    # Quota validation and checks
    quota = snapshot.get("quota")
    if not isinstance(quota, dict):
        return "unknown"

    # Reject missing or invalid scope_id
    scope = quota.get("scope_id")
    if not isinstance(scope, str) or not scope.strip():
        return "unknown"

    # Validate quota's own checked_at
    q_checked_at = quota.get("checked_at")
    if not _is_finite_num(q_checked_at) or q_checked_at > now:
        return "unknown"
    if (now - q_checked_at) > max_age:
        return "stale"

    # Validate remaining_percent and used_percent
    rem = quota.get("remaining_percent")
    used = quota.get("used_percent")
    if rem is None or not _is_finite_num(rem) or rem < 0.0 or rem > 100.0:
        return "unknown"
    if used is not None:
        if not _is_finite_num(used) or used < 0.0 or used > 100.0:
            return "unknown"
        if abs((used + rem) - 100.0) > 1e-5:
            return "unknown"
    else:
        return "unknown"

    if rem <= 0:
        return "quota_exhausted"

    # Validate quota's resets_at: reset does not magically refresh
    resets_at = quota.get("resets_at")
    if resets_at is not None:
        if not _is_finite_num(resets_at):
            return "unknown"
        if resets_at <= now:
            return "stale"

    # Ready check: availability must strictly be 'available'
    if snapshot.get("availability") == "available" and snapshot.get("identity_verified") is True and rem > 0:
        return "ready"

    return "unknown"


def eligible_routes(routes, allowed_ids, capability, now, max_age=60, *,
                    allow_unknown_quota=False):
    if not routes:
        return []
    allowed_set = set(allowed_ids) if allowed_ids is not None else set()

    exhausted_scopes = set()
    evaluated_states = []
    for r in routes:
        if not isinstance(r, dict):
            evaluated_states.append(None)
            continue
        h = r.get("health")
        if not isinstance(h, dict):
            evaluated_states.append("unknown")
            continue
        state = route_health(h, now, max_age=max_age)
        evaluated_states.append(state)
        q = h.get("quota") if isinstance(h, dict) else None
        scope = (q.get("scope_id") if isinstance(q, dict) else None) or r.get("quota_scope_id")
        if scope and isinstance(scope, str) and scope.strip() and state == "quota_exhausted":
            exhausted_scopes.add(scope)

    eligible = []
    for r, state in zip(routes, evaluated_states):
        if not isinstance(r, dict):
            continue
        if r.get("id") not in allowed_set:
            continue
        caps = r.get("capabilities")
        if not caps or capability not in caps:
            continue
        if r.get("provider") == "antigravity" and r.get("model") != "gemini-3.8-flash-high":
            continue

        r_scope = r.get("quota_scope_id")
        if not isinstance(r_scope, str) or not r_scope.strip():
            continue
        h = r.get("health")
        if not isinstance(h, dict):
            continue
        q = h.get("quota")
        windows = h.get("windows")
        window_scope_matches = (isinstance(windows, list) and bool(windows) and
                                (h.get("account_pool_id") == r_scope or
                                 h.get("quota_scope_id") == r_scope))
        manual_unknown = (allow_unknown_quota and state == "unknown" and
                          h.get("identity_verified") is True and
                          h.get("availability") == "available" and
                          not windows and q is None)
        if not ((isinstance(q, dict) and q.get("scope_id") == r_scope) or
                window_scope_matches or manual_unknown):
            continue

        if r_scope in exhausted_scopes:
            continue
        if state != "ready" and not manual_unknown:
            continue
        eligible.append(r)

    def _sort_key(route):
        p = route.get("priority", 0)
        if p is None or isinstance(p, bool) or not isinstance(p, (int, float)):
            p = 0
        rid = route.get("id", "")
        if rid is None or not isinstance(rid, str):
            rid = ""
        return (p, rid)

    return sorted(eligible, key=_sort_key)
