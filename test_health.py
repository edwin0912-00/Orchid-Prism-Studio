"""Unit tests for Orchid-1 route health policy, quota normalization, and selection."""

import math
import unittest

from health import eligible_routes, normalize_quota, route_health


class TestNormalizeQuota(unittest.TestCase):
    """Test normalize_quota pure function edge cases and validation."""

    def test_valid_quota_calculation(self):
        q = normalize_quota(25.0, 10080, resets_at=1700000000.0, checked_at=1699990000.0, scope_id="scope-1")
        self.assertEqual(q["used_percent"], 25.0)
        self.assertEqual(q["remaining_percent"], 75.0)
        self.assertEqual(q["window_minutes"], 10080)
        self.assertEqual(q["resets_at"], 1700000000.0)
        self.assertEqual(q["checked_at"], 1699990000.0)
        self.assertEqual(q["scope_id"], "scope-1")

    def test_positional_arguments_weekly_default(self):
        q = normalize_quota(0.0, 10080, None, 1000.0, "default-scope")
        self.assertEqual(q["used_percent"], 0.0)
        self.assertEqual(q["remaining_percent"], 100.0)
        self.assertEqual(q["window_minutes"], 10080)
        self.assertEqual(q["scope_id"], "default-scope")

    def test_unknown_used_percent_remains_none(self):
        q = normalize_quota(None, 60, resets_at=None, checked_at=500.0, scope_id="unknown-scope")
        self.assertIsNone(q["used_percent"])
        self.assertIsNone(q["remaining_percent"])
        self.assertNotEqual(q["remaining_percent"], 100.0)

    def test_used_percent_boundary_values(self):
        q0 = normalize_quota(0.0, checked_at=100.0, scope_id="s0")
        self.assertEqual(q0["remaining_percent"], 100.0)

        q100 = normalize_quota(100.0, checked_at=100.0, scope_id="s100")
        self.assertEqual(q100["remaining_percent"], 0.0)

        for out_of_range in (-0.01, -10.0, 100.01, 150.0):
            with self.assertRaises(ValueError):
                normalize_quota(out_of_range, checked_at=100.0, scope_id="s")

    def test_reject_bool_and_invalid_used_percent(self):
        for bad_val in (True, False):
            with self.assertRaises((TypeError, ValueError)):
                normalize_quota(bad_val, checked_at=100.0, scope_id="s")

        for bad_val in (float("nan"), float("inf"), float("-inf"), "50", [50]):
            with self.assertRaises((TypeError, ValueError)):
                normalize_quota(bad_val, checked_at=100.0, scope_id="s")

    def test_reject_invalid_window_minutes(self):
        for bad_win in (0, -1, -60, float("nan"), float("inf"), True, False, "10080"):
            with self.assertRaises((ValueError, TypeError)):
                normalize_quota(50.0, window_minutes=bad_win, checked_at=100.0, scope_id="s")

    def test_reject_invalid_checked_at(self):
        for bad_checked in (None, True, False, float("nan"), float("inf"), "100"):
            with self.assertRaises((ValueError, TypeError)):
                normalize_quota(50.0, checked_at=bad_checked, scope_id="s")

    def test_resets_at_validation(self):
        q = normalize_quota(50.0, resets_at=None, checked_at=100.0, scope_id="s1")
        self.assertIsNone(q["resets_at"])

        q2 = normalize_quota(50.0, resets_at=200.0, checked_at=100.0, scope_id="s1")
        self.assertEqual(q2["resets_at"], 200.0)

        for bad_val in (True, False, float("nan"), float("inf"), "200"):
            with self.assertRaises((TypeError, ValueError)):
                normalize_quota(50.0, resets_at=bad_val, checked_at=100.0, scope_id="s1")

    def test_reject_missing_empty_invalid_scope_id(self):
        with self.assertRaises((ValueError, TypeError)):
            normalize_quota(50.0, checked_at=100.0, scope_id=None)

        for empty in ("", "   ", "\t\n"):
            with self.assertRaises(ValueError):
                normalize_quota(50.0, checked_at=100.0, scope_id=empty)

        for bad_type in (123, ["s1"], {"id": "s1"}, True):
            with self.assertRaises(TypeError):
                normalize_quota(50.0, checked_at=100.0, scope_id=bad_type)


