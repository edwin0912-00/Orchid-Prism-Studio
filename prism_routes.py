"""Account-aware, read-only Prism route catalog.

The catalog owns observation and recommendation only.  It never starts a
provider run.  Provider health is collected through the existing normalizer;
SQLite is used only for usage receipts, local evidence, and active allocation
census.
"""

from __future__ import annotations

import copy
import hashlib
import inspect
import json
import math
import os
import time
from typing import Any, Callable, Mapping
import urllib.request

from health import route_health
from provider_health import UsageStore, collect
from routing import JEV_ENDPOINT, JEV_MODEL, select_route_economic


POLICY_VERSION = "prism-route-catalog-v1"
DEFAULT_MAX_AGE = 60.0
ACTIVE_STATES = ("dispatching", "running", "waiting_on_approval", "needs_reconcile")
_SECRET_PARTS = ("token", "secret", "password", "authorization", "cookie", "api_key", "apikey", "credential")


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip()) and "\0" not in value


def _hash_json(value: Any) -> str:
    body = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(body).hexdigest()


def _profile_scope(provider: str, profile: Any) -> str | None:
    if not _text(profile):
        return None
    digest = hashlib.sha256(str(profile).encode("utf-8")).hexdigest()[:16]
    return f"{provider}:profile:{digest}"


