"""Pure, deterministic route-policy selector for Orchid P06.

This module implements select_route(routes, request, now, max_age=60) with:
1. Structural validation and fail-safe request rejection
2. Filter order:
   1. allowed id
   2. capability
   3. required permission subset (route must contain all)
   4. exact requested data-scope subset
   5. health is fresh and ready
   6. nonempty matching quota_scope_id (with shared scope exhaustion)
   7. explicit model_lock
3. Strict Antigravity model pinning (gemini-3.8-flash-high)
4. Deterministic priority and route ID tie-breaking
5. Structured, non-secret exclusion reporting
6. Pure function guarantee: zero side effects, no provider/network calls
"""

import math
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Set, Tuple

from health import _is_finite_num, route_health

__all__ = ["select_route", "select_route_economic", "select_route_with_economics",
           "JevDecisionAdapter", "JevAdapter", "JevRouter", "RoutingDecision"]


def _string_set(value: Any) -> Set[str]:
    if not isinstance(value, (list, tuple, set, frozenset)):
        return set()
    return {item for item in value if isinstance(item, str) and item.strip() and "\0" not in item}


def _public_route(route: Dict[str, Any]) -> Dict[str, Any]:
    # Policy input can carry private provider metadata. Return only selection facts.
    return {key: route[key] for key in ("id", "provider", "model", "priority", "quota_scope_id") if key in route}


