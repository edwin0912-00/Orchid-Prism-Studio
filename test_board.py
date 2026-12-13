import concurrent.futures
from pathlib import Path
import tempfile
import unittest

from board import Store, select_route


class BoardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "state.sqlite"
        self.store = Store(self.path)
        self.job = self.store.submit("request-1", "Test fixture: no agent execution", self.temp.name)

    def test_replay_is_durable_and_conflicting_replay_fails(self):
        reopened = Store(self.path)
        self.assertEqual(self.job, reopened.submit("request-1", "Test fixture: no agent execution", self.temp.name))
        with self.assertRaises(ValueError):
            reopened.submit("request-1", "different content", self.temp.name)
        self.assertEqual(len(reopened.list()), 1)
        self.assertEqual(len(reopened.events()), 1)

    def test_only_one_concurrent_owner(self):
        def claim(index):
            try:
                return self.store.claim(self.job, f"owner-{index}")
            except ValueError:
                return None
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(claim, range(20)))
        self.assertEqual(sum(token is not None for token in results), 1)
        self.assertNotIn("token", self.store.list()[0])
        self.assertEqual(self.store.list()[0]['state'], 'leased')

    def test_completion_needs_explicit_review_and_correct_owner(self):
        token = self.store.claim(self.job, "chair")
        self.store.mark_running(self.job, token, 'codex', 'native-test-1')
        with self.assertRaises(ValueError):
            self.store.transition(self.job, "wrong-token", "awaiting_review")
        with self.assertRaises(ValueError):
            self.store.transition(self.job, token, "accepted")
        self.store.transition(self.job, token, "awaiting_review")
        self.assertEqual(self.store.list()[0]["state"], "awaiting_review")
        for decision in ('accepted', 'rejected'):
            with self.assertRaises(ValueError):
                self.store.transition(self.job, token, decision)
        self.assertEqual(self.store.list()[0]["state"], "awaiting_review")

    def test_uncertain_run_cannot_be_blindly_reclaimed(self):
        token = self.store.claim(self.job, "chair")
        self.store.transition(self.job, token, "needs_reconcile")
        with self.assertRaises(ValueError):
            self.store.claim(self.job, "replacement")
        self.store.transition(self.job, token, "failed")
        self.assertEqual([x["state"] for x in self.store.events()],
                         ["queued", "leased", "needs_reconcile", "failed"])

    def test_native_run_needs_lease_and_cannot_bind_two_jobs(self):
        token = self.store.claim(self.job, 'chair')
        with self.assertRaises(ValueError):
            self.store.mark_running(self.job, 'stale', 'codex', 'native-one')
        with self.assertRaises(ValueError):
            self.store.mark_running(self.job, token, 'codex', '')
        self.store.mark_running(self.job, token, 'codex', 'native-one')
        other = self.store.submit('other', 'another fixture', self.temp.name)
        other_token = self.store.claim(other, 'chair')
        with self.assertRaises(ValueError):
            self.store.mark_running(other, other_token, 'codex', 'native-one')

    def test_allowed_fallback_uses_configured_route_models(self):
        primary = {"id": "antigravity-primary", "provider": "antigravity", "model": "configured-model-a",
                 "state": "ready", "capabilities": ["code"], "priority": 1}
        fallback = {"id": "codex-fallback", "provider": "codex", "model": "configured-model-b",
                "state": "ready", "capabilities": ["code"], "priority": 2}
        self.assertEqual(select_route([primary, fallback], {"antigravity-primary", "codex-fallback"}, "code"), primary)
        unavailable = {**primary, "state": "quota_exhausted"}
        self.assertEqual(select_route([unavailable, fallback], {"antigravity-primary", "codex-fallback"}, "code"), fallback)
        self.assertIsNone(select_route([primary, fallback], set(), "code"))
        self.assertIsNone(select_route([primary, fallback], {"antigravity-primary", "codex-fallback"}, "native_gui"))


if __name__ == "__main__":
    unittest.main()
