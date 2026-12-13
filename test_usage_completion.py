import time
from pathlib import Path
import tempfile
import unittest

from board import Store
from health import route_health
from provider_health import UsageStore, collect


class UsageCompletionTests(unittest.TestCase):
    def _probe(self, profile, *, checked=None, secondary_used=10, ordinary=True):
        now = time.time() if checked is None else checked
        return {
            "provider": "codex", "profile": profile, "identity_verified": True,
            "availability": "available",
            "identity": {"account_id": "same-account", "source": "codex-native"},
            "checked_at": now,
            "raw_usage": {
                "accountId": "same-account", "ordinaryUsageAllowed": ordinary,
                "rateLimitsByLimitId": {"codex": {
                    "normalModelSlug": "example-codex-model-a",
                    "primary": {"windowDurationMins": 10080, "usedPercent": 22,
                                "resetsAt": now + 1000},
                    "secondary": {"windowDurationMins": 60, "usedPercent": secondary_used,
                                  "resetsAt": now + 60},
                    "credits": {"hasCredits": False, "unlimited": False, "balance": "0"},
                }},
            },
        }

    def test_account_pool_deduplicates_profiles_and_preserves_windows(self):
        first = collect("codex", native_probe=lambda _: self._probe("/profile-a"))
        second = collect("codex", native_probe=lambda _: self._probe("/profile-b"))
        self.assertEqual(first["account_pool_id"], second["account_pool_id"])
        self.assertNotEqual(first["profile_scope_id"], second["profile_scope_id"])
        self.assertEqual(len(first["windows"]), 2)
        self.assertEqual(first["quota"]["used_percent"], 22.0)
        self.assertEqual(first["credits"]["has_credits"], False)
        self.assertEqual(first["state"], "ready")

    def test_empty_native_windows_do_not_hide_codex_rate_limits(self):
        probe = self._probe("/profile")
        probe["raw_usage"]["windows"] = []  # NativeRuntime includes this key when it saw no window events.
        snapshot = collect("codex", native_probe=lambda _: probe)
        self.assertEqual(snapshot["state"], "ready")
        self.assertEqual(snapshot["quota"]["remaining_percent"], 78.0)
        self.assertEqual(len(snapshot["windows"]), 2)

    def test_stale_future_and_conflicting_windows_stay_unknown(self):
        old = time.time() - 1000
        stale = collect("codex", native_probe=lambda _: self._probe("/old", checked=old))
        self.assertEqual(stale["state"], "stale")
        future = collect("codex", native_probe=lambda _: self._probe("/future", checked=time.time() + 1000))
        self.assertEqual(future["state"], "unknown")
        conflicting = {"identity_verified": True, "availability": "available", "ordinary_usage_allowed": True,
                       "checked_at": 100, "windows": [
                           {"window_id": "w", "kind": "weekly", "model_scope": "all", "used": 1,
                            "remaining": 99, "limit": 100, "reset_at": 200, "checked_at": 100,
                            "source": "s", "confidence": "verified"},
                           {"window_id": "w", "kind": "weekly", "model_scope": "all", "used": 2,
                            "remaining": 98, "limit": 100, "reset_at": 200, "checked_at": 100,
                            "source": "s", "confidence": "verified"},
                       ]}
        self.assertEqual(route_health(conflicting, 110), "unknown")

    def test_zero_prepaid_credits_does_not_block_subscription(self):
        ready = collect("codex", native_probe=lambda _: self._probe("/profile"))
        self.assertEqual(ready["state"], "ready")
        blocked = collect("codex", native_probe=lambda _: self._probe("/profile", ordinary=False))
        self.assertEqual(blocked["state"], "quota_exhausted")

    def test_usage_store_round_trip_is_window_scoped(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "state.db", schema_version=2)
            usage = UsageStore(store)
            usage.record({"provider": "claude", "profile_id": "/max", "account_pool_id": None,
                          "window_id": "weekly", "checked_at": 100, "used": 39,
                          "remaining": 61, "limit": 100, "source": "Claude Code /usage"})
            rows = usage.list("claude")
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["remaining"], 61)


if __name__ == "__main__":
    unittest.main()
