"""Read-only provider identity and usage health.

The legacy bridge probe remains available for existing callers.  A configured
``native_probe(provider)`` is preferred when supplied; it receives the native
runtime receipt documented in ``docs/implementation/INTERFACES.md`` and its
raw usage response is normalized here without being returned to the UI.
"""

import argparse
from copy import deepcopy
from datetime import datetime
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

from health import normalize_quota, normalize_windows, route_health


WEEKLY_MINUTES = 10080
KNOWN_PROVIDERS = ("codex", "claude", "antigravity")


def _read(argv):
    result = subprocess.run(argv, capture_output=True, text=True, timeout=55, check=False)
    if result.returncode:
        raise ValueError("native probe failed")
    value = json.loads(result.stdout)
    if not isinstance(value, dict):
        raise ValueError("native probe returned non-object")
    return value


def _finite(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


def _text(value):
    return isinstance(value, str) and bool(value.strip()) and "\0" not in value


def _timestamp(value, *, default=None):
    if value is None:
        return default
    if _finite(value):
        return float(value)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            return None
        return parsed.timestamp()
    return None


def _profile_scope(provider, profile):
    digest = hashlib.sha256(str(profile).encode("utf-8")).hexdigest()[:16]
    return f"{provider}:profile:{digest}"


def _account_pool(provider, account_id, source):
    """Hash only a verified account plus its identity source.

    A profile path is intentionally never an account proof.  Including the
    source in the digest avoids merging two unverified identity authorities.
    """
    if not _text(account_id) or not _text(source):
        return None
    digest = hashlib.sha256(
        f"{provider}\0{source}\0{account_id}".encode("utf-8")
    ).hexdigest()
    return f"{provider}:account:{digest}"


def _safe_identity(probe, provider):
    identity = probe.get("identity")
    if not isinstance(identity, dict):
        return None, None, None
    account_id = identity.get("account_id", identity.get("accountId"))
    source = identity.get("source")
    verified = probe.get("identity_verified") is True
    pool = _account_pool(provider, account_id, source) if verified else None
    # Never expose the account identifier itself.  The hash is useful evidence
    # for deduplication while remaining safe for a public health snapshot.
    public = {"account_id_hash": hashlib.sha256(account_id.encode("utf-8")).hexdigest()
              if verified and _text(account_id) else None,
              "source": source if _text(source) else None}
    return pool, public, source if _text(source) else None


def _credit_summary(credits):
    if not isinstance(credits, dict):
        return None
    has = credits.get("hasCredits")
    unlimited = credits.get("unlimited")
    if not isinstance(has, bool) or not isinstance(unlimited, bool):
        return None
    # A raw balance may be currency/provider-specific.  Keep only semantics;
    # routing never adds it to another provider's percentage or currency.
    return {"has_credits": has, "unlimited": unlimited,
            "balance_known": credits.get("balance") is not None}


def _iter_rate_limit_snapshots(raw):
    """Yield ``(limit_id, snapshot)`` from the v2 response shape.

    An explicitly present malformed ``rateLimitsByLimitId`` is an invalid
    observation; it must not silently fall back to a stale/legacy bucket.
    """
    if not isinstance(raw, dict):
        return [], "invalid"
    if "rateLimitsByLimitId" in raw:
        buckets = raw.get("rateLimitsByLimitId")
        if not isinstance(buckets, dict) or not buckets:
            return [], "invalid"
        result = []
        for limit_id, snapshot in buckets.items():
            if not _text(limit_id) or not isinstance(snapshot, dict):
                return [], "invalid"
            result.append((limit_id, snapshot))
        return result, None
    buckets = raw.get("rateLimits")
    if not isinstance(buckets, dict) or not buckets:
        return [], "missing"
    # Older bridge status returns primary/secondary directly; preserve it as
    # the codex bucket.  A map keyed by limit ID is accepted as well.
    if any(key in buckets for key in ("primary", "secondary")):
        return [("codex", buckets)], None
    result = []
    for limit_id, snapshot in buckets.items():
        if not _text(limit_id) or not isinstance(snapshot, dict):
            return [], "invalid"
        result.append((limit_id, snapshot))
    return result, None


def _native_windows(provider, raw, checked_at, source, confidence):
    # Claude's first-party ``/usage`` bridge exposes the weekly percentage
    # directly instead of Codex's rate-limit buckets.  Preserve the exact
    # used/left semantics and keep reset unknown when the source omits it.
    if provider == "claude" and "weekly_percent" in raw:
        amount = raw.get("weekly_percent")
        kind = raw.get("weekly_percent_kind")
        if (isinstance(amount, bool) or not isinstance(amount, (int, float))
                or not math.isfinite(amount) or not 0 <= amount <= 100
                or kind not in {"used", "left"}):
            return [], "invalid", None, None
        used = float(amount) if kind == "used" else 100.0 - float(amount)
        reset = raw.get("weekly_resets_at")
        if reset is not None and (isinstance(reset, bool) or not isinstance(reset, (int, float))
                                  or not math.isfinite(reset) or reset < 0):
            return [], "invalid", None, None
        row = {
            "window_id": "claude:weekly", "kind": "weekly", "model_scope": "all",
            "used": used, "remaining": 100.0 - used, "limit": 100.0,
            "reset_at": reset, "checked_at": checked_at, "source": source,
            "confidence": confidence, "window_minutes": WEEKLY_MINUTES,
        }
        return [row], None, normalize_quota(used, WEEKLY_MINUTES, reset, checked_at, "__POOL__"), None
    if ("rateLimitsByLimitId" not in raw and "rateLimits" not in raw and
            isinstance(raw.get("windows"), list) and raw["windows"]):
        normalized, conflict = normalize_windows(raw["windows"], checked_at=checked_at,
                                                  source=source, confidence=confidence)
        if conflict is not None:
            return [], conflict, None, None
        weekly = [row for row in normalized if row.get("kind") == "weekly" or
                  row.get("window_minutes") == WEEKLY_MINUTES]
        quota = None
        if len(weekly) == 1 and weekly[0].get("limit") == 100:
            row = weekly[0]
            quota = normalize_quota(row["used"], WEEKLY_MINUTES, row["reset_at"],
                                    row["checked_at"], "__POOL__")
        elif len(weekly) > 1:
            return [], "conflicting", None, None
        return normalized, None, quota, None
    buckets, state = _iter_rate_limit_snapshots(raw)
    if state is not None:
        return [], state, None, None
    windows = []
    credits = []
    for limit_id, bucket in buckets:
        credit = _credit_summary(bucket.get("credits"))
        if credit is not None:
            credits.append(credit)
        model_scope = bucket.get("normalModelSlug")
        if not _text(model_scope):
            model_scope = limit_id
        for kind in ("primary", "secondary"):
            row = bucket.get(kind)
            if row is None:
                continue
            if not isinstance(row, dict):
                return [], "invalid", None, None
            duration = row.get("windowDurationMins")
            used = row.get("usedPercent")
            reset = row.get("resetsAt")
            if (isinstance(duration, bool) or not isinstance(duration, (int, float))
                    or not math.isfinite(duration) or duration <= 0):
                return [], "invalid", None, None
            if (isinstance(used, bool) or not isinstance(used, (int, float))
                    or not math.isfinite(used) or not 0 <= used <= 100):
                return [], "invalid", None, None
            if reset is not None and (isinstance(reset, bool) or not isinstance(reset, (int, float))
                                      or not math.isfinite(reset) or reset < 0):
                return [], "invalid", None, None
            window_id = f"{limit_id}:{kind}"
            windows.append({
                "window_id": window_id,
                "kind": kind,
                "model_scope": model_scope,
                "used": float(used),
                "remaining": 100.0 - float(used),
                "limit": 100.0,
                "reset_at": float(reset) if reset is not None else None,
                "checked_at": checked_at,
                "source": source,
                "confidence": confidence,
                "window_minutes": float(duration),
                "limit_id": limit_id,
                "credits": credit,
                "ordinary_usage_allowed": raw.get("ordinaryUsageAllowed"),
            })
    if not windows:
        return [], "missing", None, credits
    normalized, conflict = normalize_windows(
        windows, checked_at=checked_at, source=source, confidence=confidence
    )
    if conflict is not None:
        return [], conflict, None, credits
    # Keep native-only metadata alongside each normalized row.  The health
    # validator ignores extras but the UI can still display model/window facts.
    by_id = {row["window_id"]: row for row in windows}
    for row in normalized:
        extra = by_id[row["window_id"]]
        for key in ("window_minutes", "limit_id", "credits", "ordinary_usage_allowed"):
            row[key] = extra.get(key)
    weekly = [row for row in normalized if row.get("window_minutes") == WEEKLY_MINUTES]
    ordinary = raw.get("ordinaryUsageAllowed")
    if ordinary is not None and not isinstance(ordinary, bool):
        return [], "invalid", None, credits
    quota = None
    if len(weekly) == 1:
        selected = weekly[0]
        quota = normalize_quota(
            selected["used"], WEEKLY_MINUTES, selected["reset_at"],
            selected["checked_at"], "__POOL__"
        )
    elif len(weekly) > 1:
        return [], "conflicting", None, credits
    return normalized, None, quota, credits


def _base_snapshot(provider, profile, checked_at=None):
    return {
        "provider": provider,
        "profile": profile,
        "profile_id": profile,
        "profile_scope_id": _profile_scope(provider, profile),
        "quota_scope_id": _profile_scope(provider, profile),
        "account_pool_id": None,
        "identity": {"account_id_hash": None, "source": None},
        "identity_verified": None,
        "availability": "unknown",
        "ordinary_usage_allowed": None,
        "credits": None,
        "windows": [],
        "quota": None,
        "checked_at": time.time() if checked_at is None else checked_at,
        "source": None,
        "confidence": None,
    }


def _collect_native(provider, home, native_probe):
    probe = native_probe(provider)
    if not isinstance(probe, dict):
        raise ValueError("native probe returned non-object")
    profile = probe.get("profile")
    if not _text(profile):
        profile = str({"codex": home / ".codex-gpt-cli",
                       "claude": home / ".claude-bridge",
                       "antigravity": home / ".local/bin/agy"}[provider])
    checked = _timestamp(probe.get("checked_at"))
    if checked is None:
        raise ValueError("native probe timestamp is missing or invalid")
    snapshot = _base_snapshot(provider, profile, checked)
    snapshot["identity_verified"] = probe.get("identity_verified") if isinstance(
        probe.get("identity_verified"), bool) else None
    snapshot["availability"] = probe.get("availability") if _text(probe.get("availability")) else "unknown"
    if provider == "codex" and probe.get("model_access") in {"listed", "not_listed", "unknown"}:
        snapshot["model_access"] = probe["model_access"]
        models = probe.get("available_models")
        snapshot["available_models"] = ([item for item in models if _text(item)][:100]
                                        if isinstance(models, list) else [])
        reason = probe.get("model_access_reason")
        if reason in {"model_not_in_account_catalog", "model_catalog_unavailable"}:
            snapshot["model_access_reason"] = reason
            snapshot["reason"] = reason
    observed = probe.get("observed")
    if isinstance(observed, dict):
        snapshot["observed"] = {key: observed.get(key) for key in
                                 ("executable", "profile", "model", "effort")
                                 if observed.get(key) is not None}
    if isinstance(probe.get("capabilities"), (list, tuple, set, frozenset)):
        snapshot["capabilities"] = [item for item in probe["capabilities"] if _text(item)]
    raw = probe.get("raw_usage")
    pool, identity, source = _safe_identity(probe, provider)
    # Some native adapters put the verified account ID only in the rate-limit
    # response.  It still needs an explicit source proof; a bare ID never
    # upgrades a profile hash into an account pool.
    raw_account = raw.get("accountId") if isinstance(raw, dict) else None
    raw_source = raw.get("source") if isinstance(raw, dict) else None
    if (pool is None and probe.get("identity_verified") is True and
            _text(raw_account) and _text(raw_source)):
        pool = _account_pool(provider, raw_account, raw_source)
        identity = {"account_id_hash": hashlib.sha256(raw_account.encode("utf-8")).hexdigest(),
                    "source": raw_source}
        source = raw_source
    snapshot["identity"] = identity or snapshot["identity"]
    snapshot["account_pool_id"] = pool
    if pool is not None:
        snapshot["quota_scope_id"] = pool
    if provider == "antigravity":
        # Authentication is useful evidence, but no native weekly quota has
        # been established for AGY.  Never manufacture a usable window.
        snapshot["source"] = source or "native authentication_status"
        snapshot["confidence"] = "verified" if snapshot["identity_verified"] is not None else None
        snapshot["quota_reason"] = "native weekly quota source not established"
        snapshot["usage_state"] = "missing"
        return snapshot
    if not isinstance(raw, dict):
        snapshot["source"] = source or f"native {provider} rate-limits"
        snapshot["usage_state"] = "missing"
        return snapshot
    source_name = raw.get("source") if _text(raw.get("source")) else (source or f"native {provider} rate-limits")
    confidence = "verified" if snapshot["identity_verified"] is True else "reported"
    windows, usage_state, quota, credits = _native_windows(provider, raw, checked, source_name, confidence)
    snapshot["source"] = source_name
    snapshot["confidence"] = confidence
    snapshot["usage_state"] = usage_state or "observed"
    snapshot["windows"] = [{key: row[key] for key in (
        "window_id", "kind", "model_scope", "used", "remaining", "limit",
        "reset_at", "checked_at", "source", "confidence")}
                            for row in windows]
    snapshot["credits"] = credits[0] if isinstance(credits, list) and len(credits) == 1 else (credits if credits else None)
    reset_credits = raw.get("rateLimitResetCredits")
    if isinstance(reset_credits, dict) and isinstance(reset_credits.get("availableCount"), int):
        snapshot["reset_credits"] = {"available_count": reset_credits["availableCount"]}
    spend_states = []
    plan_types = []
    if isinstance(raw.get("rateLimitsByLimitId"), dict):
        for bucket in raw["rateLimitsByLimitId"].values():
            if isinstance(bucket, dict):
                if isinstance(bucket.get("spendControlReached"), bool):
                    spend_states.append(bucket["spendControlReached"])
                if _text(bucket.get("planType")):
                    plan_types.append(bucket["planType"])
    if spend_states:
        snapshot["spend_control_reached"] = any(spend_states)
    if plan_types:
        snapshot["plan_types"] = sorted(set(plan_types))
    ordinary = raw.get("ordinaryUsageAllowed")
    if isinstance(ordinary, bool):
        snapshot["ordinary_usage_allowed"] = ordinary
    elif provider == "claude" and "weekly_percent" in raw:
        snapshot["ordinary_usage_allowed"] = True
    else:
        snapshot["ordinary_usage_allowed"] = None
    if quota is not None:
        quota["scope_id"] = snapshot["quota_scope_id"]
        snapshot["quota"] = quota
    return snapshot


def _legacy_collect(provider, home, read):
    profiles = {"codex": home / ".codex-gpt-cli", "claude": home / ".claude-bridge",
                "antigravity": home / ".local/bin/agy"}
    profile = str(profiles[provider])
    snapshot = _base_snapshot(provider, profile)
    # Installed GPT-CLI strips API overrides in its child environment; Claude
    # rejects them. A caller-supplied fixture reader is explicitly trusted for
    # offline tests and therefore bypasses this process-environment guard.
    credential_names = {
        "claude": ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN",
                    "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_BASE_URL")
    }
    conflicts = [name for name in credential_names.get(provider, ()) if os.environ.get(name)]
    if conflicts and read is _read:
        snapshot.update(availability="incompatible", state="unavailable",
                        probe_error="subscription profile conflicts with credential environment",
                        conflicting_variables=conflicts)
        return snapshot
    try:
        if provider == "antigravity":
            runtime = home / "Documents/Antigravity-Bridge/runtime"
            code = ("import json; from codex_agy_bridge.cli import AntigravityCli; "
                    f"print(json.dumps(AntigravityCli(executable={str(profiles[provider])!r}, "
                    "timeout_seconds=30).authentication_status()))")
            doc = read([str(runtime / ".venv/bin/python"), "-c", code])
            snapshot["source"] = "existing AntigravityCli.authentication_status"
            if doc.get("status") == "authenticated":
                snapshot.update(identity_verified=True, availability="available")
            elif doc.get("status") == "auth_required":
                snapshot.update(identity_verified=False, availability="auth_required")
            snapshot["quota_reason"] = "native weekly quota source not established"
            snapshot["usage_state"] = "missing"
            return snapshot

        bridge = str(home / "bin" / ("gpt-cli" if provider == "codex" else "claude-bridge"))
        bridge_command = [sys.executable, bridge]
        doctor = read([*bridge_command, "doctor"])
        if provider == "claude":
            identity = doctor.get("identity", {})
            valid = (doctor.get("config_dir") == profile and
                     doctor.get("secure_dir") == str(home / ".claude-bridge-secure") and
                     identity.get("loggedIn") is True and
                     identity.get("authMethod") == "claude.ai" and
                     identity.get("apiProvider") == "firstParty")
        else:
            valid = (doctor.get("codex_home") == profile and
                     doctor.get("auth_file_exists") is True and
                     doctor.get("login_status") == "Logged in using ChatGPT")
        if not valid:
            raise ValueError("identity or profile was not verified")
        snapshot.update(identity_verified=True, availability="available", ordinary_usage_allowed=True)
        usage = read([*bridge_command, "status"])
        checked = _timestamp(usage.get("checked_at"))
        if checked is None:
            raise ValueError("quota timestamp requires timezone")
        snapshot["checked_at"] = checked
        if provider == "codex":
            if usage.get("weekly_window_minutes") != WEEKLY_MINUTES:
                raise ValueError("unverified weekly window")
            used = usage["weekly_used_percent"]
            source = "Codex account/rateLimits/read/" + str(usage.get("source"))
            reset = usage.get("weekly_resets_at")
        else:
            amount = usage["weekly_percent"]
            kind = usage["weekly_percent_kind"]
            if (isinstance(amount, bool) or not isinstance(amount, (int, float))
                    or kind not in {"used", "left"}):
                raise ValueError("unverified percentage semantics")
            used = amount if kind == "used" else 100 - amount
            source = usage.get("source")
            reset = usage.get("weekly_resets_at")
        snapshot["source"] = source if _text(source) else f"legacy {provider} status"
        snapshot["confidence"] = "reported"
        snapshot["usage_state"] = "observed"
        snapshot["quota"] = normalize_quota(used, WEEKLY_MINUTES, reset, checked,
                                             snapshot["quota_scope_id"])
        snapshot["windows"] = [{
            "window_id": f"{provider}:weekly",
            "kind": "weekly",
            "model_scope": "all",
            "used": float(used),
            "remaining": 100.0 - float(used),
            "limit": 100.0,
            "reset_at": reset,
            "checked_at": checked,
            "source": snapshot["source"],
            "confidence": "reported",
        }]
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError) as error:
        # Do not return raw stderr, account PII, auth output or exception text.
        snapshot["probe_error"] = "native health probe unavailable or invalid"
        snapshot["probe_error_kind"] = type(error).__name__
        snapshot["usage_state"] = "invalid"
    return snapshot


