"""Unit tests for Orchid-1 P06 pure deterministic route-policy selector."""

import copy
import math
import socket
import subprocess
import unittest
import urllib.request
from typing import Any, Dict, List, Optional

from health import normalize_quota, route_health
from routing import select_route


def make_route(
    route_id: str = "r1",
    provider: str = "codex",
    model: str = "gpt-4o",
    capabilities: Optional[List[str]] = None,
    permissions: Optional[List[str]] = None,
    data_scopes: Optional[List[str]] = None,
    quota_scope_id: str = "scope-default",
    health: Optional[Dict[str, Any]] = None,
    priority: Any = 1,
    used_percent: float = 20.0,
    checked_at: float = 90.0,
    resets_at: float = 1000.0,
    identity_verified: bool = True,
    availability: str = "available",
) -> Dict[str, Any]:
    """Helper to build a valid route dictionary with customizable properties."""
    if health is None:
        q = normalize_quota(
            used_percent,
            10080,
            resets_at=resets_at,
            checked_at=checked_at,
            scope_id=quota_scope_id,
        )
        health = {
            "identity_verified": identity_verified,
            "availability": availability,
            "checked_at": checked_at,
            "quota": q,
        }

    return {
        "id": route_id,
        "provider": provider,
        "model": model,
        "capabilities": ["code"] if capabilities is None else list(capabilities),
        "permissions": ["read", "write"] if permissions is None else list(permissions),
        "data_scopes": ["scope-default"] if data_scopes is None else list(data_scopes),
        "quota_scope_id": quota_scope_id,
        "health": health,
        "priority": priority,
    }


def make_request(
    capability: str = "code",
    allowed_ids: Optional[List[str]] = None,
    required_permissions: Optional[List[str]] = None,
    data_scope: Any = "scope-default",
    model_lock: Optional[str] = None,
) -> Dict[str, Any]:
    """Helper to build a valid request dictionary."""
    req: Dict[str, Any] = {
        "capability": capability,
        "allowed_ids": ["r1"] if allowed_ids is None else list(allowed_ids),
        "required_permissions": ["read"] if required_permissions is None else list(required_permissions),
        "data_scope": data_scope,
    }
    if model_lock is not None:
        req["model_lock"] = model_lock
    return req


class TestProviderAvailabilityCombinations(unittest.TestCase):
    """Test provider availability combinations and health availability matrix."""

    def setUp(self):
        self.now = 100.0
        self.fresh_checked = 90.0

    def test_eight_provider_subsets_available_combinations(self):
        """Test all 2^3 = 8 combinations of availability across Codex, Claude, and Antigravity."""
        request = make_request(
            capability="code",
            allowed_ids=["codex-1", "claude-1", "ag-1"],
            required_permissions=["read"],
            data_scope="scope-default",
        )

        # 3 routes with distinct priorities: codex (p=1), claude (p=2), antigravity (p=3)
        provider_configs = [
            ("codex-1", "codex", "gpt-4o", 1, "scope-codex"),
            ("claude-1", "claude", "claude-3-5-sonnet", 2, "scope-claude"),
            ("ag-1", "antigravity", "gemini-3.8-flash-high", 3, "scope-ag"),
        ]

        # 8 combinations (codex_avail, claude_avail, ag_avail)
        combinations = [
            (True, True, True),
            (True, True, False),
            (True, False, True),
            (True, False, False),
            (False, True, True),
            (False, True, False),
            (False, False, True),
            (False, False, False),
        ]

        for codex_ok, claude_ok, ag_ok in combinations:
            with self.subTest(codex=codex_ok, claude=claude_ok, ag=ag_ok):
                avail_map = {
                    "codex-1": codex_ok,
                    "claude-1": claude_ok,
                    "ag-1": ag_ok,
                }
                routes = []
                for rid, prov, mod, prio, qscope in provider_configs:
                    is_avail = avail_map[rid]
                    r = make_route(
                        route_id=rid,
                        provider=prov,
                        model=mod,
                        priority=prio,
                        quota_scope_id=qscope,
                        availability="available" if is_avail else "unavailable",
                        checked_at=self.fresh_checked,
                    )
                    routes.append(r)

                res = select_route(routes, request, self.now)

                expected_candidates = []
                if codex_ok:
                    expected_candidates.append("codex-1")
                if claude_ok:
                    expected_candidates.append("claude-1")
                if ag_ok:
                    expected_candidates.append("ag-1")

                candidate_ids = [c["id"] for c in res["candidates"]]
                self.assertEqual(candidate_ids, expected_candidates)

                if expected_candidates:
                    self.assertIsNotNone(res["route"])
                    self.assertEqual(res["route"]["id"], expected_candidates[0])
                else:
                    self.assertIsNone(res["route"])

                # Check exclusions for unavailable routes
                excluded_ids = [e["route_id"] for e in res["exclusions"]]
                for rid, is_ok in avail_map.items():
                    if not is_ok:
                        self.assertIn(rid, excluded_ids)
                        exc = next(e for e in res["exclusions"] if e["route_id"] == rid)
                        self.assertEqual(exc["reason"], "health_unavailable")

    def test_eight_health_matrix_combinations(self):
        """Test the 8 combinations of (identity_verified, availability, quota positive/zero)."""
        combinations = [
            # id_verified, availability, used_pct, expected_eligible, expected_reason
            (True, "available", 20.0, True, None),
            (True, "available", 100.0, False, "quota_exhausted"),
            (True, "unavailable", 20.0, False, "health_unavailable"),
            (True, "unavailable", 100.0, False, "health_unavailable"),
            (False, "available", 20.0, False, "health_auth_required"),
            (False, "available", 100.0, False, "health_auth_required"),
            (False, "unavailable", 20.0, False, "health_auth_required"),
            (False, "unavailable", 100.0, False, "health_auth_required"),
        ]

        for id_ver, avail, used_pct, expected_ok, expected_reason in combinations:
            with self.subTest(id_ver=id_ver, avail=avail, used_pct=used_pct):
                r = make_route(
                    route_id="r-matrix",
                    identity_verified=id_ver,
                    availability=avail,
                    used_percent=used_pct,
                    checked_at=self.fresh_checked,
                )
                req = make_request(allowed_ids=["r-matrix"])
                res = select_route([r], req, self.now)

                if expected_ok:
                    self.assertIsNotNone(res["route"])
                    self.assertEqual(res["route"]["id"], "r-matrix")
                    self.assertEqual(len(res["candidates"]), 1)
                    self.assertEqual(len(res["exclusions"]), 0)
                else:
                    self.assertIsNone(res["route"])
                    self.assertEqual(len(res["candidates"]), 0)
                    self.assertEqual(len(res["exclusions"]), 1)
                    self.assertEqual(res["exclusions"][0]["reason"], expected_reason)


