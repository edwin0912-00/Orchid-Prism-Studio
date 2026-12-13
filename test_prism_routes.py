import json
import hashlib
from pathlib import Path
import tempfile
import time
import unittest

from attempts import Attempts
from board import Store
from prism_routes import OpenRouterDecisionAdapter, RouteCatalog
from routing import JevDecisionAdapter
from worker_evidence import WorkerEvidence


def _route(route_id, *, priority=1, pool=None, project="project-a", model="example-codex-model-a", effort="medium"):
    value = {
        "id": route_id, "provider": "codex", "model": model, "effort": effort,
        "priority": priority, "capabilities": ["code"], "permissions": ["read"],
        "data_scopes": ["project"], "project_scopes": [project],
    }
    if pool is not None:
        value["configured_pool"] = pool
    return value


def _probe(route, *, account="account-a", usage=True, profile=None, checked_at=100.0):
    profile = profile or f"/profiles/{route['id']}"
    value = {
        "profile": profile, "checked_at": checked_at, "identity_verified": True,
        "availability": "available",
        "identity": {"account_id": account, "source": "native-rate-limits"},
    }
    if usage:
        value["raw_usage"] = {
            "source": "native-rate-limits", "accountId": account, "ordinaryUsageAllowed": True,
            "rateLimitsByLimitId": {"codex": {
                "normalModelSlug": "example-codex-model-a",
                "primary": {"windowDurationMins": 10080, "usedPercent": 20, "resetsAt": 1000},
                "secondary": {"windowDurationMins": 60, "usedPercent": 10, "resetsAt": 200},
            }},
        }
    return value