def collect(provider, home=None, read=_read, native_probe=None):
    """Collect one provider's health without launching a model task.

    ``collect(provider, home=None, read=...)`` remains source-compatible.  A
    native callback is injected by the service/runtime lane so this module
    never imports or supervises a provider adapter.
    """
    if provider not in KNOWN_PROVIDERS:
        raise ValueError("unsupported provider")
    home = Path(home) if home else Path.home()
    try:
        snapshot = (_collect_native(provider, home, native_probe)
                    if native_probe is not None else _legacy_collect(provider, home, read))
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError) as error:
        profile = str({"codex": home / ".codex-gpt-cli", "claude": home / ".claude-bridge",
                       "antigravity": home / ".local/bin/agy"}[provider])
        snapshot = _base_snapshot(provider, profile)
        snapshot.update(probe_error="native health probe unavailable or invalid",
                        probe_error_kind=type(error).__name__, usage_state="invalid")
    snapshot["state"] = route_health(snapshot, time.time())
    return snapshot


class UsageStore:
    """Small persistence seam for normalized, private usage-window receipts."""

    def __init__(self, store):
        if not hasattr(store, "connect"):
            raise TypeError("store must provide connect()")
        self.store = store
        with self.store.connect() as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='prism_usage_snapshots'").fetchone() is None:
                raise ValueError("Prism v2 store with prism_usage_snapshots is required")

    @staticmethod
    def _clean(snapshot):
        if not isinstance(snapshot, dict):
            raise TypeError("usage snapshot must be a dictionary")
        forbidden = {"raw_usage", "accountId", "account_id", "token", "authorization"}
        return {key: value for key, value in snapshot.items() if key not in forbidden}

    def _record_one(self, snapshot):
        value = self._clean(snapshot)
        provider = value.get("provider")
        profile_id = value.get("profile_id", value.get("profile"))
        window_id = value.get("window_id")
        checked_at = value.get("checked_at")
        if not all(isinstance(item, str) and item.strip() for item in (provider, profile_id, window_id)):
            raise ValueError("provider, profile_id, and window_id are required")
        if not _finite(checked_at):
            raise ValueError("checked_at must be finite")
        row_id = value.get("id") or hashlib.sha256(
            json.dumps([provider, value.get("account_pool_id"), profile_id, window_id, checked_at],
                       sort_keys=True).encode("utf-8")
        ).hexdigest()
        encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""INSERT OR REPLACE INTO prism_usage_snapshots
                (id, provider, account_pool_id, profile_id, window_id, snapshot_json, checked_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (row_id, provider, value.get("account_pool_id"), profile_id,
                 window_id, encoded, float(checked_at)))
            row = db.execute("SELECT * FROM prism_usage_snapshots WHERE id=?", (row_id,)).fetchone()
            result = dict(row)
        result.update(json.loads(result.pop("snapshot_json")))
        return result

    def record(self, snapshot):
        windows = snapshot.get("windows") if isinstance(snapshot, dict) else None
        if isinstance(windows, list) and "window_id" not in snapshot:
            rows = []
            for window in windows:
                if not isinstance(window, dict):
                    raise ValueError("usage windows must be dictionaries")
                row = dict(snapshot)
                row.pop("windows", None)
                row.update(window)
                rows.append(self._record_one(row))
            return rows
        return self._record_one(snapshot)

    def list(self, provider=None, account_pool_id=None):
        query = "SELECT * FROM prism_usage_snapshots"
        params = []
        clauses = []
        if provider is not None:
            clauses.append("provider=?")
            params.append(provider)
        if account_pool_id is not None:
            clauses.append("account_pool_id=?")
            params.append(account_pool_id)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY checked_at ASC, id ASC"
        with self.store.connect() as db:
            rows = db.execute(query, params).fetchall()
        result = []
        for row in rows:
            value = dict(row)
            value.update(json.loads(value.pop("snapshot_json")))
            result.append(self._clean(value))
        return result


class HealthCache:
    def __init__(self, collector=collect, ttl=60):
        self.collector = collector
        self.ttl = ttl
        self.entries = {}
        self.lock = threading.Lock()
        self.route_locks = {}

    def get(self, provider):
        with self.lock:
            route_lock = self.route_locks.setdefault(provider, threading.Lock())
        with route_lock:
            with self.lock:
                item = self.entries.get(provider)
            if item is None or time.monotonic() - item[0] >= self.ttl:
                value = self.collector(provider)
                with self.lock:
                    self.entries[provider] = (time.monotonic(), value)
            with self.lock:
                value = deepcopy(self.entries[provider][1])
        value["state"] = route_health(value, time.time())
        return value


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("provider", choices=list(KNOWN_PROVIDERS))
    args = parser.parse_args()
    print(json.dumps(collect(args.provider), indent=2))