class TestHealthStates(unittest.TestCase):
    """Test unknown, stale, and exhausted health states."""

    def setUp(self):
        self.now = 100.0
        self.fresh_checked = 90.0

    def test_health_unknown_snapshot(self):
        """Malformed, future, or invalid health snapshots result in health_unknown."""
        cases = [
            # Future checked_at
            {"identity_verified": True, "availability": "available", "checked_at": 105.0,
             "quota": normalize_quota(20.0, checked_at=90.0, scope_id="s")},
            # Missing quota
            {"identity_verified": True, "availability": "available", "checked_at": 90.0, "quota": None},
            # Future quota checked_at
            {"identity_verified": True, "availability": "available", "checked_at": 90.0,
             "quota": {"remaining_percent": 80.0, "used_percent": 20.0, "checked_at": 110.0, "scope_id": "s"}},
            # Inconsistent quota math
            {"identity_verified": True, "availability": "available", "checked_at": 90.0,
             "quota": {"remaining_percent": 50.0, "used_percent": 80.0, "checked_at": 90.0, "scope_id": "s"}},
            # Non-standard availability string
            {"identity_verified": True, "availability": "ready", "checked_at": 90.0,
             "quota": normalize_quota(20.0, checked_at=90.0, scope_id="s")},
        ]

        for i, h in enumerate(cases):
            with self.subTest(case_index=i):
                r = make_route(route_id=f"r-unk-{i}", quota_scope_id="s", health=h)
                req = make_request(allowed_ids=[f"r-unk-{i}"])
                res = select_route([r], req, self.now)
                self.assertIsNone(res["route"])
                self.assertEqual(len(res["exclusions"]), 1)
                self.assertEqual(res["exclusions"][0]["reason"], "health_unknown")

    def test_health_stale(self):
        """Snapshots older than max_age or with expired resets_at result in health_stale."""
        # Case 1: snapshot checked_at exceeds max_age (age = 70 > 60)
        q1 = normalize_quota(20.0, checked_at=30.0, scope_id="s")
        h1 = {"identity_verified": True, "availability": "available", "checked_at": 30.0, "quota": q1}
        r1 = make_route(route_id="r-stale-1", quota_scope_id="s", health=h1)

        # Case 2: quota checked_at exceeds max_age (age = 80 > 60)
        q2 = normalize_quota(20.0, checked_at=20.0, scope_id="s")
        h2 = {"identity_verified": True, "availability": "available", "checked_at": 90.0, "quota": q2}
        r2 = make_route(route_id="r-stale-2", quota_scope_id="s", health=h2)

        # Case 3: resets_at is in the past (resets_at = 95 <= now = 100)
        q3 = normalize_quota(20.0, resets_at=95.0, checked_at=90.0, scope_id="s")
        h3 = {"identity_verified": True, "availability": "available", "checked_at": 90.0, "quota": q3}
        r3 = make_route(route_id="r-stale-3", quota_scope_id="s", health=h3)

        for rid, route in [("r-stale-1", r1), ("r-stale-2", r2), ("r-stale-3", r3)]:
            with self.subTest(route_id=rid):
                req = make_request(allowed_ids=[rid])
                res = select_route([route], req, self.now, max_age=60)
                self.assertIsNone(res["route"])
                self.assertEqual(len(res["exclusions"]), 1)
                self.assertEqual(res["exclusions"][0]["reason"], "health_stale")

    def test_health_quota_exhausted(self):
        """Zero remaining quota results in quota_exhausted."""
        r = make_route(route_id="r-exhausted", used_percent=100.0, checked_at=self.fresh_checked)
        req = make_request(allowed_ids=["r-exhausted"])
        res = select_route([r], req, self.now)
        self.assertIsNone(res["route"])
        self.assertEqual(len(res["exclusions"]), 1)
        self.assertEqual(res["exclusions"][0]["reason"], "quota_exhausted")