class RouteCatalogTests(unittest.TestCase):
    def test_account_catalog_excludes_unlisted_model_before_route_selection(self):
        blocked = _route('six', model='example-codex-model-not-listed')
        listed = _route('five', model='example-codex-model-a')

        def probe(route):
            value = _probe(route)
            value['available_models'] = ['example-codex-model-a']
            value['model_access'] = 'listed' if route['id'] == 'five' else 'not_listed'
            if route['id'] == 'six':
                value['availability'] = 'unavailable'
                value['model_access_reason'] = 'model_not_in_account_catalog'
            return value

        catalog = RouteCatalog(None, [blocked, listed], probe, {})
        decision = catalog.recommend({'capability': 'code', 'project_scope': 'project-a'}, now=110)
        self.assertEqual(decision['route_id'], 'five')
        self.assertTrue(any(item['route_id'] == 'six' and item['reason'] == 'health_unavailable'
                            for item in decision['exclusions']))
        six = next(item for item in catalog.route_snapshot() if item['id'] == 'six')
        self.assertEqual(six['reason'], 'model_not_in_account_catalog')
        self.assertEqual(six['health']['model_access'], 'not_listed')

    def test_live_probe_finishing_after_the_request_clock_is_fresh_not_future(self):
        route = _route('slow')

        def slow_probe(value):
            time.sleep(0.05)
            observed = _probe(value, checked_at=time.time())
            limits = observed["raw_usage"]["rateLimitsByLimitId"]["codex"]
            limits["primary"]["resetsAt"] = time.time() + 3600
            limits["secondary"]["resetsAt"] = time.time() + 600
            return observed

        catalog = RouteCatalog(None, [route], slow_probe, {})
        decision = catalog.recommend({'capability': 'code', 'project_scope': 'project-a'})
        self.assertEqual(decision['route_id'], 'slow', decision['exclusions'])

    def test_probe_stamped_in_the_future_stays_unknown(self):
        route = _route('ahead')
        catalog = RouteCatalog(None, [route], lambda value: _probe(value, checked_at=time.time() + 3600), {})
        decision = catalog.recommend({'capability': 'code', 'project_scope': 'project-a'})
        self.assertIsNone(decision['route_id'])
        self.assertEqual(decision['exclusions'][0]['reason'], 'health_unknown')

    def test_measured_quality_policy_precedes_default_priority(self):
        a, b = _route('a', priority=1), _route('b', priority=2)
        a['quality_score'], b['quality_score'] = .4, .9
        catalog = RouteCatalog(None, [a, b], _probe, {'quality_floor': .8})
        decision = catalog.recommend({'capability': 'code', 'project_scope': 'project-a'}, now=110)
        self.assertEqual(decision['route_id'], 'b')
        self.assertTrue(any(x['route_id'] == 'a' and x['reason'] == 'quality_below_floor' for x in decision['exclusions']))

    def test_fresh_probes_are_normalized_persisted_and_pool_deduplicated(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "state.sqlite", schema_version=2)
            calls = []

            def probe(route):
                calls.append(route["id"])
                return _probe(route, profile=f"/profiles/{route['id']}")

            catalog = RouteCatalog(store, [_route("b", priority=2), _route("a", priority=1)], probe, {})
            routes = catalog.safe_routes(now=110)
            self.assertEqual(calls, ["b", "a"])
            self.assertEqual([route["id"] for route in routes], ["a"])
            self.assertEqual(routes[0]["account_pool_id"], "codex:account:" + __import__("hashlib").sha256(
                b"codex\0native-rate-limits\0account-a"
            ).hexdigest())
            self.assertTrue(routes[0]["profile_scope_id"].startswith("codex:profile:"))
            self.assertEqual(len(routes[0]["windows"]), 2)
            self.assertEqual(routes[0]["freshness"]["state"], "ready")
            with store.connect() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM prism_usage_snapshots").fetchone()[0], 4)

    def test_unknown_quota_is_automatic_exclusion_but_explicit_manual_policy_can_use_it(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "state.sqlite", schema_version=2)
            route = _route("unknown")
            catalog = RouteCatalog(store, [route], lambda _: _probe(route, usage=False), {})
            request = {"capability": "code", "allowed_ids": ["unknown"],
                       "required_permissions": ["read"], "data_scope": "project", "project_scope": "project-a"}
            automatic = catalog.recommend(request, now=110)
            self.assertIsNone(automatic["route"])
            self.assertEqual(automatic["exclusions"][-1]["reason"], "health_unknown")
            manual = catalog.recommend({**request, "manual_policy": {"trusted": True, "allow_unknown_quota": True}}, now=110)
            self.assertEqual(manual["route_id"], "unknown")
            self.assertFalse(manual["launched"])

    def test_persisted_native_session_blocks_shared_pool(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            store = Store(root / "state.sqlite", schema_version=2)
            job = store.submit("request", "task", root)
            token = store.claim(job, "owner")
            attempts = Attempts(store)
            prepared = attempts.prepare(job, token, "attempt", "hash", "codex", "busy")
            attempts.acknowledge(prepared["id"], token, native_handle={
                "runtime": "codex", "profile": "/profiles/busy", "workspace": str(root),
                "native_session_id": "thread-busy", "thread_id": "thread-busy", "turn_id": "turn-busy",
                "model": "example-codex-model-a", "effort": "medium",
                "account_pool_id": "codex:account:" + hashlib.sha256(
                    b"codex\0native-rate-limits\0busy"
                ).hexdigest(),
            })
            route = _route("busy", priority=1)
            catalog = RouteCatalog(store, [route], lambda _: _probe(route, account="busy"), {})
            result = catalog.recommend({"capability": "code", "allowed_ids": ["busy"],
                                       "required_permissions": ["read"], "data_scope": "project",
                                       "project_scope": "project-a"}, now=110)
            self.assertIsNone(result["route"])
            self.assertEqual(result["exclusions"][-1]["reason"], "account_pool_concurrency")
            self.assertIn("sqlite:native_sessions", result["exclusions"][-1]["evidence_refs"])

    def test_local_evidence_requires_exact_route_model_and_effort(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "state.sqlite", schema_version=2)
            route = _route("local")
            WorkerEvidence(store).record({
                "source_url": "local://accepted", "source_hash": "e" * 64,
                "route_id": "local", "model": "example-codex-model-a", "effort": "medium", "local": True,
                "accepted_count": 1, "failed_count": 2,
            })
            catalog = RouteCatalog(store, [route], lambda _: _probe(route), {})
            result = catalog.recommend({"capability": "code", "allowed_ids": ["local"],
                                       "required_permissions": ["read"], "data_scope": "project",
                                       "project_scope": "project-a"}, now=110)
            self.assertEqual(result["route_id"], "local")
            evidence = result["route"]["worker_evidence"]
            self.assertEqual([(row["accepted_count"], row["failed_count"]) for row in evidence], [(1, 2)])
            self.assertEqual(evidence[0]["model"], "example-codex-model-a")
            self.assertEqual(evidence[0]["effort"], "medium")
            self.assertNotIn("quality_score", result["route"])
            self.assertNotIn("cost", result["route"])


class OpenRouterDecisionTests(unittest.TestCase):
    def test_injected_jev_typeerror_is_one_attempt(self):
        calls = []

        def caller(*args, **kwargs):
            calls.append((args, kwargs))
            raise TypeError("ambiguous provider failure")

        result = JevDecisionAdapter(caller, {"budget": 1}).decide(["a", "b"])
        self.assertEqual(result["fallback_reason"], "decision_outage_or_malformed_response")
        self.assertEqual(len(calls), 1)

    def test_no_budget_or_key_means_no_paid_call(self):
        calls = []
        adapter = OpenRouterDecisionAdapter({"budget": 0}, env={"OPENROUTER_API_KEY": "secret"},
                                            opener=lambda *args, **kwargs: calls.append(args))
        result = adapter.decide(["a", "b"])
        self.assertEqual(result["fallback_reason"], "budget_blocked")
        self.assertEqual(calls, [])
        adapter = OpenRouterDecisionAdapter({"budget": 1}, env={}, opener=lambda *args, **kwargs: calls.append(args))
        self.assertEqual(adapter.decide(["a", "b"])["fallback_reason"], "env_key_missing")
        self.assertEqual(calls, [])

    def test_openrouter_payload_and_answer_are_actual_decisions_shape(self):
        calls = []

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def read(self):
                return json.dumps({"model": "~typesafe/jev-latest", "answers": {
                    "tool": {"type": "choice", "choice": "b", "probabilities": {"a": .2, "b": .8}}
                }}).encode()

        def opener(request, *, timeout):
            calls.append((request, timeout))
            return Response()

        adapter = OpenRouterDecisionAdapter({"budget": 1}, env={"OPENROUTER_API_KEY": "secret"}, opener=opener)
        result = adapter.decide(["a", "b"], {"capability": "code"})
        self.assertEqual(result["choice"], "b")
        self.assertEqual(len(calls), 1)
        payload = json.loads(calls[0][0].data)
        self.assertEqual(set(payload), {"state", "model", "questions"})
        self.assertEqual(payload["model"], "~typesafe/jev-latest")
        self.assertEqual(payload["questions"]["tool"]["type"], "choice")
        self.assertNotIn("candidate_ids", payload)
        self.assertLessEqual(calls[0][1], 30)


if __name__ == "__main__":
    unittest.main()