def _validate_request(request: Any) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Validate request structurally and fail safely.

    A request must express one exact data-scope set only; no fuzzy/broad matching.
    Allowed keys: capability, allowed_ids, required_permissions, data_scope, model_lock (optional).
    """
    if not isinstance(request, dict):
        return None, "Request must be a dictionary"

    allowed_keys = {"capability", "allowed_ids", "required_permissions", "data_scope",
                    "model_lock", "manual_policy"}
    extra_keys = set(request.keys()) - allowed_keys
    if extra_keys:
        return None, f"Request contains unrecognized keys: {sorted(list(extra_keys))}"

    # capability validation
    if "capability" not in request:
        return None, "Request missing required 'capability'"
    capability = request["capability"]
    if not isinstance(capability, str) or not capability.strip() or "\0" in capability:
        return None, "Request 'capability' must be a non-empty string"

    # allowed_ids validation
    if "allowed_ids" not in request:
        return None, "Request missing required 'allowed_ids'"
    allowed_ids = request["allowed_ids"]
    if isinstance(allowed_ids, (str, bytes)) or not isinstance(allowed_ids, (list, tuple, set, frozenset)):
        return None, "Request 'allowed_ids' must be a collection (set, list, tuple) of strings"
    allowed_ids_set = set()
    for aid in allowed_ids:
        if not isinstance(aid, str) or not aid.strip() or "\0" in aid:
            return None, f"Invalid route id in 'allowed_ids': {aid!r}"
        allowed_ids_set.add(aid)

    # required_permissions validation
    if "required_permissions" not in request:
        return None, "Request missing required 'required_permissions'"
    perms = request["required_permissions"]
    if isinstance(perms, (str, bytes)) or not isinstance(perms, (list, tuple, set, frozenset)):
        return None, "Request 'required_permissions' must be a collection (set, list, tuple) of strings"
    perms_set = set()
    for p in perms:
        if not isinstance(p, str) or not p.strip() or "\0" in p:
            return None, f"Invalid permission in 'required_permissions': {p!r}"
        perms_set.add(p)

    # data_scope validation: one exact data-scope set only; no fuzzy/broad matching
    if "data_scope" not in request:
        return None, "Request missing required 'data_scope'"
    ds = request["data_scope"]
    if isinstance(ds, str):
        if not ds.strip() or "\0" in ds:
            return None, "Request 'data_scope' string cannot be empty"
        if "*" in ds or "?" in ds:
            return None, f"Fuzzy or wildcard matching is not allowed in 'data_scope': {ds!r}"
        req_scopes = {ds}
    elif isinstance(ds, (set, frozenset, list, tuple)) and not isinstance(ds, (str, bytes)):
        if not ds:
            return None, "Request 'data_scope' collection cannot be empty"
        req_scopes = set()
        for item in ds:
            if not isinstance(item, str) or not item.strip() or "\0" in item:
                return None, f"Invalid scope item in 'data_scope': {item!r}"
            if "*" in item or "?" in item:
                return None, f"Fuzzy or wildcard matching is not allowed in 'data_scope': {item!r}"
            req_scopes.add(item)
    else:
        return None, "Request 'data_scope' must be a non-empty string or collection of strings"

    # model_lock (optional)
    model_lock = request.get("model_lock")
    if model_lock is not None:
        if not isinstance(model_lock, str) or not model_lock.strip() or "\0" in model_lock:
            return None, "Request 'model_lock' must be a non-empty string when provided"

    manual_policy = request.get("manual_policy")
    if manual_policy is not None:
        if not isinstance(manual_policy, dict):
            return None, "Request 'manual_policy' must be a dictionary"
        unknown_policy_keys = set(manual_policy) - {"trusted", "allow_unknown_quota"}
        if unknown_policy_keys:
            return None, f"Request contains unrecognized manual policy keys: {sorted(unknown_policy_keys)}"
        if "trusted" in manual_policy and not isinstance(manual_policy["trusted"], bool):
            return None, "Request 'manual_policy.trusted' must be boolean"
        if "allow_unknown_quota" in manual_policy and not isinstance(manual_policy["allow_unknown_quota"], bool):
            return None, "Request 'manual_policy.allow_unknown_quota' must be boolean"
    normalized = {
        "capability": capability,
        "allowed_ids": allowed_ids_set,
        "required_permissions": perms_set,
        "data_scope": req_scopes,
        "model_lock": model_lock,
        "manual_policy": manual_policy or {},
    }
    return normalized, None


def _sort_key(route: Dict[str, Any]) -> Tuple[float, str]:
    """Sort key for deterministic candidate ordering: priority then id."""
    p = route.get("priority", 0)
    if p is None or isinstance(p, bool) or not isinstance(p, (int, float)) or not math.isfinite(p):
        p = 0.0
    else:
        p = float(p)

    rid = route.get("id", "")
    if rid is None or not isinstance(rid, str):
        rid = ""
    return (p, rid)


def select_route(
    routes: Any,
    request: Any,
    now: Any,
    max_age: Any = 60,
) -> Dict[str, Any]:
    """Pure deterministic route-policy selector.

    Args:
        routes: Collection of route records containing id, provider, model,
            capabilities, permissions, data_scopes, quota_scope_id, health, priority.
        request: Dict with capability, allowed_ids, required_permissions, data_scope,
            and optional model_lock.
        now: Finite numeric timestamp representing the current time.
        max_age: Finite non-negative numeric TTL in seconds for health freshness (default 60).

    Returns:
        Dict with:
            route: Selected route record or None.
            candidates: List of eligible route records stably ordered by priority then id.
            exclusions: List of structured, non-secret exclusion records classified by reason.
    """
    # 0a. Validate timestamp and TTL arguments
    if not _is_finite_num(now):
        return {
            "route": None,
            "candidates": [],
            "exclusions": [{
                "route_id": None,
                "reason": "invalid_request",
                "detail": f"Parameter 'now' must be a finite number: {now!r}",
            }],
        }

    if not _is_finite_num(max_age) or max_age < 0:
        return {
            "route": None,
            "candidates": [],
            "exclusions": [{
                "route_id": None,
                "reason": "invalid_request",
                "detail": f"Parameter 'max_age' must be a non-negative finite number: {max_age!r}",
            }],
        }

    # 0b. Validate request structurally and fail safely
    norm_req, req_err = _validate_request(request)
    if req_err is not None:
        return {
            "route": None,
            "candidates": [],
            "exclusions": [{
                "route_id": None,
                "reason": "invalid_request",
                "detail": req_err,
            }],
        }

    # 0c. Validate routes collection
    if routes is None or isinstance(routes, (str, bytes)) or not isinstance(routes, (list, tuple, set, frozenset)):
        return {
            "route": None,
            "candidates": [],
            "exclusions": [],
        }

    # 0d. Pre-calculate exhausted quota scopes across all routes.
    # An exhausted quota-scope exclusion applies across every candidate sharing that scope.
    # Note: A stale exhaustion observation does not poison the scope (handled by route_health).
    exhausted_scopes: Set[str] = set()
    for r in routes:
        if not isinstance(r, dict):
            continue
        h = r.get("health")
        if not isinstance(h, dict):
            continue
        try:
            state = route_health(h, now, max_age=max_age)
        except Exception:
            continue
        if state == "quota_exhausted":
            q = h.get("quota") if isinstance(h, dict) else None
            scope = (q.get("scope_id") if isinstance(q, dict) else None) or r.get("quota_scope_id")
            if isinstance(scope, str) and scope.strip():
                exhausted_scopes.add(scope)

    eligible_candidates: List[Dict[str, Any]] = []
    exclusions: List[Dict[str, Any]] = []

    # Evaluate each route strictly following the required filter order
    for r in routes:
        # Route record structure validation
        if not isinstance(r, dict):
            exclusions.append({
                "route_id": None,
                "reason": "malformed_route",
                "detail": "Route record must be a dictionary",
            })
            continue

        route_id = r.get("id")
        if not isinstance(route_id, str) or not route_id.strip() or "\0" in route_id:
            exclusions.append({
                "route_id": route_id if isinstance(route_id, str) else None,
                "provider": r.get("provider"),
                "reason": "malformed_route",
                "detail": "Route missing valid non-empty string 'id'",
            })
            continue

        provider = r.get("provider") if isinstance(r.get("provider"), str) else None

        # 1. allowed id
        if route_id not in norm_req["allowed_ids"]:
            exclusions.append({
                "route_id": route_id,
                "provider": provider,
                "reason": "allowed_id_mismatch",
                "detail": f"Route '{route_id}' is not in allowed_ids",
            })
            continue

        # 2. capability
        caps = r.get("capabilities")
        if not isinstance(caps, (list, tuple, set, frozenset)) or norm_req["capability"] not in caps:
            exclusions.append({
                "route_id": route_id,
                "provider": provider,
                "reason": "capability_mismatch",
                "detail": f"Route '{route_id}' does not provide required capability '{norm_req['capability']}'",
            })
            continue

        # 3. required permission subset (route must contain all)
        raw_perms = r.get("permissions")
        route_perms = _string_set(raw_perms)
        if not norm_req["required_permissions"].issubset(route_perms):
            missing_perms = sorted(list(norm_req["required_permissions"] - route_perms))
            exclusions.append({
                "route_id": route_id,
                "provider": provider,
                "reason": "permission_denied",
                "detail": f"Route '{route_id}' lacks required permissions: {missing_perms}",
            })
            continue

        # 4. exact requested data-scope subset
        raw_scopes = r.get("data_scopes")
        if isinstance(raw_scopes, (list, tuple, set, frozenset)):
            route_scopes = _string_set(raw_scopes)
        elif isinstance(raw_scopes, str):
            route_scopes = {raw_scopes}
        else:
            route_scopes = set()

        # Reject wildcard / fuzzy elements in route scopes when matching exact requested scope
        if not norm_req["data_scope"].issubset(route_scopes):
            missing_scopes = sorted(list(norm_req["data_scope"] - route_scopes))
            exclusions.append({
                "route_id": route_id,
                "provider": provider,
                "reason": "data_scope_mismatch",
                "detail": f"Route '{route_id}' does not cover requested data scope(s): {missing_scopes}",
            })
            continue

        # 5. health is fresh and ready
        h = r.get("health")
        if not isinstance(h, dict):
            exclusions.append({
                "route_id": route_id,
                "provider": provider,
                "reason": "health_error",
                "detail": f"Route '{route_id}' health snapshot is missing or not a dictionary",
            })
            continue

        try:
            state = route_health(h, now, max_age=max_age)
        except Exception:
            exclusions.append({
                "route_id": route_id,
                "provider": provider,
                "reason": "health_error",
                "detail": f"Route '{route_id}' health evaluation failed",
            })
            continue

        manual_unknown = (
            state == "unknown" and
            norm_req["manual_policy"].get("trusted") is True and
            norm_req["manual_policy"].get("allow_unknown_quota") is True and
            h.get("availability") == "available" and
            h.get("identity_verified") is True and
            not h.get("windows") and h.get("quota") is None
        )
        if state != "ready" and not manual_unknown:
            reason_map = {
                "quota_exhausted": "quota_exhausted",
                "stale": "health_stale",
                "unavailable": "health_unavailable",
                "auth_required": "health_auth_required",
                "unknown": "health_unknown",
            }
            exclusions.append({
                "route_id": route_id,
                "provider": provider,
                "reason": reason_map.get(state, "health_unknown"),
                "detail": f"Route '{route_id}' health status is '{state}' (not ready)",
            })
            continue

        # 6. a nonempty matching quota_scope_id
        r_scope = r.get("quota_scope_id")
        if not isinstance(r_scope, str) or not r_scope.strip():
            exclusions.append({
                "route_id": route_id,
                "provider": provider,
                "reason": "missing_quota_scope",
                "detail": f"Route '{route_id}' missing valid non-empty quota_scope_id",
            })
            continue

        q = h.get("quota")
        usage_windows = h.get("windows")
        matching_window_scope = (
            isinstance(usage_windows, list) and bool(usage_windows) and
            (h.get("account_pool_id") == r_scope or h.get("quota_scope_id") == r_scope)
        )
        if not ((isinstance(q, dict) and q.get("scope_id") == r_scope) or matching_window_scope or manual_unknown):
            exclusions.append({
                "route_id": route_id,
                "provider": provider,
                "reason": "quota_scope_mismatch",
                "detail": (
                    f"Route '{route_id}' quota_scope_id '{r_scope}' does not match health "
                    f"quota scope_id '{q.get('scope_id') if isinstance(q, dict) else None}'"
                ),
            })
            continue

        if r_scope in exhausted_scopes:
            exclusions.append({
                "route_id": route_id,
                "provider": provider,
                "reason": "quota_scope_exhausted",
                "detail": f"Shared quota scope '{r_scope}' is exhausted by a candidate sharing this scope",
            })
            continue

        # Antigravity provider invariant: must use exactly gemini-3.8-flash-high
        if provider == "antigravity" and r.get("model") != "gemini-3.8-flash-high":
            exclusions.append({
                "route_id": route_id,
                "provider": provider,
                "reason": "antigravity_model_requirement",
                "detail": (
                    f"Antigravity routes must use exactly 'gemini-3.8-flash-high', got '{r.get('model')}'"
                ),
            })
            continue

        # 7. explicit model_lock
        model_lock = norm_req["model_lock"]
        if model_lock is not None and r.get("model") != model_lock:
            exclusions.append({
                "route_id": route_id,
                "provider": provider,
                "reason": "model_lock_mismatch",
                "detail": (
                    f"Route '{route_id}' model '{r.get('model')}' does not match requested "
                    f"model_lock '{model_lock}'"
                ),
            })
            continue

        # Route passed all 7 filter rules
        eligible_candidates.append(r)

    # Stably order candidates by priority then id
    candidates = sorted(eligible_candidates, key=_sort_key)
    public_candidates = [_public_route(route) for route in candidates]

    return {
        "route": public_candidates[0] if public_candidates else None,
        "candidates": public_candidates,
        "exclusions": exclusions,
    }


# ---------------------------------------------------------------------------
# Economics-aware selection (kept separate from the frozen v1 return shape).

JEV_ENDPOINT = "https://openrouter.ai/api/alpha/decisions"
JEV_MODEL = "~typesafe/jev-latest"
ECONOMICS_POLICY_VERSION = "prism-economics-v1"


def _number(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


def _policy_value(request, policy, key, default=None):
    if isinstance(policy, dict) and key in policy:
        return policy[key]
    return request.get(key, default) if isinstance(request, dict) else default


def _quality(route, task_class):
    value = route.get("quality_score", route.get("quality"))
    if isinstance(value, dict):
        value = value.get(task_class) if task_class else value.get("default")
    if not _number(value):
        evidence = route.get("measured", route.get("metrics"))
        if isinstance(evidence, dict):
            value = evidence.get("quality", evidence.get("quality_score"))
    return float(value) if _number(value) else None


def _metric(route, names, task_class=None):
    for name in names:
        value = route.get(name)
        if _number(value):
            return float(value)
    evidence = route.get("measured", route.get("metrics"))
    if isinstance(evidence, dict):
        for name in names:
            value = evidence.get(name)
            if _number(value):
                return float(value)
    # Retained local evidence is already normalized by WorkerEvidence.  Sum
    # compatible total effort/cost instead of averaging unrelated benchmarks.
    records = route.get("evidence", route.get("worker_evidence"))
    if isinstance(records, (list, tuple)):
        values = []
        currencies = set()
        for record in records:
            if not isinstance(record, dict):
                continue
            if task_class is not None and record.get("task_class") not in (None, task_class):
                continue
            if any(name in names for name in ("cost", "total_cost", "measured_total_cost",
                                              "expected_total_cost")):
                currency = record.get("cost_currency", route.get("cost_currency"))
                if currency is not None:
                    currencies.add(currency)
            value = None
            for name in names:
                if _number(record.get(name)):
                    value = float(record[name])
                    break
            if value is not None:
                values.append(value)
        if values and len(currencies) <= 1:
            return sum(values)
    return None


def _cost_currency(route):
    currency = route.get("cost_currency", route.get("currency"))
    return currency if isinstance(currency, str) and currency.strip() else None


def _economic_public_route(route, quality, cost, duration, uncertainty):
    result = _public_route(route)
    if isinstance(route.get("account_pool_id"), str):
        result["account_pool_id"] = route["account_pool_id"]
    # These fields are measurements, never credentials or provider payloads.
    result.update({"quality": quality, "measured_total_cost": cost,
                   "measured_total_time": duration, "uncertainty": uncertainty})
    return result


def _unknown_quota_allowed(request, policy):
    manual = _policy_value(request, policy, "manual_policy", {})
    if not isinstance(manual, dict):
        manual = {}
    trusted = manual.get("trusted") is True or _policy_value(request, policy, "trusted_manual", False) is True
    return trusted and manual.get("allow_unknown_quota") is True


def _base_request(request, policy):
    if not isinstance(request, dict):
        return request
    base = {key: request[key] for key in
            ("capability", "allowed_ids", "required_permissions", "data_scope", "model_lock")
            if key in request}
    if _unknown_quota_allowed(request, policy):
        base["manual_policy"] = {"trusted": True, "allow_unknown_quota": True}
    return base


def _windows_budget_reason(route, policy):
    health = route.get("health")
    windows = health.get("windows") if isinstance(health, dict) else None
    quota_budgeted = _policy_value({}, policy, "quota_budgeted", True)
    if not windows or quota_budgeted is False:
        return None
    remaining = []
    for window in windows:
        value = window.get("remaining") if isinstance(window, dict) else None
        limit = window.get("limit") if isinstance(window, dict) else None
        if not _number(value) or not _number(limit) or limit <= 0:
            return "quota_unknown"
        remaining.append(float(value) / float(limit))
    minimum = min(remaining) if remaining else None
    threshold = _policy_value({}, policy, "min_remaining_ratio", None)
    if threshold is not None:
        if not _number(threshold) or threshold < 0 or threshold > 1:
            return "quota_policy_invalid"
        if minimum is not None and minimum < threshold:
            return "quota_budget_exceeded"
    return None


def select_route_economic(routes, request, now, max_age=60, *, policy=None, evidence=None, jev=None):
    """Select a route after policy/health/quality/cost/time filters.

    The frozen :func:`select_route` remains the compatibility API.  This
    function returns an expanded explanation and never aggregates provider
    currencies or treats missing measurements as zero.
    """
    policy = policy if isinstance(policy, dict) else {}
    base = select_route(routes, _base_request(request, policy), now, max_age=max_age)
    route_by_id = {route.get("id"): route for route in routes if isinstance(route, dict)}
    exclusions = list(base.get("exclusions", []))
    accepted = []
    task_class = _policy_value(request, policy, "task_class", None)
    quality_floor = _policy_value(request, policy, "quality_floor", None)
    max_cost = _policy_value(request, policy, "max_cost", _policy_value(request, policy, "max_budget", None))
    max_time = _policy_value(request, policy, "max_time", None)
    allow_unknown_measurements = _policy_value(request, policy, "allow_unknown_measurements", False) is True
    currency = _policy_value(request, policy, "budget_currency", None)

    for public in base.get("candidates", []):
        route_id = public.get("id")
        route = route_by_id.get(route_id)
        if route is None:
            continue
        reason = _windows_budget_reason(route, policy)
        if reason is not None:
            exclusions.append({"route_id": route_id, "provider": route.get("provider"),
                               "reason": reason, "detail": "one or more usage windows is outside the trusted budget"})
            continue
        quality = _quality(route, task_class)
        if quality_floor is not None:
            if not _number(quality_floor):
                exclusions.append({"route_id": route_id, "provider": route.get("provider"),
                                   "reason": "quality_policy_invalid", "detail": "quality floor is not finite"})
                continue
            if quality is None:
                exclusions.append({"route_id": route_id, "provider": route.get("provider"),
                                   "reason": "quality_unknown", "detail": "no comparable quality evidence"})
                continue
            if quality < float(quality_floor):
                exclusions.append({"route_id": route_id, "provider": route.get("provider"),
                                   "reason": "quality_below_floor", "detail": "measured quality is below the task floor"})
                continue
        cost = _metric(route, ("measured_total_cost", "total_cost", "expected_total_cost", "cost"), task_class)
        duration = _metric(route, ("measured_total_time", "total_time", "expected_total_time", "time"), task_class)
        if currency is not None and _cost_currency(route) not in (None, currency):
            cost = None
        if max_cost is not None:
            if not _number(max_cost):
                exclusions.append({"route_id": route_id, "provider": route.get("provider"),
                                   "reason": "budget_policy_invalid", "detail": "cost budget is not finite"})
                continue
            if cost is None and not allow_unknown_measurements:
                exclusions.append({"route_id": route_id, "provider": route.get("provider"),
                                   "reason": "cost_unknown", "detail": "measured total cost is unavailable"})
                continue
            if cost is not None and cost > float(max_cost):
                exclusions.append({"route_id": route_id, "provider": route.get("provider"),
                                   "reason": "budget_exceeded", "detail": "measured total cost exceeds policy"})
                continue
        if max_time is not None:
            if not _number(max_time):
                exclusions.append({"route_id": route_id, "provider": route.get("provider"),
                                   "reason": "time_policy_invalid", "detail": "time budget is not finite"})
                continue
            if duration is None and not allow_unknown_measurements:
                exclusions.append({"route_id": route_id, "provider": route.get("provider"),
                                   "reason": "time_unknown", "detail": "measured total time is unavailable"})
                continue
            if duration is not None and duration > float(max_time):
                exclusions.append({"route_id": route_id, "provider": route.get("provider"),
                                   "reason": "time_budget_exceeded", "detail": "measured total time exceeds policy"})
                continue
        uncertainty = "measured" if quality is not None or cost is not None or duration is not None else "cold_start"
        accepted.append((route, quality, cost, duration, uncertainty))

    def ranking(item):
        route, quality, cost, duration, _ = item
        priority = route.get("priority", 0)
        if not _number(priority):
            priority = 0.0
        # Missing evidence sorts after comparable measurements.  It remains
        # explicitly unknown in the result and never becomes a fabricated 0.
        return (0 if quality is not None else 1,
                -(quality if quality is not None else 0.0),
                0 if cost is not None else 1, cost if cost is not None else 0.0,
                0 if duration is not None else 1, duration if duration is not None else 0.0,
                float(priority), str(route.get("id", "")))

    accepted.sort(key=ranking)
    public_candidates = [_economic_public_route(*item) for item in accepted]
    selected = public_candidates[0] if public_candidates else None
    reason = ("quality_then_measured_total_cost_time_priority" if selected is not None
              else "no_route_satisfies_policy")
    if jev is not None and accepted:
        ids = [item[0].get("id") for item in accepted]
        try:
            advice = jev.decide(ids, {"task_class": task_class, "capability": request.get("capability")},
                                fallback_id=ids[0])
        except Exception:
            advice = {"status": "fallback", "choice": ids[0], "fallback_reason": "decision_adapter_error"}
        choice = advice.get("choice") if isinstance(advice, dict) else None
        if choice in ids:
            selected = next(item for item in public_candidates if item.get("id") == choice)
            reason = "jev_decision" if advice.get("status") == "accepted" else "jev_fallback_deterministic"
    refs = []
    if isinstance(evidence, dict):
        refs = sorted(str(key) for key in evidence if isinstance(key, str))
    return {
        "route": selected,
        "candidates": public_candidates,
        "exclusions": exclusions,
        "reason": reason,
        "excluded_candidates": exclusions,
        "evidence_refs": refs,
        "policy_version": _policy_value(request, policy, "policy_version", ECONOMICS_POLICY_VERSION),
        "uncertainty": selected.get("uncertainty") if selected else "unknown",
    }


select_route_with_economics = select_route_economic
select_route_explained = select_route_economic


@dataclass(frozen=True)
class RoutingDecision:
    """Small typed view for controller callers that prefer attributes."""

    route_id: Optional[str]
    reason: str
    excluded_candidates: tuple
    evidence_refs: tuple
    policy_version: str = ECONOMICS_POLICY_VERSION

    def to_dict(self):
        return {"route_id": self.route_id, "reason": self.reason,
                "excluded_candidates": list(self.excluded_candidates),
                "evidence_refs": list(self.evidence_refs),
                "policy_version": self.policy_version}


def _deterministic_choice(candidate_ids, fallback_id=None):
    ids = [item for item in candidate_ids if isinstance(item, str) and item]
    if fallback_id in ids:
        return fallback_id
    return sorted(ids)[0] if ids else None


class JevDecisionAdapter:
    """Optional decision-only Jev boundary.

    The adapter does not own permissions, native execution, retries, or
    billing.  A caller and explicit positive budget policy are required before
    one injected call is made.
    """

    endpoint = JEV_ENDPOINT
    model = JEV_MODEL

    def __init__(self, caller=None, budget_policy=None, *, endpoint=JEV_ENDPOINT,
                 model=JEV_MODEL, timeout=5):
        self.caller = caller
        self.budget_policy = budget_policy
        self.endpoint = endpoint
        self.model = model
        self.timeout = timeout

    def _budget_available(self):
        policy = self.budget_policy
        if policy is None:
            return False
        if _number(policy):
            return float(policy) > 0
        if not isinstance(policy, dict):
            return False
        if policy.get("enabled") is False:
            return False
        for key in ("remaining", "max_cost", "budget"):
            if key in policy:
                value = policy[key]
                return _number(value) and float(value) > 0
        return False

    def decide(self, candidate_ids, features=None, *, fallback_id=None):
        ids = list(candidate_ids) if isinstance(candidate_ids, (list, tuple, set, frozenset)) else []
        ids = [item for item in ids if isinstance(item, str) and item]
        fallback = _deterministic_choice(ids, fallback_id)
        if not ids:
            return {"status": "fallback", "choice": None,
                    "fallback_reason": "no_eligible_candidates", "decision_only": True}
        if self.caller is None:
            return {"status": "fallback", "choice": fallback,
                    "fallback_reason": "caller_not_configured", "decision_only": True}
        if not self._budget_available():
            return {"status": "fallback", "choice": fallback,
                    "fallback_reason": "budget_blocked", "decision_only": True,
                    "endpoint": self.endpoint, "model": self.model}
        payload = {"model": self.model, "candidate_ids": list(ids),
                   "features": features if isinstance(features, dict) else {}}
        try:
            # A TypeError after an external request is ambiguous.  Retrying
            # without the timeout can double-charge a decision provider, so
            # callers must accept the bounded keyword explicitly.
            response = self.caller(self.endpoint, payload, timeout=self.timeout)
            if not isinstance(response, dict):
                raise ValueError("decision response must be an object")
            choice = response.get("choice", response.get("selected_candidate_id", response.get("selected")))
            if choice not in ids:
                raise ValueError("decision choice is not eligible")
            distribution = response.get("probabilities", response.get("distribution"))
            if not isinstance(distribution, dict):
                raise ValueError("decision probabilities must be an object")
            cleaned = {}
            for key, value in distribution.items():
                if key not in ids or not _number(value) or value < 0 or value > 1:
                    raise ValueError("decision probability is malformed or ineligible")
                cleaned[key] = value
            return {"status": "accepted", "choice": choice,
                    "probabilities": cleaned, "raw_distribution": cleaned,
                    "decision_only": True, "authority": False,
                    "native_execution": False, "endpoint": self.endpoint,
                    "model": self.model}
        except Exception:
            return {"status": "fallback", "choice": fallback,
                    "fallback_reason": "decision_outage_or_malformed_response",
                    "decision_only": True, "authority": False,
                    "native_execution": False, "endpoint": self.endpoint,
                    "model": self.model}


def jev_decision(candidate_ids, features=None, *, caller=None, budget_policy=None,
                 fallback_id=None, timeout=5):
    """Convenience wrapper for the injected, bounded decision adapter."""
    return JevDecisionAdapter(caller, budget_policy, timeout=timeout).decide(
        candidate_ids, features, fallback_id=fallback_id)


JevAdapter = JevDecisionAdapter
JevRouter = JevDecisionAdapter
call_jev = jev_decision