class TestSharedQuotaScope(unittest.TestCase):
    """Test shared quota scope exhaustion across candidates."""

    def setUp(self):
        self.now = 100.0
        self.fresh_checked = 90.0

    def test_shared_exhausted_quota_scope_conservative_exclusion(self):
        """Exhaustion on one candidate excludes all candidates sharing that quota scope."""
        # Route 1: shared scope, 100% used (0% remaining) -> exhausted
        r1 = make_route(
            route_id="r1",
            quota_scope_id="scope-shared",
            used_percent=100.0,
            checked_at=self.fresh_checked,
            priority=1,
        )
        # Route 2: shared scope, claims 20% used (80% remaining) -> should be excluded by shared scope
        r2 = make_route(
            route_id="r2",
            quota_scope_id="scope-shared",
            used_percent=20.0,
            checked_at=self.fresh_checked,
            priority=2,
        )
        # Route 3: isolated scope, 30% used -> eligible
        r3 = make_route(
            route_id="r3",
            quota_scope_id="scope-isolated",
            used_percent=30.0,
            checked_at=self.fresh_checked,
            priority=3,
        )

        req = make_request(allowed_ids=["r1", "r2", "r3"])
        res = select_route([r1, r2, r3], req, self.now)

        self.assertIsNotNone(res["route"])
        self.assertEqual(res["route"]["id"], "r3")
        self.assertEqual([c["id"] for c in res["candidates"]], ["r3"])

        # r1 excluded for quota_exhausted
        exc_r1 = next(e for e in res["exclusions"] if e["route_id"] == "r1")
        self.assertEqual(exc_r1["reason"], "quota_exhausted")

        # r2 excluded for quota_scope_exhausted
        exc_r2 = next(e for e in res["exclusions"] if e["route_id"] == "r2")
        self.assertEqual(exc_r2["reason"], "quota_scope_exhausted")

    def test_stale_exhaustion_in_shared_scope_does_not_poison_scope(self):
        """Stale observation of exhaustion does not taint the shared quota scope."""
        # r1 had 0% quota, but checked_at was 10s (age = 90 > max_age 60) -> stale
        r1 = make_route(
            route_id="r1",
            quota_scope_id="scope-shared",
            used_percent=100.0,
            checked_at=10.0,
            priority=1,
        )
        # r2 has fresh positive quota in same scope
        r2 = make_route(
            route_id="r2",
            quota_scope_id="scope-shared",
            used_percent=20.0,
            checked_at=self.fresh_checked,
            priority=2,
        )

        req = make_request(allowed_ids=["r1", "r2"])
        res = select_route([r1, r2], req, self.now, max_age=60)

        self.assertIsNotNone(res["route"])
        self.assertEqual(res["route"]["id"], "r2")
        self.assertEqual([c["id"] for c in res["candidates"]], ["r2"])

        exc_r1 = next(e for e in res["exclusions"] if e["route_id"] == "r1")
        self.assertEqual(exc_r1["reason"], "health_stale")

    def test_never_sum_quota_percentages_no_global_wallet(self):
        """Route selection does not aggregate quota percentages across providers/routes."""
        r1 = make_route(route_id="r1", quota_scope_id="s1", used_percent=95.0, checked_at=self.fresh_checked)
        r2 = make_route(route_id="r2", quota_scope_id="s2", used_percent=95.0, checked_at=self.fresh_checked)

        req = make_request(allowed_ids=["r1", "r2"])
        res = select_route([r1, r2], req, self.now)

        # Both have 5% remaining individually; neither should be combined or rejected as combined > 100%
        self.assertEqual(len(res["candidates"]), 2)
        self.assertEqual(res["route"]["id"], "r1")


