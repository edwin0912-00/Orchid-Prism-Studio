"""Prism descriptor-driven UI checks using the frozen implementation fixtures."""

import json
from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parent
DESCRIPTOR = ROOT / "docs" / "implementation" / "prism-descriptor.json"
FIXTURE = ROOT / "docs" / "implementation" / "prism-snapshot-fixture.json"
PRISM = ROOT / "ui" / "prism.js"


class PrismUIContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.descriptor = json.loads(DESCRIPTOR.read_text(encoding="utf-8"))
        cls.fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        cls.source = PRISM.read_text(encoding="utf-8")

    def test_descriptor_has_the_five_views_and_frozen_actions(self):
        self.assertEqual([screen["screen_id"] for screen in self.descriptor["screens"]], ["project", "execution", "providers", "workers", "github"])
        action_ids = {action["action_id"] for action in self.descriptor["actions"]}
        for action_id in (
            "project.create", "project.attach", "task.create", "task.start", "queue.pause",
            "source.attach", "handoff.prepare", "handoff.activate", "attempt.cancel",
            "review.request", "review.decide", "repository.bind", "github.sync", "github.draft",
        ):
            self.assertIn(action_id, action_ids)

    def test_fixture_is_explicitly_marked_and_uses_stable_project_uri(self):
        data = self.fixture["data"]
        self.assertTrue(data["is_fixture"])
        self.assertRegex(data["project"]["uri"], r"^prism://project/[0-9a-f-]{36}$")
        self.assertEqual(data["project"]["id"], self.fixture["ref"]["object_id"])
        self.assertIn("Демонстраційні", self.source)

    def test_action_requests_are_revision_fenced_and_unknown_is_not_retried(self):
        for token in ("request_id", "expected_revision", "scope.ref", "adapter.action", "adapter.result", 'status !== "completed"', 'status === "unknown"'):
            self.assertIn(token, self.source)
        self.assertIn("state.pending", self.source)
        self.assertIn("operation_id", self.source)

    def test_target_state_gates_are_separate_from_backend_availability(self):
        for token in (
            "actionTargetGate", "Запуск доступний лише для запланованого завдання",
            "Скасувати можна лише підтверджену активну спробу", "Перевірка доступна після завершення завдання",
            "pendingRequests", "request_id: uuid()",
        ):
            self.assertIn(token, self.source)

    def test_catalog_creation_refreshes_catalog_before_selecting_result(self):
        for token in ("adapter.snapshot(null)", "createdProjectId", "adapter.result(result.operation_id)", "setProject(createdProjectId)"):
            self.assertIn(token, self.source)

    def test_integrated_context_source_delivery_and_native_mappings_are_rendered(self):
        for token in (
            "context.update", "native URI", "deliveryReceipt", "fingerprint", "check_runs",
            "row.evidence", "binding.local", "binding.github", "account_pool_id",
            "task.resume", "task.retry", "Підготуйте Git worktree перед запуском",
            "model_published", "agent_published", "published_metrics", "evidence_layer",
            "event.event_type", "event.object_id", "option === \"auto\"",
            "selectedHandoff", "candidate_native_id", "handoff.activate", "handoff.fail",
            "Обрано для дії",
            "owner.continue", "github.commit", "github.merge", "github.release", "github.initialize",
            "latest_result", "latest_review", "receipt-output",
        ):
            self.assertIn(token, self.source)

    def test_all_required_view_renderers_exist(self):
        for name in ("projectView", "executionView", "providerView", "workerView", "githubView", "taskDetail"):
            self.assertRegex(self.source, rf"function {name}\(")
        for token in ("loadingView", "unavailableView", "connectionState", "lastSnapshot", "eventCursor", "data.is_fixture"):
            self.assertIn(token, self.source)

    def test_untrusted_data_does_not_reach_markup(self):
        self.assertNotIn("innerHTML", self.source)
        self.assertNotIn("insertAdjacentHTML", self.source)
        self.assertIn("textContent", self.source)
        self.assertNotRegex(self.source, r"(?:https?|wss?)://")


if __name__ == "__main__":
    unittest.main()
