"""Unit tests for Orchid P07 pure durable peer-board evidence ledger."""

import math
from pathlib import Path
import tempfile
import unittest

from board import Store
from board_review import Board


class TestBoardReview(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.db_path = Path(self.temp_dir.name) / "state.sqlite"
        self.store = Store(self.db_path)
        self.board = Board(self.store)

    # 1. Two-distinct-advisor minimum
    def test_two_distinct_advisor_minimum(self):
        b = self.board.open("key-two-advisor", "hash-1", "chair-lead")
        # Only chair records advice -> distinct advisors = 1
        self.board.record_advice(
            b["id"], "chair-lead", "chair", "Initial analysis", "Approve proposal", 0.9
        )
        with self.assertRaises(ValueError) as ctx:
            self.board.summarize(b["id"], expected_version=1)
        self.assertIn("two-distinct-advisor minimum not met", str(ctx.exception))

        # Second distinct advisor records advice -> distinct advisors = 2
        self.board.record_advice(
            b["id"], "peer-alpha", "peer", "Independent review", "Needs tests", 0.8
        )
        summary = self.board.summarize(b["id"], expected_version=1)
        self.assertEqual(summary["advisor_count"], 2)
        self.assertEqual(summary["distinct_advisors"], ["chair-lead", "peer-alpha"])
        self.assertTrue(summary["requires_root_review"])

    # 2. Chair presence required in summary
    def test_chair_presence_required(self):
        b = self.board.open("key-chair-presence", "hash-1", "chair-lead")
        # Two distinct peers record advice, but chair has NOT recorded advice
        self.board.record_advice(
            b["id"], "peer-alpha", "peer", "Peer 1 evidence", "Rec 1", 0.75
        )
        self.board.record_advice(
            b["id"], "peer-beta", "peer", "Peer 2 evidence", "Rec 2", 0.85
        )
        with self.assertRaises(ValueError) as ctx:
            self.board.summarize(b["id"], expected_version=1)
        self.assertIn("chair record missing", str(ctx.exception))

        # Chair records advice -> summary succeeds
        self.board.record_advice(
            b["id"], "chair-lead", "chair", "Chair synthesized take", "Rec Chair", 0.95
        )
        summary = self.board.summarize(b["id"], expected_version=1)
        self.assertEqual(summary["advisor_count"], 3)
        self.assertIn("chair-lead", summary["distinct_advisors"])

    # 3. Duplicate advisor can submit multiple records but counts once for distinctness
    def test_duplicate_advisor_multiple_records_counts_once(self):
        b = self.board.open("key-multi-rec", "hash-1", "chair-lead")
        # Advisor submits 3 separate advice records
        self.board.record_advice(
            b["id"], "peer-alpha", "peer", "Point 1: unit test results", "Fix bug A", 0.8
        )
        self.board.record_advice(
            b["id"], "peer-alpha", "peer", "Point 2: benchmark timing", "Optimize query", 0.85
        )
        self.board.record_advice(
            b["id"], "peer-alpha", "peer", "Point 3: security scan", "Sanitize inputs", 0.9
        )

        # Only 1 distinct advisor so far -> cannot summarize
        with self.assertRaises(ValueError):
            self.board.summarize(b["id"], expected_version=1)

        # Chair submits 1 record -> now 2 distinct advisors, 4 total records
        self.board.record_advice(
            b["id"], "chair-lead", "chair", "Chair assessment", "Proceed with caution", 0.95
        )
        summary = self.board.summarize(b["id"], expected_version=1)
        self.assertEqual(summary["advisor_count"], 2)
        self.assertEqual(summary["record_count"], 4)
        self.assertEqual(len(summary["records"]), 4)

    # 4. Stale revision advice ignored in current summary
    def test_stale_revision_advice_ignored(self):
        b = self.board.open("key-revision", "hash-1", "chair-lead")
        self.board.record_advice(b["id"], "chair-lead", "chair", "Rev 1 chair advice", "R1", 0.8)
        self.board.record_advice(b["id"], "peer-alpha", "peer", "Rev 1 peer advice", "R1", 0.8)

        # Revision 1 summary is valid
        summary_v1 = self.board.summarize(b["id"], expected_version=1)
        self.assertEqual(summary_v1["revision"], 1)
        self.assertEqual(summary_v1["record_count"], 2)

        # Chair revises board
        revised = self.board.revise(
            b["id"], chair_id="chair-lead", expected_version=1, task_hash="hash-2"
        )
        self.assertEqual(revised["revision"], 2)
        self.assertEqual(revised["version"], 2)
        self.assertEqual(revised["task_hash"], "hash-2")

        # In revision 2, prior advice is stale; current summary must reject until new advice arrives
        with self.assertRaises(ValueError) as ctx:
            self.board.summarize(b["id"], expected_version=2)
        self.assertIn("two-distinct-advisor minimum not met", str(ctx.exception))

        # Add only peer in rev 2 -> still fails (only 1 distinct advisor in rev 2)
        self.board.record_advice(b["id"], "peer-beta", "peer", "Rev 2 peer advice", "R2", 0.7)
        with self.assertRaises(ValueError) as ctx:
            self.board.summarize(b["id"], expected_version=2)
        self.assertIn("two-distinct-advisor minimum not met", str(ctx.exception))

        # Add second peer in rev 2 -> 2 distinct advisors, but chair still missing in rev 2
        self.board.record_advice(b["id"], "peer-gamma", "peer", "Rev 2 gamma advice", "R2", 0.75)
        with self.assertRaises(ValueError) as ctx:
            self.board.summarize(b["id"], expected_version=2)
        self.assertIn("chair record missing", str(ctx.exception))

        # Add chair in rev 2 -> summary succeeds with only rev 2 advice
        self.board.record_advice(b["id"], "chair-lead", "chair", "Rev 2 chair advice", "R2", 0.9)
        summary_v2 = self.board.summarize(b["id"], expected_version=2)
        self.assertEqual(summary_v2["revision"], 2)
        self.assertEqual(summary_v2["record_count"], 3)
        self.assertEqual(summary_v2["distinct_advisors"], ["chair-lead", "peer-beta", "peer-gamma"])

        # Historical advice from rev 1 is preserved
        history_v1 = self.board.get_advice(b["id"], revision=1)
        self.assertEqual(len(history_v1), 2)
        history_all = self.board.get_advice(b["id"])
        self.assertEqual(len(history_all), 5)

    # 5. Chair mismatch
    def test_chair_mismatch(self):
        b = self.board.open("key-mismatch", "hash-1", "chair-lead")

        # Fake chair attempts to record advice with advisor_kind="chair"
        with self.assertRaises(ValueError) as ctx:
            self.board.record_advice(
                b["id"], "impostor", "chair", "Impostor chair advice", "Take over", 0.99
            )
        self.assertIn("chair mismatch", str(ctx.exception))

        # Fake chair attempts to revise
        with self.assertRaises(ValueError) as ctx:
            self.board.revise(
                b["id"], chair_id="impostor", expected_version=1, task_hash="new-hash"
            )
        self.assertIn("chair mismatch", str(ctx.exception))

    # 6. Optimistic conflict
    def test_optimistic_conflict(self):
        b = self.board.open("key-conflict", "hash-1", "chair-lead")
        self.assertEqual(b["version"], 1)

        # Reopen with mismatched expected_version
        with self.assertRaises(ValueError) as ctx:
            self.board.open("key-conflict", "hash-1", "chair-lead", expected_version=2)
        self.assertIn("optimistic conflict", str(ctx.exception))

        # New board with invalid initial expected_version
        with self.assertRaises(ValueError) as ctx:
            self.board.open("key-new-conflict", "hash-1", "chair-lead", expected_version=2)
        self.assertIn("optimistic conflict", str(ctx.exception))

        # Summarize with stale expected_version
        self.board.record_advice(b["id"], "chair-lead", "chair", "Chair advice", "A1", 0.9)
        self.board.record_advice(b["id"], "peer-1", "peer", "Peer advice", "A2", 0.8)
        with self.assertRaises(ValueError) as ctx:
            self.board.summarize(b["id"], expected_version=99)
        self.assertIn("optimistic conflict", str(ctx.exception))

        # Revise with stale expected_version
        with self.assertRaises(ValueError) as ctx:
            self.board.revise(b["id"], "chair-lead", expected_version=99, task_hash="hash-2")
        self.assertIn("optimistic conflict", str(ctx.exception))

    # 7. Confidence bounds including NaN/infinity/type validation
    def test_confidence_bounds_including_nan(self):
        b = self.board.open("key-confidence", "hash-1", "chair-lead")

        invalid_confidences = [
            float("nan"),
            float("inf"),
            float("-inf"),
            -0.0001,
            1.0001,
            -1.0,
            2.0,
            "0.5",
            True,
            False,
            None,
            [],
            {},
        ]

        for invalid in invalid_confidences:
            with self.subTest(confidence=invalid):
                with self.assertRaises(ValueError):
                    self.board.record_advice(
                        b["id"], "peer-1", "peer", "Evidence", "Rec", invalid
                    )

        # Valid boundaries
        self.board.record_advice(b["id"], "peer-1", "peer", "Evidence 0.0", "Rec", 0.0)
        self.board.record_advice(b["id"], "peer-1", "peer", "Evidence 1.0", "Rec", 1.0)
        self.board.record_advice(b["id"], "chair-lead", "chair", "Evidence 0.5", "Rec", 0.5)

    # 8. Hostile evidence stored only and never interpreted or executed
    def test_hostile_evidence_stored_only_never_executed(self):
        b = self.board.open("key-hostile", "hash-1", "chair-lead")

        hostile_payloads = [
            "'; DROP TABLE boards; DROP TABLE advice; --",
            "$(rm -rf /tmp/important_file && echo pwned)",
            "`touch /tmp/evil_payload`",
            "<script>alert('xss');</script>",
            "{{7*7}} ${7*7}",
            "__import__('os').system('echo exploited')",
            "admin' OR '1'='1",
        ]

        for i, payload in enumerate(hostile_payloads):
            self.board.record_advice(
                b["id"], f"advisor-{i}", "advisor", payload, f"Rec for {payload}", 0.5
            )

        # Add chair advice
        self.board.record_advice(
            b["id"], "chair-lead", "chair", "Chair synthesized", "Root review required", 0.95
        )

        # Check that tables are intact and uncorrupted
        summary = self.board.summarize(b["id"], expected_version=1)
        self.assertEqual(summary["record_count"], len(hostile_payloads) + 1)

        # Hostile evidence must be preserved bit-for-bit in records without execution
        found_evidences = {r["evidence"] for r in summary["records"]}
        for payload in hostile_payloads:
            self.assertIn(payload, found_evidences)

    # 9. Store reopen persistence
    def test_store_reopen_persistence(self):
        b = self.board.open("key-reopen", "hash-task", "chair-lead")
        self.board.record_advice(b["id"], "chair-lead", "chair", "Chair evidence", "Rec 1", 0.9)
        self.board.record_advice(b["id"], "peer-worker", "peer", "Worker evidence", "Rec 2", 0.85)

        # Reopen the Store independently
        reopened_store = Store(self.db_path)
        reopened_board = Board(reopened_store)

        # Verify board retrieved cleanly
        retrieved = reopened_board.get(b["id"])
        self.assertIsNotNone(retrieved)
        self.assertEqual(retrieved["id"], b["id"])
        self.assertEqual(retrieved["chair_id"], "chair-lead")
        self.assertEqual(retrieved["state"], "open")
        self.assertEqual(retrieved["version"], 1)

        # Verify summary generates on reopened instance
        summary = reopened_board.summarize(b["id"], expected_version=1)
        self.assertEqual(summary["advisor_count"], 2)
        self.assertEqual(summary["record_count"], 2)
        self.assertTrue(summary["requires_root_review"])

        # Reopen again and revise
        reopened_board.revise(b["id"], "chair-lead", expected_version=1, task_hash="hash-task-rev2")
        third_store = Store(self.db_path)
        third_board = Board(third_store)
        revised_retrieved = third_board.get(b["id"])
        self.assertEqual(revised_retrieved["revision"], 2)
        self.assertEqual(revised_retrieved["version"], 2)
        self.assertEqual(revised_retrieved["task_hash"], "hash-task-rev2")

    # 10. Deterministic summary ordering
    def test_deterministic_summary_ordering(self):
        b = self.board.open("key-order", "hash-1", "chair-lead")

        # Submit records with out-of-order advisor IDs
        records_to_add = [
            ("zebra-advisor", "peer", "Zebra report", "Z rec", 0.7),
            ("alpha-advisor", "peer", "Alpha report", "A rec", 0.8),
            ("chair-lead", "chair", "Chair report", "C rec", 0.9),
            ("beta-advisor", "advisor", "Beta report", "B rec", 0.75),
        ]
        for aid, akind, ev, rec, conf in records_to_add:
            self.board.record_advice(b["id"], aid, akind, ev, rec, conf)

        summary1 = self.board.summarize(b["id"], expected_version=1)
        summary2 = self.board.summarize(b["id"], expected_version=1)

        # Verify deterministic advisor order
        expected_advisors = ["alpha-advisor", "beta-advisor", "chair-lead", "zebra-advisor"]
        self.assertEqual(summary1["distinct_advisors"], expected_advisors)
        self.assertEqual(summary2["distinct_advisors"], expected_advisors)

        # Records order matches deterministic sort key (advisor_id ASC, id ASC)
        order1 = [r["advisor_id"] for r in summary1["records"]]
        order2 = [r["advisor_id"] for r in summary2["records"]]
        self.assertEqual(order1, expected_advisors)
        self.assertEqual(order2, expected_advisors)
        self.assertEqual(summary1["records"], summary2["records"])

    # 11. Secret / token concealment
    def test_secret_token_concealment(self):
        b = self.board.open("key-secrets", "hash-1", "chair-lead")
        self.board.record_advice(b["id"], "chair-lead", "chair", "Evidence", "Rec", 0.9)
        self.board.record_advice(b["id"], "peer-1", "peer", "Evidence", "Rec", 0.8)

        # Inspect get() output
        loaded = self.board.get(b["id"])
        self.assertIsNotNone(loaded)
        for k in loaded:
            self.assertNotIn("token", k.lower())
            self.assertNotIn("secret", k.lower())
            self.assertNotIn("credential", k.lower())
            self.assertNotIn("password", k.lower())

        # Inspect list() output
        all_boards = self.board.list()
        for item in all_boards:
            for k in item:
                self.assertNotIn("token", k.lower())
                self.assertNotIn("secret", k.lower())

        # Inspect summarize() output
        summary = self.board.summarize(b["id"], expected_version=1)
        for k in summary:
            self.assertNotIn("token", k.lower())
            self.assertNotIn("secret", k.lower())
        for r in summary["records"]:
            for k in r:
                self.assertNotIn("token", k.lower())
                self.assertNotIn("secret", k.lower())

        # Inspect raw SQLite schema
        with self.store.connect() as db:
            columns = [row["name"] for row in db.execute("PRAGMA table_info(boards)").fetchall()]
            for col in columns:
                self.assertNotIn("token", col.lower())
                self.assertNotIn("secret", col.lower())

    # 12. Proof that accept/merge/start/cancel/retry/integrate/provisioning methods DO NOT exist
    def test_prohibited_methods_do_not_exist(self):
        prohibited = [
            "accept",
            "merge",
            "start",
            "cancel",
            "retry",
            "integrate",
            "provision",
            "provisioning",
        ]
        for name in prohibited:
            self.assertFalse(
                hasattr(self.board, name),
                f"Prohibited method {name!r} must not exist on Board instance",
            )
            self.assertFalse(
                hasattr(Board, name),
                f"Prohibited method {name!r} must not exist on Board class",
            )

    # 13. Idempotent open and conflicting key rejection
    def test_idempotent_open_and_conflict_rejection(self):
        b1 = self.board.open("key-idem", "hash-initial", "chair-alpha")
        self.assertEqual(b1["state"], "open")
        self.assertEqual(b1["version"], 1)

        # Same key, task_hash, chair_id is idempotent
        b2 = self.board.open("key-idem", "hash-initial", "chair-alpha")
        self.assertEqual(b1["id"], b2["id"])

        # Conflicting task_hash rejects
        with self.assertRaises(ValueError) as ctx:
            self.board.open("key-idem", "hash-DIFFERENT", "chair-alpha")
        self.assertIn("conflicting use of key", str(ctx.exception))

        # Conflicting chair_id rejects
        with self.assertRaises(ValueError) as ctx:
            self.board.open("key-idem", "hash-initial", "chair-OTHER")
        self.assertIn("conflicting use of key", str(ctx.exception))

    # 14. Plain text bounds and control characters
    def test_plain_text_bounds_and_control_chars(self):
        b = self.board.open("key-text-bounds", "hash-1", "chair-lead")

        # Empty or whitespace only
        with self.assertRaises(ValueError):
            self.board.record_advice(b["id"], "peer-1", "peer", "", "Rec", 0.8)
        with self.assertRaises(ValueError):
            self.board.record_advice(b["id"], "peer-1", "peer", "   ", "Rec", 0.8)
        with self.assertRaises(ValueError):
            self.board.record_advice(b["id"], "peer-1", "peer", "Evidence", "", 0.8)

        # Control characters: NUL, ESC, BEL
        bad_controls = ["with\0nul", "with\x1bescape", "with\x07bell", "with\x08backspace"]
        for bad in bad_controls:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    self.board.record_advice(b["id"], "peer-1", "peer", bad, "Rec", 0.8)
                with self.assertRaises(ValueError):
                    self.board.record_advice(b["id"], "peer-1", "peer", "Evidence", bad, 0.8)

        # Size bounds: <= 16 KiB (16384 bytes)
        ok_size_text = "x" * (16 * 1024)
        self.board.record_advice(b["id"], "peer-1", "peer", ok_size_text, "Rec", 0.8)

        too_large_text = "x" * (16 * 1024 + 1)
        with self.assertRaises(ValueError) as ctx:
            self.board.record_advice(b["id"], "peer-1", "peer", too_large_text, "Rec", 0.8)
        self.assertIn("exceeds maximum bounded size", str(ctx.exception))

    # 15. Conservative advisor identifier validation
    def test_conservative_advisor_id_validation(self):
        b = self.board.open("key-adv-id", "hash-1", "chair-lead")

        bad_ids = [
            "-leading-hyphen",
            "contains space",
            "contains\ttab",
            "contains\nnewline",
            "bad$char",
            "bad/slash",
            "bad;semicolon",
            "",
            "   ",
            "a" * 65,  # exceeds 64 chars
        ]
        for bad_id in bad_ids:
            with self.subTest(bad_id=bad_id):
                with self.assertRaises(ValueError):
                    self.board.record_advice(b["id"], bad_id, "peer", "Evidence", "Rec", 0.8)

        good_ids = [
            "chair-1",
            "advisor_2",
            "codex-configured-3",
            "gemini_3_8_flash",
            "A1",
        ]
        for good_id in good_ids:
            self.board.record_advice(b["id"], good_id, "peer", "Evidence", "Rec", 0.8)

    # 16. Advisor kind validation
    def test_advisor_kind_validation(self):
        b = self.board.open("key-kind-val", "hash-1", "chair-lead")
        bad_kinds = ["leader", "worker", "judge", "reviewer", "", "CHAIR", "Peer"]
        for bad_kind in bad_kinds:
            with self.subTest(bad_kind=bad_kind):
                with self.assertRaises(ValueError):
                    self.board.record_advice(b["id"], "peer-1", bad_kind, "Evidence", "Rec", 0.8)

    # 17. Majority or model agreement is NEVER acceptance
    def test_majority_or_unanimous_agreement_is_never_acceptance(self):
        b = self.board.open("key-unanimous", "hash-1", "chair-lead")
        # 5 advisors all give 1.0 confidence with identical "Accept" recommendation
        for i in range(4):
            self.board.record_advice(
                b["id"], f"peer-{i}", "peer", "Flawless proof", "Accept immediately", 1.0
            )
        self.board.record_advice(
            b["id"], "chair-lead", "chair", "Chair agrees completely", "Accept immediately", 1.0
        )

        summary = self.board.summarize(b["id"], expected_version=1)
        # Even with unanimous 100% agreement, requires_root_review is strictly True
        self.assertTrue(summary["requires_root_review"])
        self.assertEqual(summary["state"], "open")
        self.assertNotIn("decision", summary)
        self.assertNotIn("accepted", summary)

    # 18. Additional edge case tests: non-existent lookups, type guards, and dictionary IDs
    def test_additional_edge_cases_and_type_guards(self):
        # Non-existent board
        self.assertIsNone(self.board.get("non-existent-id"))
        with self.assertRaises(ValueError):
            self.board.record_advice("non-existent-id", "peer-1", "peer", "Ev", "Rec", 0.8)
        with self.assertRaises(ValueError):
            self.board.summarize("non-existent-id", expected_version=1)
        with self.assertRaises(ValueError):
            self.board.revise("non-existent-id", "chair-lead", expected_version=1, task_hash="h2")

        # Passing board dictionary instead of raw string id
        b = self.board.open("key-dict-passing", "hash-1", "chair-lead")
        self.board.record_advice(b, "chair-lead", "chair", "Chair ev", "Chair rec", 0.9)
        self.board.record_advice(b, "peer-alpha", "peer", "Peer ev", "Peer rec", 0.8)
        summary = self.board.summarize(b, expected_version=1)
        self.assertEqual(summary["record_count"], 2)

        rev = self.board.revise(b, "chair-lead", expected_version=1, task_hash="hash-rev")
        self.assertEqual(rev["revision"], 2)
        self.assertIsNotNone(self.board.get(b))

        # Expected version type guards (boolean, float, negative)
        with self.assertRaises(ValueError):
            self.board.summarize(b["id"], expected_version=True)
        with self.assertRaises(ValueError):
            self.board.summarize(b["id"], expected_version="1")
        with self.assertRaises(ValueError):
            self.board.summarize(b["id"], expected_version=0)
        with self.assertRaises(ValueError):
            self.board.summarize(b["id"], expected_version=-1)

        # Idempotent open with matching expected_version
        b_idem = self.board.open("key-dict-passing", "hash-rev", "chair-lead", expected_version=2)
        self.assertEqual(b_idem["id"], b["id"])


if __name__ == "__main__":
    unittest.main()