class TestPermissionDenial(unittest.TestCase):
    """Test required permissions subset enforcement."""

    def setUp(self):
        self.now = 100.0
        self.fresh_checked = 90.0

    def test_permission_denial_when_route_lacks_required_subset(self):
        """Route lacking any required permission is excluded with permission_denied."""
        req = make_request(
            allowed_ids=["r1", "r2", "r3"],
            required_permissions=["read", "write", "admin"],
        )

        # r1 has read and write only -> missing admin
        r1 = make_route(route_id="r1", permissions=["read", "write"], priority=1)
        # r2 has exact permissions
        r2 = make_route(route_id="r2", permissions=["read", "write", "admin"], priority=2)
        # r3 has superset
        r3 = make_route(route_id="r3", permissions=["read", "write", "admin", "audit"], priority=3)

        res = select_route([r1, r2, r3], req, self.now)
        self.assertIsNotNone(res["route"])
        self.assertEqual(res["route"]["id"], "r2")
        self.assertEqual([c["id"] for c in res["candidates"]], ["r2", "r3"])

        exc_r1 = next(e for e in res["exclusions"] if e["route_id"] == "r1")
        self.assertEqual(exc_r1["reason"], "permission_denied")
        self.assertIn("admin", exc_r1["detail"])

    def test_empty_required_permissions_allows_any_route_permissions(self):
        """When request requires no permissions, routes with empty or non-empty perms pass."""
        req = make_request(allowed_ids=["r1", "r2"], required_permissions=[])
        r1 = make_route(route_id="r1", permissions=[], priority=1)
        r2 = make_route(route_id="r2", permissions=["write"], priority=2)

        res = select_route([r1, r2], req, self.now)
        self.assertEqual(len(res["candidates"]), 2)
        self.assertEqual(res["route"]["id"], "r1")

    def test_route_missing_permissions_field(self):
        """Route with None or missing permissions field fails permission check."""
        req = make_request(allowed_ids=["r-none"], required_permissions=["read"])
        r = make_route(route_id="r-none")
        r["permissions"] = None

        res = select_route([r], req, self.now)
        self.assertIsNone(res["route"])
        self.assertEqual(res["exclusions"][0]["reason"], "permission_denied")


class TestDataScopeMismatch(unittest.TestCase):
    """Test exact requested data-scope subset matching and rejection of fuzzy/broad patterns."""

    def setUp(self):
        self.now = 100.0
        self.fresh_checked = 90.0

    def test_exact_data_scope_subset_matching(self):
        """Route must cover the exact requested data scope set."""
        req = make_request(allowed_ids=["r1", "r2"], data_scope="project-alpha")

        # r1 covers project-alpha
        r1 = make_route(route_id="r1", data_scopes=["project-alpha", "shared"], priority=1)
        # r2 does not cover project-alpha
        r2 = make_route(route_id="r2", data_scopes=["project-beta"], priority=2)

        res = select_route([r1, r2], req, self.now)
        self.assertIsNotNone(res["route"])
        self.assertEqual(res["route"]["id"], "r1")
        self.assertEqual([c["id"] for c in res["candidates"]], ["r1"])

        exc_r2 = next(e for e in res["exclusions"] if e["route_id"] == "r2")
        self.assertEqual(exc_r2["reason"], "data_scope_mismatch")

    def test_multi_scope_exact_subset(self):
        """Request expressing multiple exact scopes requires route to contain all."""
        req = make_request(allowed_ids=["r1", "r2"], data_scope={"internal", "pii"})

        # r1 covers both internal and pii
        r1 = make_route(route_id="r1", data_scopes=["internal", "pii", "audit"], priority=1)
        # r2 covers internal but missing pii
        r2 = make_route(route_id="r2", data_scopes=["internal"], priority=2)

        res = select_route([r1, r2], req, self.now)
        self.assertEqual([c["id"] for c in res["candidates"]], ["r1"])
        exc_r2 = next(e for e in res["exclusions"] if e["route_id"] == "r2")
        self.assertEqual(exc_r2["reason"], "data_scope_mismatch")

    def test_no_fuzzy_or_wildcard_matching(self):
        """Fuzzy or wildcard tokens in route scopes do not match exact requested scopes."""
        # Route has "*" or "project-*" in its scopes
        r = make_route(route_id="r-fuzzy", data_scopes=["*", "project-*"])
        req = make_request(allowed_ids=["r-fuzzy"], data_scope="project-alpha")

        res = select_route([r], req, self.now)
        self.assertIsNone(res["route"])
        self.assertEqual(res["exclusions"][0]["reason"], "data_scope_mismatch")

    def test_wildcard_in_request_rejected_as_invalid_request(self):
        """Wildcard or broad scope in request fails safely during request validation."""
        for bad_scope in ["*", "project-*", "?", {"*"}, {"project:*"}]:
            with self.subTest(bad_scope=bad_scope):
                req = make_request(data_scope=bad_scope)
                r = make_route(route_id="r1")
                res = select_route([r], req, self.now)
                self.assertIsNone(res["route"])
                self.assertEqual(len(res["candidates"]), 0)
                self.assertEqual(res["exclusions"][0]["reason"], "invalid_request")


