import time
import unittest

from health import normalize_quota
from routing import JevDecisionAdapter, select_route_economic


def route(route_id, *, quality=None, cost=None, quota=True):
    now = time.time()
    health = {"identity_verified": True, "availability": "available", "checked_at": now}
    if quota:
        health["quota"] = normalize_quota(10, 10080, now + 1000, now, route_id)
    value = {"id": route_id, "provider": "codex", "model": "example-codex-model-a",
             "priority": 1, "quota_scope_id": route_id, "capabilities": ["code"],
             "permissions": ["read"], "data_scopes": ["project"], "health": health}
    if quality is not None:
        value["quality_score"] = quality
    if cost is not None:
        value["total_cost"] = cost
    return value


class RoutingCompletionTests(unittest.TestCase):
    request = {"capability": "code", "allowed_ids": ["a", "b"],
               "required_permissions": ["read"], "data_scope": "project"}

    def test_quality_and_measured_cost_are_applied_after_safety_filters(self):
        result = select_route_economic([
            route("a", quality=.8, cost=1), route("b", quality=.9, cost=10)
        ], self.request, time.time())
        self.assertEqual(result["route"]["id"], "b")
        self.assertEqual(result["uncertainty"], "measured")

    def test_unknown_quota_requires_trusted_manual_policy(self):
        unknown = route("a", quality=.8, cost=1, quota=False)
        automatic = select_route_economic([unknown], {**self.request, "allowed_ids": ["a"]}, time.time())
        self.assertIsNone(automatic["route"])
        manual_request = {**self.request, "allowed_ids": ["a"],
                          "manual_policy": {"trusted": True, "allow_unknown_quota": True}}
        manual = select_route_economic([unknown], manual_request, time.time())
        self.assertEqual(manual["route"]["id"], "a")

    def test_jev_budget_zero_makes_no_call_and_malformed_response_falls_back(self):
        calls = []
        blocked = JevDecisionAdapter(lambda *args, **kwargs: calls.append(args), {"remaining": 0})
        result = blocked.decide(["a", "b"])
        self.assertEqual(result["fallback_reason"], "budget_blocked")
        self.assertEqual(calls, [])
        malformed = JevDecisionAdapter(lambda *args, **kwargs: {"choice": "bad", "probabilities": {"bad": 1}},
                                       {"remaining": 1})
        result = malformed.decide(["b", "a"], fallback_id="b")
        self.assertEqual(result["status"], "fallback")
        self.assertEqual(result["choice"], "b")


if __name__ == "__main__":
    unittest.main()