def _safe_value(value: Any) -> Any:
    """Bound JSON-like values while dropping credential-shaped keys."""
    if isinstance(value, Mapping):
        result = {}
        for key, item in value.items():
            name = str(key)
            lower = name.lower()
            if lower in _SECRET_PARTS or any(
                lower.endswith("_" + part) or lower.startswith(part + "_") for part in _SECRET_PARTS
            ):
                continue
            result[name] = _safe_value(item)
        return result
    if isinstance(value, (list, tuple)):
        return [_safe_value(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _collection(value: Any) -> set[str]:
    if _text(value):
        return {value}
    if isinstance(value, (list, tuple, set, frozenset)):
        return {item for item in value if _text(item)}
    return set()


def _priority(value: Any) -> float:
    return float(value) if _finite(value) else 0.0


def _scope_values(route: Mapping[str, Any]) -> set[str]:
    for key in ("project_scopes", "projects", "project_scope", "project_ids"):
        if key in route:
            return _collection(route.get(key))
    return set()


def _request_scope(request: Mapping[str, Any]) -> str | None:
    for key in ("project_scope", "project_id", "project"):
        value = request.get(key)
        if _text(value):
            return value
    project = request.get("project")
    if isinstance(project, Mapping):
        for key in ("scope", "scope_id", "id", "project_id"):
            if _text(project.get(key)):
                return project[key]
    return None


def _public_snapshot(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    """Keep usage evidence while omitting raw profile/account/provider output."""
    allowed = {
        "provider", "account_pool_id", "profile_scope_id", "quota_scope_id", "identity_verified",
        "availability", "ordinary_usage_allowed", "credits", "windows", "quota", "checked_at",
        "source", "confidence", "usage_state", "quota_reason", "observed", "capabilities", "state",
        "model_access", "available_models", "model_access_reason", "reason",
    }
    value = {key: copy.deepcopy(snapshot[key]) for key in allowed if key in snapshot}
    if isinstance(value.get("credits"), Mapping):
        value["credits"] = {
            key: value["credits"][key] for key in ("has_credits", "unlimited", "balance_known")
            if key in value["credits"]
        }
    identity = snapshot.get("identity")
    if isinstance(identity, Mapping):
        value["identity"] = {
            key: copy.deepcopy(identity[key]) for key in ("account_id_hash", "source") if key in identity
        }
    value.pop("profile", None)
    value.pop("profile_id", None)
    value.pop("raw_usage", None)
    return _safe_value(value)


def _snapshot_from_probe(route: Mapping[str, Any], probe: Any, now: float) -> dict[str, Any]:
    """Normalize a direct snapshot returned by a test/native adapter."""
    if not isinstance(probe, Mapping):
        raise ValueError("native probe must return an object")
    snapshot = copy.deepcopy(dict(probe))
    snapshot["provider"] = route.get("provider")
    if not _finite(snapshot.get("checked_at")):
        raise ValueError("native probe timestamp is required")
    profile = snapshot.get("profile_id", snapshot.get("profile"))
    snapshot["profile_scope_id"] = snapshot.get("profile_scope_id") or _profile_scope(
        str(route.get("provider") or "unknown"), profile
    )
    snapshot["account_pool_id"] = snapshot.get("account_pool_id") if _text(snapshot.get("account_pool_id")) else None
    if snapshot["account_pool_id"]:
        snapshot["quota_scope_id"] = snapshot["account_pool_id"]
    windows = snapshot.get("windows")
    if isinstance(windows, list):
        snapshot["windows"] = [
            {key: copy.deepcopy(row[key]) for key in (
                "window_id", "kind", "model_scope", "used", "remaining", "limit", "reset_at",
                "checked_at", "source", "confidence"
            ) if key in row}
            for row in windows if isinstance(row, Mapping)
        ]
    snapshot["state"] = route_health(snapshot, now)
    return snapshot


def _unknown_snapshot(route: Mapping[str, Any], now: float, reason: str) -> dict[str, Any]:
    provider = route.get("provider") if _text(route.get("provider")) else "unknown"
    profile_scope = _profile_scope(provider, route.get("profile"))
    return {
        "provider": provider,
        "profile_scope_id": profile_scope,
        "account_pool_id": None,
        "quota_scope_id": profile_scope,
        "identity_verified": None,
        "availability": "unknown",
        "windows": [],
        "quota": None,
        "checked_at": now,
        "probe_error": reason,
        "state": "unknown",
    }


def _callback_argument(callback: Callable[..., Any], route: Mapping[str, Any]) -> Any:
    """Choose the legacy provider argument without invoking a probe twice."""
    try:
        parameters = list(inspect.signature(callback).parameters.values())
    except (TypeError, ValueError):
        return route
    first = next((item for item in parameters if item.kind in (item.POSITIONAL_ONLY, item.POSITIONAL_OR_KEYWORD)), None)
    if first and first.name.casefold() in {"provider", "provider_id", "runtime"}:
        return route.get("provider")
    return route


class RouteCatalog:
    """Fresh route observations plus deterministic, non-executing advice."""

    def __init__(self, store: Any, routes: Any, native_probe: Callable[..., Any] | Mapping[str, Any] | None,
                 policy: Mapping[str, Any] | None = None):
        if store is not None and not hasattr(store, "connect"):
            raise TypeError("store must provide connect()")
        if routes is None or isinstance(routes, (str, bytes)):
            raise TypeError("routes must be a collection")
        self.store = store
        self.routes = [copy.deepcopy(route) for route in routes if isinstance(route, Mapping)]
        self.native_probe = native_probe
        self.policy = dict(policy) if isinstance(policy, Mapping) else {}
        self._observed: dict[str, dict[str, Any]] = {}
        self._last_refresh = None

    @property
    def policy_version(self) -> str:
        return str(self.policy.get("policy_version") or POLICY_VERSION)

    def _probe(self, route: Mapping[str, Any]) -> dict[str, Any]:
        now = time.time()
        provider = route.get("provider")
        if not _text(provider):
            return _unknown_snapshot(route, now, "provider_missing")
        try:
            if self.native_probe is None:
                return collect(provider)
            if isinstance(self.native_probe, Mapping):
                callback = self.native_probe.get(route.get("id"), self.native_probe.get(provider))
                if callback is None:
                    return _unknown_snapshot(route, now, "probe_not_configured")
                raw = callback(route) if callable(callback) else callback
            else:
                raw = self.native_probe(_callback_argument(self.native_probe, route))
            if isinstance(raw, Mapping) and (
                "state" in raw or "profile_scope_id" in raw or "quota_scope_id" in raw
            ) and "raw_usage" not in raw:
                return _snapshot_from_probe(route, raw, now)
            # provider_health.collect owns the native usage schema and identity hashing.
            return collect(provider, native_probe=lambda _: raw)
        except Exception:
            return _unknown_snapshot(route, now, "probe_failed")

    def _record_usage(self, snapshot: Mapping[str, Any]) -> list[str]:
        if self.store is None:
            return []
        value = _public_snapshot(snapshot)
        # UsageStore requires a non-secret profile identifier; the hashed scope is sufficient.
        value.setdefault("profile_id", value.get("profile_scope_id"))
        if not isinstance(value.get("windows"), list) or not value["windows"]:
            # Keep an explicit unknown receipt without inventing a quota value.
            value.setdefault("window_id", "unknown")
        if not _text(value.get("profile_id")):
            return []
        try:
            usage = UsageStore(self.store)
            saved = usage.record(value)
        except Exception:
            return []
        rows = saved if isinstance(saved, list) else [saved]
        return [f"usage:{row['id']}" for row in rows if isinstance(row, Mapping) and _text(row.get("id"))]

    def _evidence(self, route: Mapping[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
        if self.store is None or not (_text(route.get("id")) and _text(route.get("model")) and _text(route.get("effort"))):
            return [], []
        try:
            with self.store.connect() as db:
                exists = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='prism_worker_evidence'"
                ).fetchone()
                if exists is None:
                    return [], []
                rows = db.execute("SELECT * FROM prism_worker_evidence ORDER BY observed_at ASC,id ASC").fetchall()
        except Exception:
            return [], []
        result, refs = [], []
        for row in rows:
            try:
                evidence = json.loads(row["evidence_json"])
            except (TypeError, ValueError, KeyError):
                continue
            if not isinstance(evidence, Mapping):
                continue
            if evidence.get("route_id") != route.get("id") or evidence.get("model") != route.get("model"):
                continue
            if evidence.get("effort") != route.get("effort"):
                continue
            if not (evidence.get("local") is True or evidence.get("evidence_layer") == "local_accepted"):
                continue
            item = {
                "id": row["id"], "source_hash": row["source_hash"], "observed_at": row["observed_at"],
                "route_id": route["id"], "model": route["model"], "effort": route["effort"],
                "accepted_count": evidence.get("accepted_count", 0),
                "failed_count": evidence.get("failed_count", 0),
            }
            result.append(item)
            refs.append(f"worker:{row['id']}")
        return result, refs

    def refresh(self, now: float | None = None) -> list[dict[str, Any]]:
        now = time.time() if now is None else now
        if not _finite(now):
            raise ValueError("now must be finite")
        # Native probes stamp their own completion time. Judge each result on the
        # request clock advanced by the time spent probing, so a slow but fresh
        # probe is not mistaken for a timestamp from the future.
        started = time.monotonic()
        observations: dict[str, dict[str, Any]] = {}
        for index, route in enumerate(self.routes):
            route_id = route.get("id") if _text(route.get("id")) else f"<route:{index}>"
            snapshot = self._probe(route)
            public_snapshot = _public_snapshot(snapshot)
            state = route_health(snapshot, now + (time.monotonic() - started), self.max_age)
            public_snapshot["state"] = state
            usage_refs = self._record_usage(snapshot)
            probe_ref = f"probe:{route_id}:{_hash_json(public_snapshot)}"
            evidence, evidence_refs = self._evidence(route)
            observations[route_id] = {
                "route": copy.deepcopy(dict(route)), "health": snapshot, "public_health": public_snapshot,
                "state": state, "probe_ref": probe_ref, "evidence": evidence,
                "evidence_refs": [probe_ref, *usage_refs, *evidence_refs],
            }
        self._observed = observations
        self._last_refresh = now + (time.monotonic() - started)
        return self.route_snapshot()

    @property
    def max_age(self) -> float:
        value = self.policy.get("max_age", self.policy.get("health_ttl", DEFAULT_MAX_AGE))
        return float(value) if _finite(value) and value >= 0 else DEFAULT_MAX_AGE

    def route_snapshot(self) -> list[dict[str, Any]]:
        result = []
        for item in self._observed.values():
            route = item["route"]
            health = item["public_health"]
            result.append(self._safe_route(route, item, health))
        return copy.deepcopy(result)

    def _safe_route(self, route: Mapping[str, Any], observation: Mapping[str, Any], health: Mapping[str, Any]) -> dict[str, Any]:
        fields = (
            "id", "provider", "model", "effort", "priority", "capabilities", "permissions", "data_scopes",
            "project_scopes", "projects", "project_scope", "billing_mode", "trusted", "enabled",
        )
        value = {key: copy.deepcopy(route[key]) for key in fields if key in route}
        value.update({
            "account_pool_id": health.get("account_pool_id"),
            "profile_scope_id": health.get("profile_scope_id"),
            "quota_scope_id": health.get("quota_scope_id"),
            "windows": copy.deepcopy(health.get("windows", [])),
            "freshness": {
                "checked_at": health.get("checked_at"),
                "age": (self._last_refresh - health["checked_at"])
                if _finite(self._last_refresh) and _finite(health.get("checked_at")) else None,
                "max_age": self.max_age,
                "state": observation["state"],
            },
            "health": copy.deepcopy(dict(health)),
            "evidence_refs": list(observation.get("evidence_refs", [])),
            "worker_evidence": copy.deepcopy(observation.get("evidence", [])),
            "reason": health.get("reason"),
        })
        return _safe_value(value)

    def safe_routes(self, now: float | None = None) -> list[dict[str, Any]]:
        self.refresh(now)
        return self._available_safe(self.route_snapshot())

    def _available_safe(self, routes: list[dict[str, Any]]) -> list[dict[str, Any]]:
        active, _ = self._active_pool_counts()
        ready = []
        for item in routes:
            if item.get("freshness", {}).get("state") != "ready":
                continue
            pool = item.get("account_pool_id") or item.get("profile_scope_id")
            if _text(pool) and active.get(pool, 0) >= self._pool_limit(pool):
                continue
            ready.append(item)
        return self._deduplicate_safe(ready)

    def _deduplicate_safe(self, routes: list[dict[str, Any]]) -> list[dict[str, Any]]:
        chosen: dict[str, str] = {}
        result = []
        for route in sorted(routes, key=lambda item: (_priority(item.get("priority")), str(item.get("id", "")))):
            pool = route.get("account_pool_id")
            worker_key = (pool, route.get('model'), route.get('effort'))
            if _text(pool) and worker_key in chosen:
                continue
            if _text(pool):
                chosen[worker_key] = str(route.get("id"))
            result.append(route)
        return result

    def _active_pool_counts(self) -> tuple[dict[str, int], list[str]]:
        counts: dict[str, int] = {}
        refs: list[str] = []
        if self.store is None:
            return counts, refs
        profile_pools = {(item['route'].get('provider'), item['route'].get('profile')):
                         item['health'].get('account_pool_id') or item['health'].get('profile_scope_id')
                         for item in self._observed.values()}
        try:
            with self.store.connect() as db:
                tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                sessions = []
                session_ids = set()
                if "native_sessions" in tables:
                    sessions = db.execute(
                        "SELECT id,active_attempt_id,account_pool_id,profile,handle_json FROM native_sessions "
                        "WHERE active_attempt_id IS NOT NULL"
                    ).fetchall()
                for row in sessions:
                    handle = {}
                    try:
                        handle = json.loads(row["handle_json"] or "{}")
                    except (TypeError, ValueError):
                        pass
                    pool = (row["account_pool_id"] or handle.get("account_pool_id") or handle.get("profile_scope_id")
                            or profile_pools.get((handle.get('runtime'), row['profile'])))
                    if _text(pool):
                        counts[pool] = counts.get(pool, 0) + 1
                    session_ids.add(row["id"])
                active_attempt_ids = {row["active_attempt_id"] for row in sessions if row["active_attempt_id"]}
                if sessions:
                    refs.append("sqlite:native_sessions")
                if "attempts" in tables:
                    active = db.execute(
                        "SELECT id,session_ref,native_handle_json,route_id FROM attempts WHERE state IN (?,?,?,?)",
                        ACTIVE_STATES,
                    ).fetchall()
                    for row in active:
                        if row["id"] in active_attempt_ids or row["session_ref"] in session_ids:
                            continue
                        handle = {}
                        try:
                            handle = json.loads(row["native_handle_json"] or "{}")
                        except (TypeError, ValueError):
                            pass
                        observed = self._observed.get(row['route_id'], {}).get('health', {})
                        pool = handle.get("account_pool_id") or handle.get("profile_scope_id") or observed.get('account_pool_id') or observed.get('profile_scope_id')
                        if _text(pool):
                            counts[pool] = counts.get(pool, 0) + 1
                    if active:
                        refs.append("sqlite:attempts")
        except Exception:
            return {}, []
        return counts, refs

    def _pool_limit(self, pool: str) -> int:
        configured = self.policy.get("account_pool_limits", self.policy.get("pool_limits", {}))
        if isinstance(configured, Mapping) and type(configured.get(pool)) is int and configured[pool] > 0:
            return configured[pool]
        value = self.policy.get("max_concurrency_per_pool", 1)
        return value if type(value) is int and value > 0 else 1

    @staticmethod
    def _request(value: Any) -> dict[str, Any]:
        if isinstance(value, str):
            return {"capability": value}
        if not isinstance(value, Mapping):
            raise TypeError("task/project request must be an object or capability string")
        request = dict(value)
        if isinstance(request.get("task"), Mapping):
            nested = dict(request["task"])
            nested.update({key: item for key, item in request.items() if key != "task"})
            request = nested
        if isinstance(request.get("project"), Mapping):
            project = request["project"]
            for source, target in (("scope", "project_scope"), ("scope_id", "project_scope"), ("id", "project_id")):
                if target not in request and _text(project.get(source)):
                    request[target] = project[source]
        return request

    def recommend(self, task_or_project_request: Any, now: float | None = None, *, jev: Any = None) -> dict[str, Any]:
        request = self._request(task_or_project_request)
        now = time.time() if now is None else now
        snapshots = self.refresh(now)
        by_id = {item.get("id"): item for item in snapshots if _text(item.get("id"))}
        internal = []
        exclusions: list[dict[str, Any]] = []
        requested_scope = _request_scope(request)
        for item in snapshots:
            route_id = item.get("id")
            if not _text(route_id):
                exclusions.append({"route_id": None, "reason": "malformed_route", "detail": "route id is missing"})
                continue
            if requested_scope is not None and requested_scope not in _scope_values(item):
                exclusions.append({"route_id": route_id, "provider": item.get("provider"),
                                   "reason": "project_scope_mismatch", "detail": "route is not allowed for project scope",
                                   "evidence_refs": item.get("evidence_refs", [])})
                continue
            # selector uses the normalized private health object; only its result is returned.
            raw = self._observed.get(route_id)
            if raw:
                candidate = copy.deepcopy(raw["route"])
                candidate["health"] = copy.deepcopy(raw["health"])
                candidate["quota_scope_id"] = raw["health"].get("quota_scope_id") or raw["health"].get("profile_scope_id")
                candidate["account_pool_id"] = raw["health"].get("account_pool_id")
                internal.append(candidate)
        request.setdefault("allowed_ids", [item.get("id") for item in internal])
        request.setdefault("required_permissions", [])
        request.setdefault("data_scope", "project")
        selector_request = {
            key: request[key] for key in (
                "capability", "allowed_ids", "required_permissions", "data_scope", "model_lock", "manual_policy"
            ) if key in request
        }
        base = select_route_economic(internal, {**request, **selector_request}, self._last_refresh, max_age=self.max_age, policy=self.policy)
        exclusions.extend(base.get("exclusions", []))
        candidate_ids = [item.get("id") for item in base.get("candidates", []) if _text(item.get("id"))]
        # One account pool is one capacity bucket; profile routes with no verified pool stay separate.
        active, active_refs = self._active_pool_counts()
        kept: list[dict[str, Any]] = []
        seen_pools: dict[str, str] = {}
        economic = {item['id']: item for item in base.get('candidates', [])}
        for route_id in candidate_ids:
            item = {**by_id[route_id], **economic[route_id]}
            pool = item.get("account_pool_id") or item.get("profile_scope_id")
            worker_key = (pool, item.get('model'), item.get('effort'))
            if _text(pool) and worker_key in seen_pools:
                exclusions.append({"route_id": route_id, "provider": item.get("provider"),
                                   "reason": "shared_account_duplicate", "detail": f"worker pool already represented by {seen_pools[worker_key]}",
                                   "evidence_refs": [*item.get("evidence_refs", []), "pool:deduplicated"]})
                continue
            if _text(pool) and active.get(pool, 0) >= self._pool_limit(pool):
                exclusions.append({"route_id": route_id, "provider": item.get("provider"),
                                   "reason": "account_pool_concurrency", "detail": "active persisted allocation reaches pool policy",
                                   "evidence_refs": [*item.get("evidence_refs", []), *active_refs]})
                continue
            if _text(pool):
                seen_pools[worker_key] = route_id
            kept.append(item)
        selected = kept[0] if kept else None
        reason = base.get('reason', 'deterministic_priority_id') if selected else "no_route_satisfies_policy"
        if selected and jev is not None and self.policy.get("jev_enabled") is True:
            ids = [item["id"] for item in kept]
            try:
                advice = jev.decide(ids, {"capability": request.get("capability"), "project_scope": requested_scope},
                                    fallback_id=ids[0]) if hasattr(jev, "decide") else jev(ids)
            except Exception:
                advice = {}
            choice = _jev_choice(advice, ids)
            if choice in ids:
                selected = next(item for item in kept if item["id"] == choice)
                reason = "jev_decision"
        evidence_refs = sorted({ref for item in snapshots for ref in item.get("evidence_refs", []) if _text(ref)})
        evidence_refs.extend(ref for ref in active_refs if ref not in evidence_refs)
        for item in exclusions:
            item.setdefault("evidence_refs", by_id.get(item.get("route_id"), {}).get("evidence_refs", []))
        return {
            "route": copy.deepcopy(selected), "route_id": selected.get("id") if selected else None,
            "candidates": copy.deepcopy(kept),
            "safe_routes": copy.deepcopy(kept),
            "exclusions": exclusions, "excluded_candidates": exclusions,
            "evidence_refs": evidence_refs, "policy_version": self.policy_version,
            "reason": reason, "execution_started": False, "launched": False,
            "native_execution": False, "decision_only": True,
        }


def _jev_choice(value: Any, allowed: list[str]) -> str | None:
    if not isinstance(value, Mapping):
        return None
    choice = value.get("choice", value.get("selected_candidate_id", value.get("selected")))
    if choice in allowed:
        return choice
    answers = value.get("answers")
    answer = answers.get("tool") if isinstance(answers, Mapping) else None
    choice = answer.get("choice") if isinstance(answer, Mapping) else None
    return choice if choice in allowed else None


class OpenRouterDecisionAdapter:
    """Optional one-shot Jev Decisions caller using the verified payload shape."""

    endpoint = JEV_ENDPOINT
    model = JEV_MODEL

    def __init__(self, policy: Mapping[str, Any] | None = None, *, env: Mapping[str, str] | None = None,
                 opener: Callable[..., Any] | None = None, endpoint: str = JEV_ENDPOINT,
                 model: str = JEV_MODEL, timeout: float = 5.0):
        self.policy = dict(policy) if isinstance(policy, Mapping) else {}
        self.env = os.environ if env is None else env
        self.opener = opener or urllib.request.urlopen
        self.endpoint = endpoint
        self.model = model
        self.timeout = min(max(float(timeout), 0.1), 30.0) if _finite(timeout) else 5.0

    def _budget(self) -> bool:
        if self.policy.get("enabled") is False:
            return False
        return any(_finite(self.policy.get(key)) and float(self.policy[key]) > 0
                   for key in ("remaining", "budget", "max_cost"))

    def decide(self, candidate_ids: Any, features: Mapping[str, Any] | None = None, *, fallback_id: str | None = None) -> dict[str, Any]:
        ids = [item for item in candidate_ids if _text(item)] if isinstance(candidate_ids, (list, tuple, set, frozenset)) else []
        fallback = fallback_id if fallback_id in ids else (sorted(ids)[0] if ids else None)
        if not ids:
            return {"status": "fallback", "choice": None, "fallback_reason": "no_eligible_candidates", "decision_only": True}
        if not self._budget():
            return {"status": "fallback", "choice": fallback, "fallback_reason": "budget_blocked", "decision_only": True}
        api_key = self.env.get("OPENROUTER_API_KEY")
        if not _text(api_key):
            return {"status": "fallback", "choice": fallback, "fallback_reason": "env_key_missing", "decision_only": True}
        criteria = {item: {"id": item, "description": item} for item in ids}
        payload = {
            "state": _safe_value(features if isinstance(features, Mapping) else {}),
            "model": self.model,
            "questions": {"tool": {"type": "choice", "instructions":
                "Which single capability should handle this request? Choose only from the supplied options.",
                "criteria": criteria}},
        }
        request = urllib.request.Request(
            self.endpoint, data=json.dumps(payload, separators=(",", ":")).encode("utf-8"),
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}, method="POST",
        )
        try:
            with self.opener(request, timeout=self.timeout) as response:
                raw = json.loads(response.read())
            if not isinstance(raw, Mapping):
                raise ValueError("response must be an object")
            answers = raw.get("answers")
            answer = answers.get("tool") if isinstance(answers, Mapping) else None
            choice = answer.get("choice") if isinstance(answer, Mapping) else None
            distribution = answer.get("probabilities") if isinstance(answer, Mapping) else None
            if choice not in ids or not isinstance(distribution, Mapping):
                raise ValueError("choice answer is malformed")
            cleaned = {key: value for key, value in distribution.items()
                       if key in ids and _finite(value) and 0 <= value <= 1}
            if len(cleaned) != len(distribution):
                raise ValueError("probability answer is malformed")
            return {"status": "accepted", "choice": choice, "probabilities": cleaned,
                    "raw_distribution": cleaned, "decision_only": True, "authority": False,
                    "native_execution": False, "endpoint": self.endpoint, "model": self.model}
        except Exception:
            # Exactly one HTTP attempt; an uncertain response is never retried or executed.
            return {"status": "fallback", "choice": fallback,
                    "fallback_reason": "decision_outage_or_malformed_response", "decision_only": True,
                    "authority": False, "native_execution": False, "endpoint": self.endpoint, "model": self.model}


OpenRouterJevProvider = OpenRouterDecisionAdapter
JevHttpCaller = OpenRouterDecisionAdapter


__all__ = ["RouteCatalog", "OpenRouterDecisionAdapter", "OpenRouterJevProvider", "JevHttpCaller",
           "POLICY_VERSION", "DEFAULT_MAX_AGE"]