class TestCapabilityAndAllowedIdMismatch(unittest.TestCase):
    """Test capability and allowed_ids filtering and strict evaluation order."""

    def setUp(self):
        self.now = 100.0
        self.fresh_checked = 90.0

    def test_allowed_id_mismatch(self):
        """Route whose ID is not in allowed_ids is excluded at filter step 1."""
        r = make_route(route_id="r-not-allowed")
        req = make_request(allowed_ids=["r-other"])

        res = select_route([r], req, self.now)
        self.assertIsNone(res["route"])
        self.assertEqual(res["exclusions"][0]["reason"], "allowed_id_mismatch")

    def test_capability_mismatch(self):
        """Route lacking requested capability is excluded at filter step 2."""
        r = make_route(route_id="r1", capabilities=["review"])
        req = make_request(allowed_ids=["r1"], capability="code")

        res = select_route([r], req, self.now)
        self.assertIsNone(res["route"])
        self.assertEqual(res["exclusions"][0]["reason"], "capability_mismatch")

    def test_filter_order_allowed_id_before_capability(self):
        """When a route fails both allowed_id and capability, it is excluded at step 1."""
        r = make_route(route_id="r-bad", capabilities=["review"])
        req = make_request(allowed_ids=["r-other"], capability="code")

        res = select_route([r], req, self.now)
        self.assertEqual(res["exclusions"][0]["reason"], "allowed_id_mismatch")


class TestExactAntigravityModelRequirement(unittest.TestCase):
    """Test strict pinning of Antigravity provider to gemini-3.8-flash-high."""

    def setUp(self):
        self.now = 100.0
        self.fresh_checked = 90.0

    def test_antigravity_model_pinning(self):
        """Antigravity provider routes must use exactly gemini-3.8-flash-high."""
        routes = [
            make_route(route_id="ag-correct", provider="antigravity", model="gemini-3.8-flash-high", priority=1),
            make_route(route_id="ag-pro", provider="antigravity", model="gemini-1.5-pro", priority=2),
            make_route(route_id="ag-flash", provider="antigravity", model="gemini-3.8-flash", priority=3),
            make_route(route_id="claude-pro", provider="claude", model="gemini-1.5-pro", priority=4),
            make_route(route_id="codex-model", provider="codex", model="custom-gpt", priority=5),
        ]
        req = make_request(allowed_ids=["ag-correct", "ag-pro", "ag-flash", "claude-pro", "codex-model"])

        res = select_route(routes, req, self.now)
        candidate_ids = [c["id"] for c in res["candidates"]]

        self.assertIn("ag-correct", candidate_ids)
        self.assertNotIn("ag-pro", candidate_ids)
        self.assertNotIn("ag-flash", candidate_ids)
        self.assertIn("claude-pro", candidate_ids)
        self.assertIn("codex-model", candidate_ids)

        exc_pro = next(e for e in res["exclusions"] if e["route_id"] == "ag-pro")
        self.assertEqual(exc_pro["reason"], "antigravity_model_requirement")

        exc_flash = next(e for e in res["exclusions"] if e["route_id"] == "ag-flash")
        self.assertEqual(exc_flash["reason"], "antigravity_model_requirement")