class TestRouteHealth(unittest.TestCase):
    """Test route_health status determination, precedence, and edge cases."""

    def test_positive_native_windows_do_not_override_unknown_route_identity(self):
        ready = {"identity_verified": True, "availability": "available", "checked_at": 100,
                 "windows": [{"window_id": "w", "kind": "weekly", "model_scope": "all",
                              "used": 20, "remaining": 80, "limit": 100, "reset_at": 200,
                              "checked_at": 100, "source": "native", "confidence": "verified"}]}
        self.assertEqual(route_health(ready, 110), "ready")
        self.assertEqual(route_health({**ready, "availability": "unknown"}, 110), "unknown")
        self.assertEqual(route_health({**ready, "identity_verified": None}, 110), "unknown")

    def test_eight_provider_availability_combinations(self):
        now = 100.0
        checked_at = 90.0

        q_pos = normalize_quota(50.0, 10080, resets_at=1000.0, checked_at=checked_at, scope_id="s")
        q_zero = normalize_quota(100.0, 10080, resets_at=1000.0, checked_at=checked_at, scope_id="s")

        # Combo 1: True, available, positive quota -> ready
        s1 = {"identity_verified": True, "availability": "available", "checked_at": checked_at, "quota": q_pos}
        self.assertEqual(route_health(s1, now), "ready")

        # Combo 2: True, available, zero quota -> quota_exhausted
        s2 = {"identity_verified": True, "availability": "available", "checked_at": checked_at, "quota": q_zero}
        self.assertEqual(route_health(s2, now), "quota_exhausted")

        # Combo 3: True, unavailable, positive quota -> unavailable
        s3 = {"identity_verified": True, "availability": "unavailable", "checked_at": checked_at, "quota": q_pos}
        self.assertEqual(route_health(s3, now), "unavailable")

        # Combo 4: True, unavailable, zero quota -> unavailable
        s4 = {"identity_verified": True, "availability": "unavailable", "checked_at": checked_at, "quota": q_zero}
        self.assertEqual(route_health(s4, now), "unavailable")

        # Combo 5: False, available, positive quota -> auth_required
        s5 = {"identity_verified": False, "availability": "available", "checked_at": checked_at, "quota": q_pos}
        self.assertEqual(route_health(s5, now), "auth_required")

        # Combo 6: False, available, zero quota -> auth_required
        s6 = {"identity_verified": False, "availability": "available", "checked_at": checked_at, "quota": q_zero}
        self.assertEqual(route_health(s6, now), "auth_required")

        # Combo 7: False, unavailable, positive quota -> auth_required
        s7 = {"identity_verified": False, "availability": "unavailable", "checked_at": checked_at, "quota": q_pos}
        self.assertEqual(route_health(s7, now), "auth_required")

        # Combo 8: False, unavailable, zero quota -> auth_required
        s8 = {"identity_verified": False, "availability": "unavailable", "checked_at": checked_at, "quota": q_zero}
        self.assertEqual(route_health(s8, now), "auth_required")

    def test_explicit_reasons_retained_when_stale(self):
        now = 200.0
        stale_checked_at = 100.0  # now - checked_at = 100 > max_age(60)
        q = normalize_quota(50.0, 10080, resets_at=1000.0, checked_at=stale_checked_at, scope_id="s")

        # auth_required retained
        s_auth = {"identity_verified": True, "availability": "auth_required", "checked_at": stale_checked_at, "quota": q}
        self.assertEqual(route_health(s_auth, now, max_age=60), "auth_required")

        # identity False retained
        s_unauth = {"identity_verified": False, "availability": "available", "checked_at": stale_checked_at, "quota": q}
        self.assertEqual(route_health(s_unauth, now, max_age=60), "auth_required")

        # unavailable retained
        s_unavail = {"identity_verified": True, "availability": "unavailable", "checked_at": stale_checked_at, "quota": q}
        self.assertEqual(route_health(s_unavail, now, max_age=60), "unavailable")

        # missing retained
        s_missing = {"identity_verified": True, "availability": "missing", "checked_at": stale_checked_at, "quota": q}
        self.assertEqual(route_health(s_missing, now, max_age=60), "unavailable")

        # incompatible retained
        s_incompat = {"identity_verified": True, "availability": "incompatible", "checked_at": stale_checked_at, "quota": q}
        self.assertEqual(route_health(s_incompat, now, max_age=60), "unavailable")

    def test_stale_and_future_timestamps(self):
        now = 100.0
        q_fresh = normalize_quota(50.0, 10080, resets_at=1000.0, checked_at=90.0, scope_id="s")
        s_fresh = {"identity_verified": True, "availability": "available", "checked_at": 90.0, "quota": q_fresh}
        self.assertEqual(route_health(s_fresh, now, max_age=60), "ready")

        # Stale: checked_at = 30 -> age 70 > 60 -> stale
        s_stale = {"identity_verified": True, "availability": "available", "checked_at": 30.0, "quota": q_fresh}
        self.assertEqual(route_health(s_stale, now, max_age=60), "stale")

        # Stale cannot be ready even with fresh quota
        self.assertNotEqual(route_health(s_stale, now, max_age=60), "ready")

        # Future timestamp -> unknown
        s_future = {"identity_verified": True, "availability": "available", "checked_at": 105.0, "quota": q_fresh}
        self.assertEqual(route_health(s_future, now, max_age=60), "unknown")

    def test_quota_clock_and_reset_invariants(self):
        now = 110.0
        # Stale quota own checked_at=1 with identity checked_at=100
        q_stale = normalize_quota(20.0, 10080, resets_at=1000.0, checked_at=1.0, scope_id="scope-a")
        s_stale_quota = {"identity_verified": True, "availability": "available", "checked_at": 100.0, "quota": q_stale}
        self.assertEqual(route_health(s_stale_quota, now, max_age=60), "stale")

        # Reset in the past: resets_at=105, checked_at=100, now=110 -> reset passed, not fresh
        q_expired_reset = normalize_quota(20.0, 10080, resets_at=105.0, checked_at=100.0, scope_id="scope-a")
        s_expired = {"identity_verified": True, "availability": "available", "checked_at": 100.0, "quota": q_expired_reset}
        self.assertEqual(route_health(s_expired, now, max_age=60), "stale")

        # Future quota checked_at=120, now=110 -> unknown
        q_future = normalize_quota(20.0, 10080, resets_at=1000.0, checked_at=120.0, scope_id="scope-a")
        s_future = {"identity_verified": True, "availability": "available", "checked_at": 100.0, "quota": q_future}
        self.assertEqual(route_health(s_future, now, max_age=60), "unknown")

    def test_malformed_quota_fields(self):
        now = 100.0
        # remaining_percent > 100
        s_over = {"identity_verified": True, "availability": "available", "checked_at": 90.0,
                  "quota": {"remaining_percent": 110.0, "used_percent": -10.0, "scope_id": "s", "checked_at": 90.0}}
        self.assertEqual(route_health(s_over, now), "unknown")

        # missing scope_id
        s_no_scope = {"identity_verified": True, "availability": "available", "checked_at": 90.0,
                      "quota": {"remaining_percent": 50.0, "used_percent": 50.0, "checked_at": 90.0}}
        self.assertEqual(route_health(s_no_scope, now), "unknown")

        # inconsistent used / remaining percent
        s_inconsistent = {"identity_verified": True, "availability": "available", "checked_at": 90.0,
                          "quota": {"remaining_percent": 50.0, "used_percent": 80.0, "scope_id": "s", "checked_at": 90.0}}
        self.assertEqual(route_health(s_inconsistent, now), "unknown")

    def test_unknown_quota_and_availability(self):
        now = 100.0
        # quota is None
        s_none_quota = {"identity_verified": True, "availability": "available", "checked_at": 90.0, "quota": None}
        self.assertEqual(route_health(s_none_quota, now), "unknown")

        # unknown remaining_percent
        s_un_rem = {"identity_verified": True, "availability": "available", "checked_at": 90.0,
                    "quota": normalize_quota(None, checked_at=90.0, scope_id="s")}
        self.assertEqual(route_health(s_un_rem, now), "unknown")

        # Non-standard availability string (must be strictly 'available')
        for non_avail in ("ready", "active", "online", "ok"):
            s_odd = {"identity_verified": True, "availability": non_avail, "checked_at": 90.0,
                     "quota": normalize_quota(50.0, checked_at=90.0, scope_id="s")}
            self.assertEqual(route_health(s_odd, now), "unknown")

    def test_expired_reset_quota_does_not_become_fresh_automatically(self):
        now = 500.0
        checked_at = 480.0
        resets_at = 400.0  # reset was in the past

        s_expired = {
            "identity_verified": True,
            "availability": "available",
            "checked_at": checked_at,
            "quota": normalize_quota(100.0, resets_at=resets_at, checked_at=checked_at, scope_id="s"),
        }
        self.assertEqual(route_health(s_expired, now), "quota_exhausted")


