from pathlib import Path
import tempfile
import unittest

from board import Store
from worker_evidence import WorkerEvidence, import_retained_snapshot


class EvidenceCompletionTests(unittest.TestCase):
    def test_benchmark_provenance_and_failed_attempt_cost(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "state.db", schema_version=2)
            evidence = WorkerEvidence(store)
            saved = evidence.record({
                "source_url": "https://bench.example/results",
                "source_hash": "a" * 64,
                "benchmark": "local-project",
                "benchmark_version": "v1",
                "model": "configured-model",
                "harness": "exact-harness",
                "effort": "max",
                "task_class": "bugfix",
                "local": True,
                "independent": True,
                "results": [
                    {"accepted": False, "cost": 2, "duration_sec": 3},
                    {"accepted": True, "cost": 4, "duration_sec": 5},
                ],
                "reviewer_effort": 6,
            })
            self.assertEqual(saved["accepted_count"], 1)
            self.assertEqual(saved["failed_count"], 1)
            self.assertEqual(saved["cost_per_accepted"], 6)
            self.assertEqual(saved["total_time"], 14)
            self.assertTrue(saved["local_independent"])

    def test_zero_accepted_cost_is_unknown(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "state.db", schema_version=2)
            evidence = WorkerEvidence(store)
            saved = evidence.record({"source_url": "https://bench.example/fail", "source_hash": "b" * 64,
                                     "accepted_count": 0, "failed_count": 2, "total_cost": 9})
            self.assertIsNone(saved["cost_per_accepted"])

    def test_import_preserves_published_labels_and_noncommercial_policy(self):
        fixture = {"schema_version": 1, "source": {
            "url": "https://example.test/swe.json", "retrieved_at": "2026-09-21T22:00:00Z",
            "benchmark": "SWE-bench", "benchmark_version": "feed version unstated",
            "license": "repository LICENSE (inspect separately)"},
            "leaderboards": [{"name": "Verified", "results": [{
                "model_display": "Gemini 3.8 Flash", "agent": "unknown-harness",
                "resolved": 50, "cost": None, "reasoning_effort": None}]}]}
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "state.db", schema_version=2)
            saved = import_retained_snapshot(store, fixture)[0]
            self.assertEqual(saved["model_published"], "Gemini 3.8 Flash")
            self.assertEqual(saved["agent_published"], "unknown-harness")
            self.assertEqual(saved["redistribution"], "private_artifact_only")
            self.assertIsNone(saved["cost_per_accepted"])


if __name__ == "__main__":
    unittest.main()