class TestModelMismatchAndLock(unittest.TestCase):
    """Test explicit model lock overrides quality and priority."""

    def setUp(self):
        self.now = 100.0
        self.fresh_checked = 90.0

    def test_model_lock_exact_match(self):
        """Only routes with exact matching model are eligible when model_lock is specified."""
        routes = [
            make_route(route_id="r-codex", model="gpt-4o", priority=1),
            make_route(route_id="r-claude", model="claude-3-5-sonnet", priority=2),
        ]
        req = make_request(allowed_ids=["r-codex", "r-claude"], model_lock="claude-3-5-sonnet")

        res = select_route(routes, req, self.now)
        self.assertIsNotNone(res["route"])
        self.assertEqual(res["route"]["id"], "r-claude")
        self.assertEqual([c["id"] for c in res["candidates"]], ["r-claude"])

        exc_codex = next(e for e in res["exclusions"] if e["route_id"] == "r-codex")
        self.assertEqual(exc_codex["reason"], "model_lock_mismatch")

    def test_model_lock_overrides_priority(self):
        """Model lock selects the locked model even if it has a lower priority (higher number)."""
        r_prio1 = make_route(route_id="r-best-prio", model="fast-model", priority=0)
        r_prio10 = make_route(route_id="r-locked-prio", model="locked-model", priority=10)

        req = make_request(allowed_ids=["r-best-prio", "r-locked-prio"], model_lock="locked-model")
        res = select_route([r_prio1, r_prio10], req, self.now)

        self.assertIsNotNone(res["route"])
        self.assertEqual(res["route"]["id"], "r-locked-prio")

    def test_model_lock_no_match_returns_null_route(self):
        """When model_lock matches no candidates, route is None and exclusions record reason."""
        r = make_route(route_id="r1", model="gpt-4o")
        req = make_request(allowed_ids=["r1"], model_lock="nonexistent-model")

        res = select_route([r], req, self.now)
        self.assertIsNone(res["route"])
        self.assertEqual(len(res["candidates"]), 0)
        self.assertEqual(res["exclusions"][0]["reason"], "model_lock_mismatch")

    def test_model_lock_does_not_override_antigravity_restriction(self):
        """Request locking a non-flash model cannot select an Antigravity route."""
        r_ag = make_route(route_id="r-ag", provider="antigravity", model="gemini-1.5-pro")
        req = make_request(allowed_ids=["r-ag"], model_lock="gemini-1.5-pro")

        res = select_route([r_ag], req, self.now)
        self.assertIsNone(res["route"])
        # Filter step 6 (antigravity_model_requirement) precedes Filter step 7
        self.assertEqual(res["exclusions"][0]["reason"], "antigravity_model_requirement")


class TestInvalidPriority(unittest.TestCase):
    """Test deterministic handling of invalid priority values."""

    def setUp(self):
        self.now = 100.0
        self.fresh_checked = 90.0

    def test_invalid_priority_handled_deterministically(self):
        """Invalid priorities (None, bool, string, nan, inf) normalize deterministically to 0.0."""
        invalid_priorities = [None, True, False, "p1", "high", [1], float("nan"), float("inf"), float("-inf")]

        for idx, bad_p in enumerate(invalid_priorities):
            with self.subTest(priority=bad_p):
                r1 = make_route(route_id="r-bad", priority=bad_p)
                r2 = make_route(route_id="r-valid", priority=5)

                req = make_request(allowed_ids=["r-bad", "r-valid"])
                res = select_route([r1, r2], req, self.now)

                # Does not throw, successfully produces candidates
                self.assertEqual(len(res["candidates"]), 2)
                # r-bad evaluates to p=0.0, so it comes before r-valid (p=5.0)
                self.assertEqual(res["route"]["id"], "r-bad")
                self.assertEqual([c["id"] for c in res["candidates"]], ["r-bad", "r-valid"])

    def test_deterministic_tiebreak_among_invalid_priorities(self):
        """Multiple routes with invalid priorities tie-break deterministically by ID."""
        r_z = make_route(route_id="route-z", priority="invalid-1")
        r_a = make_route(route_id="route-a", priority=None)
        r_m = make_route(route_id="route-m", priority=float("nan"))

        req = make_request(allowed_ids=["route-z", "route-a", "route-m"])
        res1 = select_route([r_z, r_a, r_m], req, self.now)
        res2 = select_route([r_m, r_z, r_a], req, self.now)

        self.assertEqual([c["id"] for c in res1["candidates"]], ["route-a", "route-m", "route-z"])
        self.assertEqual([c["id"] for c in res2["candidates"]], ["route-a", "route-m", "route-z"])


class TestDeterministicPriorityAndIdOrder(unittest.TestCase):
    """Test deterministic sorting by priority then id."""

    def setUp(self):
        self.now = 100.0
        self.fresh_checked = 90.0

    def test_priority_ascending_and_id_tiebreak(self):
        """Routes are ordered by priority ascending; ties are broken by route ID."""
        routes = [
            make_route(route_id="route-c", priority=10),
            make_route(route_id="route-z", priority=0),
            make_route(route_id="route-a", priority=0),
            make_route(route_id="route-b", priority=5),
        ]
        req = make_request(allowed_ids=["route-c", "route-z", "route-a", "route-b"])

        res = select_route(routes, req, self.now)
        expected_order = ["route-a", "route-z", "route-b", "route-c"]
        self.assertEqual([c["id"] for c in res["candidates"]], expected_order)
        self.assertEqual(res["route"]["id"], "route-a")