class TestEligibleRoutes(unittest.TestCase):
    """Test eligible_routes filtering, priority sorting, and shared quota reconciliation."""

    def setUp(self):
        self.now = 100.0
        self.fresh_checked = 90.0

    def test_shared_quota_conservative_exclusion(self):
        q1 = normalize_quota(100.0, 10080, resets_at=1000.0, checked_at=self.fresh_checked, scope_id="scope-team")
        q2 = normalize_quota(20.0, 10080, resets_at=1000.0, checked_at=self.fresh_checked, scope_id="scope-team")
        q3 = normalize_quota(30.0, 10080, resets_at=1000.0, checked_at=self.fresh_checked, scope_id="scope-isolated")

        routes = [
            {"id": "r1", "provider": "codex", "model": "gpt-4o", "capabilities": ["code"],
             "health": {"identity_verified": True, "availability": "available", "checked_at": self.fresh_checked, "quota": q1},
             "priority": 1, "quota_scope_id": "scope-team"},
            {"id": "r2", "provider": "codex", "model": "gpt-4o", "capabilities": ["code"],
             "health": {"identity_verified": True, "availability": "available", "checked_at": self.fresh_checked, "quota": q2},
             "priority": 2, "quota_scope_id": "scope-team"},
            {"id": "r3", "provider": "claude", "model": "claude-3-5-sonnet", "capabilities": ["code"],
             "health": {"identity_verified": True, "availability": "available", "checked_at": self.fresh_checked, "quota": q3},
             "priority": 3, "quota_scope_id": "scope-isolated"},
        ]
        allowed = ["r1", "r2", "r3"]
        eligible = eligible_routes(routes, allowed, "code", self.now)
        eligible_ids = [r["id"] for r in eligible]

        self.assertNotIn("r1", eligible_ids)
        self.assertNotIn("r2", eligible_ids)
        self.assertIn("r3", eligible_ids)

    def test_stale_exhaustion_in_shared_scope_does_not_exclude_scope(self):
        # Route 1 has 0% quota but its observation is stale (checked_at = 10 -> age 90 > 60)
        q1 = normalize_quota(100.0, 10080, resets_at=1000.0, checked_at=10.0, scope_id="scope-team")
        q2 = normalize_quota(20.0, 10080, resets_at=1000.0, checked_at=self.fresh_checked, scope_id="scope-team")

        routes = [
            {"id": "r1", "provider": "codex", "model": "gpt-4o", "capabilities": ["code"],
             "health": {"identity_verified": True, "availability": "available", "checked_at": 10.0, "quota": q1},
             "priority": 1, "quota_scope_id": "scope-team"},
            {"id": "r2", "provider": "codex", "model": "gpt-4o", "capabilities": ["code"],
             "health": {"identity_verified": True, "availability": "available", "checked_at": self.fresh_checked, "quota": q2},
             "priority": 2, "quota_scope_id": "scope-team"},
        ]
        eligible = eligible_routes(routes, ["r1", "r2"], "code", self.now)
        self.assertEqual([r["id"] for r in eligible], ["r2"])

    def test_configured_antigravity_models_remain_eligible(self):
        q = normalize_quota(20.0, 10080, resets_at=1000.0, checked_at=self.fresh_checked, scope_id="s")
        h = {"identity_verified": True, "availability": "available", "checked_at": self.fresh_checked, "quota": q}

        routes = [
            {"id": "ag-primary", "provider": "antigravity", "model": "configured-model-a", "capabilities": ["fast"],
             "health": h, "priority": 1, "quota_scope_id": "s"},
            {"id": "ag-secondary", "provider": "antigravity", "model": "configured-model-b", "capabilities": ["fast"],
             "health": h, "priority": 2, "quota_scope_id": "s"},
            {"id": "ag-tertiary", "provider": "antigravity", "model": "configured-model-c", "capabilities": ["fast"],
             "health": h, "priority": 3, "quota_scope_id": "s"},
            {"id": "claude-model", "provider": "claude", "model": "claude-3-7-sonnet", "capabilities": ["fast"],
             "health": h, "priority": 4, "quota_scope_id": "s"},
            {"id": "codex-model", "provider": "codex", "model": "custom-gpt-model", "capabilities": ["fast"],
             "health": h, "priority": 5, "quota_scope_id": "s"},
        ]
        allowed = ["ag-primary", "ag-secondary", "ag-tertiary", "claude-model", "codex-model"]
        eligible = eligible_routes(routes, allowed, "fast", self.now)
        eligible_ids = [r["id"] for r in eligible]

        self.assertIn("ag-primary", eligible_ids)
        self.assertIn("ag-secondary", eligible_ids)
        self.assertIn("ag-tertiary", eligible_ids)
        self.assertIn("claude-model", eligible_ids)
        self.assertIn("codex-model", eligible_ids)

    def test_reject_string_health_and_scope_mismatch(self):
        q = normalize_quota(20.0, 10080, resets_at=1000.0, checked_at=self.fresh_checked, scope_id="scope-real")
        h = {"identity_verified": True, "availability": "available", "checked_at": self.fresh_checked, "quota": q}

        # String health shortcut rejected
        r_str = {"id": "r_str", "provider": "codex", "model": "m", "capabilities": ["code"],
                 "health": "ready", "priority": 1, "quota_scope_id": "scope-real"}
        self.assertEqual(eligible_routes([r_str], {"r_str"}, "code", self.now), [])

        # Missing quota_scope_id rejected
        r_no_scope = {"id": "r_no_scope", "provider": "codex", "model": "m", "capabilities": ["code"],
                      "health": h, "priority": 1}
        self.assertEqual(eligible_routes([r_no_scope], {"r_no_scope"}, "code", self.now), [])

        # Mismatched scope_id rejected
        r_mismatch = {"id": "r_mismatch", "provider": "codex", "model": "m", "capabilities": ["code"],
                      "health": h, "priority": 1, "quota_scope_id": "scope-fake"}
        self.assertEqual(eligible_routes([r_mismatch], {"r_mismatch"}, "code", self.now), [])

    def test_permission_allowed_ids_and_capabilities(self):
        q = normalize_quota(20.0, 10080, resets_at=1000.0, checked_at=self.fresh_checked, scope_id="s")
        h = {"identity_verified": True, "availability": "available", "checked_at": self.fresh_checked, "quota": q}

        routes = [
            {"id": "r1", "provider": "codex", "model": "gpt-4o", "capabilities": ["code"], "health": h, "priority": 1, "quota_scope_id": "s"},
            {"id": "r2", "provider": "codex", "model": "gpt-4o", "capabilities": ["review"], "health": h, "priority": 2, "quota_scope_id": "s"},
            {"id": "r3", "provider": "codex", "model": "gpt-4o", "capabilities": ["code"], "health": h, "priority": 3, "quota_scope_id": "s"},
        ]
        eligible = eligible_routes(routes, ["r1", "r2"], "code", self.now)
        self.assertEqual([r["id"] for r in eligible], ["r1"])

    def test_deterministic_priority_and_id_ordering(self):
        q = normalize_quota(20.0, 10080, resets_at=1000.0, checked_at=self.fresh_checked, scope_id="s")
        h = {"identity_verified": True, "availability": "available", "checked_at": self.fresh_checked, "quota": q}

        routes = [
            {"id": "route-c", "provider": "codex", "model": "gpt-4o", "capabilities": ["exec"], "health": h, "priority": 10, "quota_scope_id": "s"},
            {"id": "route-z", "provider": "codex", "model": "gpt-4o", "capabilities": ["exec"], "health": h, "priority": 0, "quota_scope_id": "s"},
            {"id": "route-a", "provider": "codex", "model": "gpt-4o", "capabilities": ["exec"], "health": h, "priority": 0, "quota_scope_id": "s"},
            {"id": "route-b", "provider": "codex", "model": "gpt-4o", "capabilities": ["exec"], "health": h, "priority": 5, "quota_scope_id": "s"},
        ]
        eligible = eligible_routes(routes, ["route-c", "route-z", "route-a", "route-b"], "exec", self.now)
        self.assertEqual([r["id"] for r in eligible], ["route-a", "route-z", "route-b", "route-c"])

    def test_empty_and_edge_inputs(self):
        self.assertEqual(eligible_routes([], ["r1"], "code", self.now), [])
        self.assertEqual(eligible_routes(None, ["r1"], "code", self.now), [])
        self.assertEqual(eligible_routes([{"id": "r1"}], [], "code", self.now), [])
        self.assertEqual(eligible_routes([{"id": "r1"}], None, "code", self.now), [])


if __name__ == "__main__":
    unittest.main()
