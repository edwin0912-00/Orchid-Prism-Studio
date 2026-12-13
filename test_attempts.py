import os
from pathlib import Path
import tempfile
import unittest

from board import Store
from attempts import Attempts


class AttemptsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db_path = Path(self.temp.name) / "state.sqlite"
        self.store = Store(self.db_path)
        self.attempts = Attempts(self.store)
        self.job_id = self.store.submit("req-job-1", "Task payload", self.temp.name)
        self.token = self.store.claim(self.job_id, "test-owner")

    def test_intent_survives_close_reopen_before_receipt(self):
        att = self.attempts.prepare(
            self.job_id, self.token, "attempt-key-1", "hash-val-1", "codex", "route-1"
        )
        self.assertEqual(att["state"], "dispatching")
        self.assertIsNone(att["native_id"])
        self.assertNotIn("owner_token", att)

        reopened_store = Store(self.db_path)
        reopened_attempts = Attempts(reopened_store)

        loaded = reopened_attempts.get(att["id"])
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded["id"], att["id"])
        self.assertEqual(loaded["state"], "dispatching")
        self.assertIsNone(loaded["native_id"])
        self.assertNotIn("owner_token", loaded)

        pending = reopened_attempts.pending()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["id"], att["id"])

        job = reopened_store.list()[0]
        self.assertEqual(job["state"], "dispatching")

    def test_same_request_replay_doesnt_create_duplicate_or_events(self):
        att1 = self.attempts.prepare(
            self.job_id, self.token, "attempt-key-1", "hash-val-1", "codex", "route-1"
        )
        events_after_prepare = len(self.store.events())

        # Idempotent prepare replay
        att2 = self.attempts.prepare(
            self.job_id, self.token, "attempt-key-1", "hash-val-1", "codex", "route-1"
        )
        self.assertEqual(att1["id"], att2["id"])
        self.assertEqual(len(self.store.events()), events_after_prepare)

        # First acknowledge
        acked1 = self.attempts.acknowledge(att1["id"], self.token, "native-run-1")
        self.assertEqual(acked1["state"], "running")
        self.assertEqual(acked1["native_id"], "native-run-1")
        events_after_ack = len(self.store.events())
        self.assertEqual(events_after_ack, events_after_prepare + 1)

        # Idempotent acknowledge replay
        acked2 = self.attempts.acknowledge(att1["id"], self.token, "native-run-1")
        self.assertEqual(acked1, acked2)
        self.assertEqual(len(self.store.events()), events_after_ack)

        # Replay prepare after acknowledge returns original attempt
        replayed_prep = self.attempts.prepare(
            self.job_id, self.token, "attempt-key-1", "hash-val-1", "codex", "route-1"
        )
        self.assertEqual(replayed_prep["id"], att1["id"])
        self.assertEqual(replayed_prep["state"], "running")
        self.assertEqual(replayed_prep["native_id"], "native-run-1")
        self.assertEqual(len(self.store.events()), events_after_ack)

        # Observe transition and identical replay
        obs1 = self.attempts.observe(att1["id"], self.token, "waiting_on_approval")
        self.assertEqual(obs1["state"], "waiting_on_approval")
        events_after_obs = len(self.store.events())
        self.assertEqual(events_after_obs, events_after_ack + 1)

        obs2 = self.attempts.observe(att1["id"], self.token, "waiting_on_approval")
        self.assertEqual(obs1, obs2)
        self.assertEqual(len(self.store.events()), events_after_obs)

    def test_conflicting_payload_refused(self):
        att = self.attempts.prepare(
            self.job_id, self.token, "attempt-key-1", "hash-val-1", "codex", "route-1"
        )
        # Conflicting request_hash
        with self.assertRaises(ValueError):
            self.attempts.prepare(
                self.job_id, self.token, "attempt-key-1", "hash-val-2", "codex", "route-1"
            )
        # Conflicting runtime
        with self.assertRaises(ValueError):
            self.attempts.prepare(
                self.job_id, self.token, "attempt-key-1", "hash-val-1", "claude", "route-1"
            )
        # Conflicting route_id
        with self.assertRaises(ValueError):
            self.attempts.prepare(
                self.job_id, self.token, "attempt-key-1", "hash-val-1", "codex", "route-2"
            )
        # Conflicting owner_token
        with self.assertRaises(ValueError):
            self.attempts.prepare(
                self.job_id, "other-token", "attempt-key-1", "hash-val-1", "codex", "route-1"
            )
        # Conflicting job_id
        other_job = self.store.submit("req-job-2", "Task payload 2", self.temp.name)
        other_token = self.store.claim(other_job, "test-owner")
        with self.assertRaises(ValueError):
            self.attempts.prepare(
                other_job, other_token, "attempt-key-1", "hash-val-1", "codex", "route-1"
            )

        # Conflicting native_id in acknowledge
        self.attempts.acknowledge(att["id"], self.token, "native-run-1")
        with self.assertRaises(ValueError):
            self.attempts.acknowledge(att["id"], self.token, "native-run-2")

    def test_stale_token_refused(self):
        att = self.attempts.prepare(
            self.job_id, self.token, "attempt-key-1", "hash-val-1", "codex", "route-1"
        )

        # Stale attempt token in acknowledge
        with self.assertRaises(ValueError):
            self.attempts.acknowledge(att["id"], "wrong-token", "native-run-1")

        # Stale job token in acknowledge (token changed on job)
        with self.store.connect() as db:
            db.execute("UPDATE jobs SET token='reassigned-token' WHERE id=?", (self.job_id,))
        with self.assertRaises(ValueError):
            self.attempts.acknowledge(att["id"], self.token, "native-run-1")

        # Reset job token and acknowledge
        with self.store.connect() as db:
            db.execute("UPDATE jobs SET token=? WHERE id=?", (self.token, self.job_id))
        self.attempts.acknowledge(att["id"], self.token, "native-run-1")

        # Stale job token in observe
        with self.store.connect() as db:
            db.execute("UPDATE jobs SET token='stolen-token' WHERE id=?", (self.job_id,))
        with self.assertRaises(ValueError):
            self.attempts.observe(att["id"], self.token, "needs_reconcile")

    def test_native_ack_survives_reopen(self):
        att = self.attempts.prepare(
            self.job_id, self.token, "attempt-key-1", "hash-val-1", "claude", "route-1"
        )
        self.attempts.acknowledge(att["id"], self.token, "native-claude-99")

        reopened_store = Store(self.db_path)
        reopened_attempts = Attempts(reopened_store)

        loaded = reopened_attempts.get(att["id"])
        self.assertEqual(loaded["state"], "running")
        self.assertEqual(loaded["native_id"], "native-claude-99")

        with reopened_store.connect() as db:
            run = db.execute("SELECT * FROM native_runs WHERE job_id=?", (self.job_id,)).fetchone()
            self.assertIsNotNone(run)
            self.assertEqual(run["runtime"], "claude")
            self.assertEqual(run["native_id"], "native-claude-99")

            job = db.execute("SELECT state FROM jobs WHERE id=?", (self.job_id,)).fetchone()
            self.assertEqual(job["state"], "running")

    def test_duplicate_native_handle_across_jobs_rejected_atomically(self):
        # Job 1 binds native handle
        att1 = self.attempts.prepare(
            self.job_id, self.token, "key-1", "hash-1", "codex", "route-1"
        )
        self.attempts.acknowledge(att1["id"], self.token, "shared-native-id")

        # Job 2 attempts to bind identical (runtime, native_id)
        job2 = self.store.submit("req-job-2", "Task 2", self.temp.name)
        token2 = self.store.claim(job2, "test-owner")
        att2 = self.attempts.prepare(job2, token2, "key-2", "hash-2", "codex", "route-1")

        events_count_before = len(self.store.events())

        with self.assertRaises(ValueError):
            self.attempts.acknowledge(att2["id"], token2, "shared-native-id")

        # Ensure atomic rollback: Job 2 remains dispatching, attempt2 native_id is None
        att2_current = self.attempts.get(att2["id"])
        self.assertEqual(att2_current["state"], "dispatching")
        self.assertIsNone(att2_current["native_id"])

        with self.store.connect() as db:
            job2_row = db.execute("SELECT state FROM jobs WHERE id=?", (job2,)).fetchone()
            self.assertEqual(job2_row["state"], "dispatching")

        self.assertEqual(len(self.store.events()), events_count_before)

    def test_crash_state_pending_preserved(self):
        # Create attempts across states
        def make_attempt(key, runtime="codex"):
            jid = self.store.submit(f"job-{key}", f"Task {key}", self.temp.name)
            tok = self.store.claim(jid, "owner")
            return self.attempts.prepare(jid, tok, f"att-{key}", f"hash-{key}", runtime, "route-1"), tok

        a1, t1 = make_attempt("1")  # dispatching
        a2, t2 = make_attempt("2")
        self.attempts.acknowledge(a2["id"], t2, "nat-2")  # running
        a3, t3 = make_attempt("3")
        self.attempts.acknowledge(a3["id"], t3, "nat-3")
        self.attempts.observe(a3["id"], t3, "waiting_on_approval")  # waiting_on_approval
        a4, t4 = make_attempt("4")
        self.attempts.acknowledge(a4["id"], t4, "nat-4")
        self.attempts.observe(a4["id"], t4, "needs_reconcile")  # needs_reconcile
        a5, t5 = make_attempt("5")
        self.attempts.acknowledge(a5["id"], t5, "nat-5")
        self.attempts.observe(a5["id"], t5, "failed")  # failed (terminal)
        a6, t6 = make_attempt("6")
        self.attempts.acknowledge(a6["id"], t6, "nat-6")
        self.attempts.observe(a6["id"], t6, "cancelled")  # cancelled (terminal)
        a7, t7 = make_attempt("7")
        self.attempts.acknowledge(a7["id"], t7, "nat-7")
        self.attempts.observe(a7["id"], t7, "awaiting_review")  # awaiting_review (terminal)

        # Simulate crash / restart
        reopened_store = Store(self.db_path)
        reopened_attempts = Attempts(reopened_store)

        pending = reopened_attempts.pending()
        pending_ids = [p["id"] for p in pending]

        # Also includes self.job_id if it had no attempt yet; in setUp self.job_id has no attempt
        expected_active = [a1["id"], a2["id"], a3["id"], a4["id"]]
        self.assertEqual(pending_ids, expected_active)

        # Check deterministic ordering by created_at, id
        sorted_expected = sorted(pending, key=lambda x: (x["created_at"], x["id"]))
        self.assertEqual(pending, sorted_expected)

        # Check native IDs preserved and tokens omitted
        for p in pending:
            self.assertNotIn("owner_token", p)
        self.assertIsNone(pending[0]["native_id"])
        self.assertEqual(pending[1]["native_id"], "nat-2")
        self.assertEqual(pending[2]["native_id"], "nat-3")
        self.assertEqual(pending[3]["native_id"], "nat-4")

    def test_uncertain_attempt_cannot_be_automatically_dispatched_again(self):
        att = self.attempts.prepare(
            self.job_id, self.token, "attempt-key-1", "hash-val-1", "codex", "route-1"
        )
        self.attempts.observe(att["id"], self.token, "needs_reconcile")

        # Attempt to prepare again for same job fails
        with self.assertRaises(ValueError):
            self.attempts.prepare(
                self.job_id, self.token, "new-attempt-key", "hash-val-new", "codex", "route-1"
            )

        # needs_reconcile without native_id cannot transition to awaiting_review
        with self.assertRaises(ValueError):
            self.attempts.observe(att["id"], self.token, "awaiting_review")

        # Reconcile by acknowledging authoritative native run
        acked = self.attempts.acknowledge(att["id"], self.token, "reconciled-native-run")
        self.assertEqual(acked["state"], "running")
        self.assertEqual(acked["native_id"], "reconciled-native-run")

        # Now transition from running to awaiting_review is valid
        reviewed = self.attempts.observe(att["id"], self.token, "awaiting_review")
        self.assertEqual(reviewed["state"], "awaiting_review")

    def test_malformed_inputs_rejected(self):
        # Empty and non-string inputs
        with self.assertRaises(ValueError):
            self.attempts.prepare("", self.token, "k", "h", "codex", "r")
        with self.assertRaises(ValueError):
            self.attempts.prepare(self.job_id, "", "k", "h", "codex", "r")
        with self.assertRaises(ValueError):
            self.attempts.prepare(self.job_id, self.token, "", "h", "codex", "r")
        with self.assertRaises(ValueError):
            self.attempts.prepare(self.job_id, self.token, "k", "", "codex", "r")
        with self.assertRaises(ValueError):
            self.attempts.prepare(self.job_id, self.token, "k", "h", "invalid-runtime", "r")
        with self.assertRaises(ValueError):
            self.attempts.prepare(self.job_id, self.token, "k", "h", "codex", "")

        # Leading '-' or whitespace/NUL in IDs
        with self.assertRaises(ValueError):
            self.attempts.prepare("-job", self.token, "k", "h", "codex", "r")
        with self.assertRaises(ValueError):
            self.attempts.prepare("job id", self.token, "k", "h", "codex", "r")
        with self.assertRaises(ValueError):
            self.attempts.prepare("job\0id", self.token, "k", "h", "codex", "r")
        with self.assertRaises(ValueError):
            self.attempts.prepare(self.job_id, "-token", "k", "h", "codex", "r")
        with self.assertRaises(ValueError):
            self.attempts.prepare(self.job_id, "token with space", "k", "h", "codex", "r")
        with self.assertRaises(ValueError):
            self.attempts.prepare(self.job_id, self.token, "k", "h", "codex", "-route")
        with self.assertRaises(ValueError):
            self.attempts.prepare(self.job_id, self.token, "k", "h", "codex", "route with space")

        att = self.attempts.prepare(
            self.job_id, self.token, "valid-key", "hash", "codex", "route-1"
        )

        # Malformed native_id in acknowledge
        with self.assertRaises(ValueError):
            self.attempts.acknowledge(att["id"], self.token, "-native")
        with self.assertRaises(ValueError):
            self.attempts.acknowledge(att["id"], self.token, "native with space")
        with self.assertRaises(ValueError):
            self.attempts.acknowledge(att["id"], self.token, "native\0null")

        # Invalid target states in observe
        with self.assertRaises(ValueError):
            self.attempts.observe(att["id"], self.token, "accepted")
        with self.assertRaises(ValueError):
            self.attempts.observe(att["id"], self.token, "running")
        with self.assertRaises(ValueError):
            self.attempts.observe(att["id"], self.token, "unknown-state")

        # Invalid transition: dispatching -> awaiting_review
        with self.assertRaises(ValueError):
            self.attempts.observe(att["id"], self.token, "awaiting_review")

    def test_empty_native_id_rejected(self):
        att = self.attempts.prepare(
            self.job_id, self.token, "k-empty-test", "h", "codex", "route-1"
        )
        with self.assertRaises(ValueError):
            self.attempts.acknowledge(att["id"], self.token, "")
        with self.assertRaises(ValueError):
            self.attempts.acknowledge(att["id"], self.token, "   ")
        with self.assertRaises(ValueError):
            self.attempts.acknowledge(att["id"], self.token, None)

    def test_no_model_invocations_or_file_effects_outside_db(self):
        att = self.attempts.prepare(
            self.job_id, self.token, "k-clean", "h", "antigravity", "route-1"
        )
        self.attempts.acknowledge(att["id"], self.token, "native-clean-1")
        self.attempts.observe(att["id"], self.token, "failed")

        # Check files inside temp dir
        temp_files = set(os.listdir(self.temp.name))
        allowed_files = {"state.sqlite", "state.sqlite-journal", "state.sqlite-wal", "state.sqlite-shm"}
        self.assertTrue(temp_files.issubset(allowed_files))

    def test_get_and_terminal_immutability(self):
        att = self.attempts.prepare(
            self.job_id, self.token, "k-term", "h", "codex", "route-1"
        )
        self.attempts.acknowledge(att["id"], self.token, "native-term-1")
        self.attempts.observe(att["id"], self.token, "failed")

        # Terminal state rejects changes except identical replay
        with self.assertRaises(ValueError):
            self.attempts.observe(att["id"], self.token, "cancelled")
        with self.assertRaises(ValueError):
            self.attempts.observe(att["id"], self.token, "needs_reconcile")

        # Identical replay succeeds
        replayed = self.attempts.observe(att["id"], self.token, "failed")
        self.assertEqual(replayed["state"], "failed")

        # get method returns snapshot or None
        fetched = self.attempts.get(att["id"])
        self.assertIsNotNone(fetched)
        self.assertEqual(fetched["id"], att["id"])
        self.assertIsNone(self.attempts.get("non-existent-id"))

        # Malformed ID to get raises ValueError
        with self.assertRaises(ValueError):
            self.attempts.get("-invalid-id")
        with self.assertRaises(ValueError):
            self.attempts.get("invalid id")


if __name__ == "__main__":
    unittest.main()