class TestMalformedRoutesAndMalformedRequest(unittest.TestCase):
    """Test structural validation and safe failure for malformed routes and requests."""

    def setUp(self):
        self.now = 100.0
        self.fresh_checked = 90.0

    def test_malformed_routes_excluded_locally(self):
        """Malformed route items are excluded with malformed_route; valid routes remain eligible."""
        valid_route = make_route(route_id="r-valid", priority=1)
        routes = [
            "not-a-dict",
            123,
            None,
            [],
            {"missing_id": True},
            {"id": ""},
            {"id": "   "},
            {"id": 123},
            {"id": "null\0char"},
            valid_route,
        ]
        req = make_request(allowed_ids=["r-valid"])

        res = select_route(routes, req, self.now)
        self.assertIsNotNone(res["route"])
        self.assertEqual(res["route"]["id"], "r-valid")
        self.assertEqual(len(res["candidates"]), 1)

        malformed_exclusions = [e for e in res["exclusions"] if e["reason"] == "malformed_route"]
        self.assertEqual(len(malformed_exclusions), 9)

    def test_malformed_request_fails_safely(self):
        """Malformed request structures fail safely without crashing, returning invalid_request."""
        valid_routes = [make_route(route_id="r1")]
        malformed_requests = [
            None,
            "not-a-dict",
            123,
            [],
            # Missing capability
            {"allowed_ids": ["r1"], "required_permissions": [], "data_scope": "s"},
            # Empty capability
            {"capability": "", "allowed_ids": ["r1"], "required_permissions": [], "data_scope": "s"},
            # Non-string capability
            {"capability": 123, "allowed_ids": ["r1"], "required_permissions": [], "data_scope": "s"},
            # Missing allowed_ids
            {"capability": "code", "required_permissions": [], "data_scope": "s"},
            # Non-collection allowed_ids
            {"capability": "code", "allowed_ids": "r1", "required_permissions": [], "data_scope": "s"},
            # Missing required_permissions
            {"capability": "code", "allowed_ids": ["r1"], "data_scope": "s"},
            # Missing data_scope
            {"capability": "code", "allowed_ids": ["r1"], "required_permissions": []},
            # Empty data_scope string
            {"capability": "code", "allowed_ids": ["r1"], "required_permissions": [], "data_scope": ""},
            # Empty data_scope collection
            {"capability": "code", "allowed_ids": ["r1"], "required_permissions": [], "data_scope": []},
            # Extra unrecognized keys
            {"capability": "code", "allowed_ids": ["r1"], "required_permissions": [], "data_scope": "s", "unknown": 1},
        ]

        for idx, bad_req in enumerate(malformed_requests):
            with self.subTest(case_index=idx):
                res = select_route(valid_routes, bad_req, self.now)
                self.assertIsNone(res["route"])
                self.assertEqual(len(res["candidates"]), 0)
                self.assertEqual(len(res["exclusions"]), 1)
                self.assertEqual(res["exclusions"][0]["reason"], "invalid_request")

    def test_invalid_now_and_max_age_fail_safely(self):
        """Non-finite or negative timestamps and TTL fail safely."""
        req = make_request()
        r = make_route()

        for bad_now in [None, "now", float("nan"), float("inf")]:
            with self.subTest(bad_now=bad_now):
                res = select_route([r], req, bad_now)
                self.assertIsNone(res["route"])
                self.assertEqual(res["exclusions"][0]["reason"], "invalid_request")

        for bad_max_age in [-1, float("nan"), float("inf"), "60", None]:
            with self.subTest(bad_max_age=bad_max_age):
                res = select_route([r], req, self.now, max_age=bad_max_age)
                self.assertIsNone(res["route"])
                self.assertEqual(res["exclusions"][0]["reason"], "invalid_request")


class TestRouteLocalHealthErrors(unittest.TestCase):
    """Test that route-local health errors isolate to the affected route only."""

    def setUp(self):
        self.now = 100.0
        self.fresh_checked = 90.0

    def test_route_local_health_errors_do_not_taint_other_routes(self):
        """Route-local health parsing or schema defects exclude only the defective route."""
        healthy_1 = make_route(route_id="r-healthy-1", priority=2)
        healthy_2 = make_route(route_id="r-healthy-2", priority=1)

        corrupt_routes = [
            {"id": "r-corrupt-1", "provider": "codex", "model": "gpt-4o", "capabilities": ["code"],
             "permissions": ["read"], "data_scopes": ["scope-default"], "quota_scope_id": "s",
             "health": "string-not-dict", "priority": 0},
            {"id": "r-corrupt-2", "provider": "codex", "model": "gpt-4o", "capabilities": ["code"],
             "permissions": ["read"], "data_scopes": ["scope-default"], "quota_scope_id": "s",
             "health": None, "priority": 0},
            {"id": "r-corrupt-3", "provider": "codex", "model": "gpt-4o", "capabilities": ["code"],
             "permissions": ["read"], "data_scopes": ["scope-default"], "quota_scope_id": "s",
             "health": {"checked_at": "invalid-timestamp"}, "priority": 0},
        ]

        routes = [healthy_1, *corrupt_routes, healthy_2]
        req = make_request(allowed_ids=["r-healthy-1", "r-healthy-2", "r-corrupt-1", "r-corrupt-2", "r-corrupt-3"])

        res = select_route(routes, req, self.now)

        self.assertIsNotNone(res["route"])
        self.assertEqual(res["route"]["id"], "r-healthy-2")
        self.assertEqual([c["id"] for c in res["candidates"]], ["r-healthy-2", "r-healthy-1"])

        exc_map = {e["route_id"]: e["reason"] for e in res["exclusions"]}
        self.assertIn("r-corrupt-1", exc_map)
        self.assertIn("r-corrupt-2", exc_map)
        self.assertIn("r-corrupt-3", exc_map)


class TestNoSideEffectsAndPureFunction(unittest.TestCase):
    """Test that select_route is pure, makes no provider/network calls, and mutates no state."""

    def setUp(self):
        self.now = 100.0
        self.fresh_checked = 90.0

    def test_no_provider_calls_no_io_no_mutation(self):
        """Input dicts are unmodified and zero socket/HTTP/subprocess calls occur."""
        routes = [
            make_route(route_id="r1", priority=1),
            make_route(route_id="r2", priority=2),
        ]
        request = make_request(allowed_ids=["r1", "r2"])

        routes_copy = copy.deepcopy(routes)
        request_copy = copy.deepcopy(request)

        # Mock socket, urlopen, subprocess to detect forbidden external activity
        def forbidden_call(*args, **kwargs):
            raise RuntimeError("Forbidden external provider or network call detected!")

        original_socket = socket.socket
        original_urlopen = urllib.request.urlopen
        original_popen = subprocess.Popen

        try:
            socket.socket = forbidden_call
            urllib.request.urlopen = forbidden_call
            subprocess.Popen = forbidden_call

            res = select_route(routes, request, self.now)
        finally:
            socket.socket = original_socket
            urllib.request.urlopen = original_urlopen
            subprocess.Popen = original_popen

        # Inputs remained pristine
        self.assertEqual(routes, routes_copy)
        self.assertEqual(request, request_copy)

        # Result is correct
        self.assertIsNotNone(res["route"])
        self.assertEqual(res["route"]["id"], "r1")

    def test_idempotence_and_deterministic_output(self):
        """Multiple successive invocations return identical results."""
        routes = [make_route(route_id=f"r-{i}", priority=i) for i in range(5)]
        request = make_request(allowed_ids=[f"r-{i}" for i in range(5)])

        first = select_route(routes, request, self.now)
        for _ in range(20):
            again = select_route(routes, request, self.now)
            self.assertEqual(first, again)


class TestNonSecretExclusionsAndShapeContract(unittest.TestCase):
    """Test public return shape, exclusion sanitization, and no fallback action."""

    def setUp(self):
        self.now = 100.0
        self.fresh_checked = 90.0

    def test_public_return_shape_exact_keys(self):
        """Public return contains exactly route, candidates, exclusions."""
        req = make_request()
        res = select_route([], req, self.now)

        self.assertEqual(set(res.keys()), {"route", "candidates", "exclusions"})
        self.assertNotIn("action", res)
        self.assertNotIn("fallback", res)
        self.assertNotIn("reassign", res)

    def test_exclusions_contain_no_secrets(self):
        """Sensitive credentials in routes do not leak into structured exclusions."""
        sensitive_token = "secret-token-sk-1234567890abcdef"
        api_key = "sk-live-confidential-api-key"

        r = make_route(
            route_id="r-secret",
            used_percent=100.0,
            checked_at=self.fresh_checked,
        )
        r["api_key"] = api_key
        r["token"] = sensitive_token
        r["auth_header"] = f"Bearer {sensitive_token}"

        req = make_request(allowed_ids=["r-secret"])
        res = select_route([r], req, self.now)

        self.assertEqual(len(res["exclusions"]), 1)
        exc_str = str(res["exclusions"])
        self.assertNotIn(sensitive_token, exc_str)
        self.assertNotIn(api_key, exc_str)

    def test_no_candidate_returns_route_null_with_exclusions(self):
        """When no candidates match, route is None and exclusions give classified reasons."""
        r1 = make_route(route_id="r1", capabilities=["unsupported"])
        r2 = make_route(route_id="r2", permissions=["insufficient"])

        req = make_request(allowed_ids=["r1", "r2"], capability="code", required_permissions=["admin"])
        res = select_route([r1, r2], req, self.now)

        self.assertIsNone(res["route"])
        self.assertEqual(res["candidates"], [])
        self.assertEqual(len(res["exclusions"]), 2)

        reasons = {e["route_id"]: e["reason"] for e in res["exclusions"]}
        self.assertEqual(reasons["r1"], "capability_mismatch")
        self.assertEqual(reasons["r2"], "permission_denied")


if __name__ == "__main__":
    unittest.main()
