"""Tests for Orchid reviewer-authorized retry system and Dispatcher deduplication.

Covers all 13 core requirements from TASK.md:
1. First start fails -> retry -> next start gets distinct attempt ID and distinct nativeID.
2. Duplicate start launches once (repeated start after uncertain/running/terminal
   attempt retrieves exact same request key for current owner_token and never launches again; concurrency dedup).
3. Timeout/needs_reconcile retry refused (REFUSE queued, leased, dispatching, running,
   waiting_on_approval, needs_reconcile, awaiting_review, accepted).
4. Reviewer secret required (Reviews._authorize, wrong secret rejected, worker token cannot be used as reviewer secret).
5. Retry cap (operator policy 1..10, strict int validation rejecting bool, refuse when attempt count >= max_attempts).
6. Stale version (job must match exact version, version mismatch rejected, old-version retry refuses after retry increments version).
7. Old token callbacks fail (prior owner callbacks with old token must fail after requeue / next attempt on observe and acknowledge).
8. Old nativeID cannot be reused even after current binding cleared (idx_attempts_runtime_native constraint).
9. Historical review/native attempts persist (all attempts rows and review rows remain in DB).
10. Awaiting_review attempt permitted on retry only when job is rejected via reviewer decision.
11. Return values from Reviews.retry contain only public job_id, state, version (no secrets).
12. Store.event retry_queued is recorded.
13. Dispatcher request keys do not contain raw token.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

ANTIGRAVITY_MODEL = "example-antigravity-model"
from attempts import Attempts
from board import Store
from dispatcher import Dispatcher
from review import ReviewAuthError, Reviews


class FakeRunner:
    """Fake command runner for Dispatcher subprocess invocations."""

    def __init__(self, workspace: str) -> None:
        self.workspace = str(Path(workspace).resolve())
        self.calls: list[list[str]] = []
        self.run_id_counter = 0
        self.override_start_run_id: str | None = None
        self.start_error: str | None = None
        self.start_status = "running"
        self.status_map: dict[str, str] = {}
        self.result_map: dict[str, dict] = {}

    def __call__(
        self,
        cmd: list[str],
        capture_output: bool = True,
        text: bool = True,
        timeout: int = 30,
        check: bool = False,
    ) -> subprocess.CompletedProcess:
        self.calls.append(list(cmd))
        subcmd = cmd[1]

        if subcmd == "start":
            if self.start_error:
                return subprocess.CompletedProcess(
                    args=cmd,
                    returncode=1,
                    stdout=json.dumps({"error": self.start_error}),
                    stderr=self.start_error,
                )
            self.run_id_counter += 1
            run_id = self.override_start_run_id or f"native-run-{self.run_id_counter:03d}"
            payload = {
                "run_id": run_id,
                "status": self.start_status,
                "model": ANTIGRAVITY_MODEL,
                "workspace": self.workspace,
            }
            return subprocess.CompletedProcess(
                args=cmd,
                returncode=0,
                stdout=json.dumps(payload),
                stderr="",
            )

        if subcmd == "status":
            native_id = cmd[2]
            st = self.status_map.get(native_id, "running")
            payload = {
                "run_id": native_id,
                "status": st,
            }
            return subprocess.CompletedProcess(
                args=cmd,
                returncode=0,
                stdout=json.dumps(payload),
                stderr="",
            )

        if subcmd == "result":
            native_id = cmd[2]
            res = self.result_map.get(native_id, {"output": "completed successfully"})
            payload = {
                "run_id": native_id,
                "status": "completed",
                "result": res,
            }
            return subprocess.CompletedProcess(
                args=cmd,
                returncode=0,
                stdout=json.dumps(payload),
                stderr="",
            )

        if subcmd == "cancel":
            native_id = cmd[2]
            payload = {
                "run_id": native_id,
                "status": "cancelled",
            }
            return subprocess.CompletedProcess(
                args=cmd,
                returncode=0,
                stdout=json.dumps(payload),
                stderr="",
            )

        return subprocess.CompletedProcess(
            args=cmd,
            returncode=1,
            stdout="",
            stderr="unknown subcommand",
        )


class TestOrchidRetrySystem(unittest.TestCase):
    """Test suite covering all Orchid reviewer-authorized retry requirements."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.temp_dir.name).resolve()
        self.db_path = self.base_dir / "orchid.db"
        self.store = Store(self.db_path)
        self.attempts = Attempts(self.store)

        self.state_dir = self.base_dir / "state"
        self.state_dir.mkdir(mode=0o700)

        self.ws_dir = self.base_dir / "workspace"
        self.ws_dir.mkdir(mode=0o700)

        self.reviewer_secret = "auth_reviewer_secret_key_32_chars_ok"
        self.reviews = Reviews(self.store, self.reviewer_secret)

        self.policy = {
            "executable": "/usr/local/bin/provider-runtime",
            "model": ANTIGRAVITY_MODEL,
            "enabled": True,
            "health": {
                "identity_verified": True,
                "availability": "available",
                "checked_at": time.time(),
                "quota": {
                    "scope_id": "test-quota-scope",
                    "checked_at": time.time(),
                    "remaining_percent": 100.0,
                    "used_percent": 0.0,
                    "window_minutes": 10080,
                },
            },
        }

        self.fake_runner = FakeRunner(str(self.ws_dir))
        self.dispatcher = Dispatcher(
            self.store,
            self.state_dir,
            self.policy,
            runner=self.fake_runner,
        )

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _create_job(self, key: str = "job-key-1", task: str = "Execute task A") -> str:
        return self.store.submit(key, task, str(self.ws_dir))

    def _get_job(self, job_id: str) -> dict:
        with self.store.connect() as db:
            row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            return dict(row) if row else {}

    def _get_attempts(self, job_id: str) -> list[dict]:
        with self.store.connect() as db:
            rows = db.execute(
                "SELECT * FROM attempts WHERE job_id=? ORDER BY created_at ASC, id ASC",
                (job_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def _record_rejected_review(self, job_id: str, version: int) -> dict:
        """Helper to create a valid rejected review and update job state to rejected."""
        artifact = self.ws_dir / "result.txt"
        artifact.write_text("failure analysis output", encoding="utf-8")
        paths = ["result.txt"]
        checks = [{"name": "acceptance_test", "passed": False, "evidence": "assertion error"}]

        with patch("review._hash_file_bounded", return_value="f" * 64):
            cap = self.reviews.capture(job_id, self.reviewer_secret, version, paths, checks)
            dec = self.reviews.decide(
                job_id,
                self.reviewer_secret,
                version,
                paths,
                checks,
                cap["fingerprint"],
                "rejected",
            )
        return dec

    # =========================================================================
    # Requirement 1: Distinct attempt ID and nativeID on retry
    # =========================================================================
    def test_01_first_start_fails_retry_next_start_distinct_attempt_and_native_id(self) -> None:
        """1. first start fails -> retry -> next start gets distinct attempt ID and distinct nativeID."""
        job_id = self._create_job("req1-job")

        # 1. First start launches attempt 1
        self.fake_runner.override_start_run_id = "native-attempt-1"
        res1 = self.dispatcher.start(job_id)
        self.assertEqual(res1["state"], "running")
        self.assertEqual(res1["native_id"], "native-attempt-1")
        att1_id = res1["id"]

        # 2. First attempt fails
        self.fake_runner.status_map["native-attempt-1"] = "failed"
        obs1 = self.dispatcher.observe(att1_id)
        self.assertEqual(obs1["state"], "failed")

        job_before_retry = self._get_job(job_id)
        self.assertEqual(job_before_retry["state"], "failed")

        # 3. Reviewer authorizes retry
        retry_res = self.reviews.retry(
            job_id,
            self.reviewer_secret,
            expected_version=job_before_retry["version"],
            max_attempts=3,
        )
        self.assertEqual(retry_res["state"], "queued")
        self.assertEqual(retry_res["version"], job_before_retry["version"] + 1)

        # 4. Second start launches attempt 2 with distinct native ID
        self.fake_runner.override_start_run_id = "native-attempt-2"
        res2 = self.dispatcher.start(job_id)
        self.assertEqual(res2["state"], "running")
        self.assertEqual(res2["native_id"], "native-attempt-2")
        att2_id = res2["id"]

        # Distinct attempt IDs and distinct native IDs
        self.assertNotEqual(att1_id, att2_id)
        self.assertNotEqual(res1["native_id"], res2["native_id"])

        # Both attempts exist distinctly in DB
        attempts = self._get_attempts(job_id)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0]["id"], att1_id)
        self.assertEqual(attempts[0]["native_id"], "native-attempt-1")
        self.assertEqual(attempts[0]["state"], "failed")
        self.assertEqual(attempts[1]["id"], att2_id)
        self.assertEqual(attempts[1]["native_id"], "native-attempt-2")
        self.assertEqual(attempts[1]["state"], "running")

    # =========================================================================
    # Requirement 2: Duplicate start concurrency dedup
    # =========================================================================
    def test_02_duplicate_start_launches_once_concurrency_dedup(self) -> None:
        """2. duplicate start launches once (repeated start after uncertain/running/terminal
        attempt retrieves exact same request key for current owner_token and never launches again).
        """
        job_id = self._create_job("req2-job")

        # Initial launch
        self.fake_runner.override_start_run_id = "native-run-dedup"
        res1 = self.dispatcher.start(job_id)
        att1_id = res1["id"]
        initial_calls = len(self.fake_runner.calls)
        self.assertEqual(initial_calls, 1)

        job = self._get_job(job_id)
        token = job["token"]

        # A. Repeated start while running: retrieves same attempt, runner not called
        dup_running = self.dispatcher.start(job_id)
        self.assertEqual(len(self.fake_runner.calls), initial_calls)
        self.assertEqual(dup_running["id"], att1_id)
        self.assertFalse(dup_running.get("dispatch_allowed", True))

        # B. Repeated start after uncertain attempt (needs_reconcile): runner not called
        self.attempts.observe(att1_id, token, "needs_reconcile")
        dup_uncertain = self.dispatcher.start(job_id)
        self.assertEqual(len(self.fake_runner.calls), initial_calls)
        self.assertEqual(dup_uncertain["id"], att1_id)
        self.assertFalse(dup_uncertain.get("dispatch_allowed", True))

        # C. Repeated start after terminal attempt (failed): runner not called
        self.attempts.observe(att1_id, token, "failed")
        dup_terminal = self.dispatcher.start(job_id)
        self.assertEqual(len(self.fake_runner.calls), initial_calls)
        self.assertEqual(dup_terminal["id"], att1_id)
        self.assertFalse(dup_terminal.get("dispatch_allowed", True))

        # Request key remained identical throughout
        attempts = self._get_attempts(job_id)
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0]["request_key"], f"dispatch:{job_id}")

    # =========================================================================
    # Requirement 3: Timeout / needs_reconcile and active state retry refused
    # =========================================================================
    def test_03_refuses_retry_in_non_retryable_states(self) -> None:
        """3. timeout/needs_reconcile retry refused
        (REFUSE queued/leased/dispatching/running/waiting_on_approval/needs_reconcile/awaiting_review/accepted).
        """
        refused_states = [
            "queued",
            "leased",
            "dispatching",
            "running",
            "waiting_on_approval",
            "needs_reconcile",
            "awaiting_review",
            "accepted",
        ]

        for state in refused_states:
            with self.subTest(state=state):
                job_id = self._create_job(f"req3-job-{state}")
                # Start job to create attempt
                res = self.dispatcher.start(job_id)
                att_id = res["id"]

                # Put job into tested state
                with self.store.connect() as db:
                    db.execute(
                        "UPDATE jobs SET state=?, updated_at=? WHERE id=?",
                        (state, time.time(), job_id),
                    )
                    job = db.execute("SELECT version FROM jobs WHERE id=?", (job_id,)).fetchone()
                    ver = job["version"]

                with self.assertRaises(ValueError) as ctx:
                    self.reviews.retry(job_id, self.reviewer_secret, expected_version=ver)
                self.assertIn("cannot retry job in state", str(ctx.exception))

    def test_03b_refuses_retry_when_attempt_is_needs_reconcile_or_non_terminal(self) -> None:
        """Retry must be refused if any attempt is in non-terminal state (e.g. needs_reconcile)."""
        job_id = self._create_job("req3b-job")
        res = self.dispatcher.start(job_id)
        att_id = res["id"]
        job = self._get_job(job_id)

        # Transition attempt to needs_reconcile
        self.attempts.observe(att_id, job["token"], "needs_reconcile")

        # Manually set job state to failed while attempt remains needs_reconcile
        with self.store.connect() as db:
            db.execute("UPDATE jobs SET state='failed' WHERE id=?", (job_id,))
            ver = db.execute("SELECT version FROM jobs WHERE id=?", (job_id,)).fetchone()["version"]

        with self.assertRaises(ValueError) as ctx:
            self.reviews.retry(job_id, self.reviewer_secret, expected_version=ver)
        self.assertIn("is in non-terminal state 'needs_reconcile'", str(ctx.exception))

    # =========================================================================
    # Requirement 4: Reviewer secret required & worker token rejected
    # =========================================================================
    def test_04_reviewer_secret_required_and_worker_token_rejected(self) -> None:
        """4. reviewer secret required (Reviews._authorize, wrong secret rejected,
        worker token cannot be used as reviewer secret).
        """
        # Secret length must be >= 32 chars
        with self.assertRaises(ValueError):
            Reviews(self.store, "short_secret")
        with self.assertRaises(ValueError):
            Reviews(self.store, " " * 32)

        # Wrong secret rejected via _authorize and retry
        with self.assertRaises(ReviewAuthError):
            self.reviews._authorize("wrong_reviewer_secret_32_characters_here")
        with self.assertRaises(ReviewAuthError):
            self.reviews._authorize("")

        job_id = self._create_job("req4-job")
        res = self.dispatcher.start(job_id)
        att_id = res["id"]
        job = self._get_job(job_id)
        worker_token = job["token"]

        self.attempts.observe(att_id, worker_token, "failed")
        job = self._get_job(job_id)

        # Wrong secret on retry
        with self.assertRaises(ReviewAuthError):
            self.reviews.retry(
                job_id,
                "wrong_reviewer_secret_32_characters_here",
                expected_version=job["version"],
            )

        # Worker token passed as reviewer secret (when different from secret)
        with self.assertRaises(ReviewAuthError):
            self.reviews.retry(
                job_id,
                worker_token,
                expected_version=job["version"],
            )

        # Worker token explicitly rejected even if reviewer secret equals worker token
        coincident_reviews = Reviews(self.store, worker_token)
        with self.assertRaises(ReviewAuthError) as ctx:
            coincident_reviews.retry(
                job_id,
                worker_token,
                expected_version=job["version"],
            )
        self.assertIn("worker execution token cannot be accepted", str(ctx.exception))

    # =========================================================================
    # Requirement 5: Retry cap and strict int validation
    # =========================================================================
    def test_05_retry_cap_and_strict_int_validation(self) -> None:
        """5. retry cap (operator policy 1..10, strict int validation rejecting bool,
        refuse when attempt count >= max_attempts).
        """
        job_id = self._create_job("req5-job")
        res = self.dispatcher.start(job_id)
        att_id = res["id"]
        job = self._get_job(job_id)
        self.attempts.observe(att_id, job["token"], "failed")
        job = self._get_job(job_id)
        ver = job["version"]

        # Strict int validation rejecting bool and out-of-range values
        invalid_max_attempts = [True, False, 0, 11, -1, 3.5, "3", None]
        for val in invalid_max_attempts:
            with self.subTest(max_attempts=val):
                with self.assertRaises(ValueError):
                    self.reviews.retry(job_id, self.reviewer_secret, ver, max_attempts=val)

        # Refusal when attempt count >= max_attempts (1 attempt >= 1 cap)
        with self.assertRaises(ValueError) as ctx:
            self.reviews.retry(job_id, self.reviewer_secret, ver, max_attempts=1)
        self.assertIn("has reached maximum attempts (1 >= 1)", str(ctx.exception))

        # Retry with cap 2 succeeds
        ret = self.reviews.retry(job_id, self.reviewer_secret, ver, max_attempts=2)
        self.assertEqual(ret["state"], "queued")

        # Run attempt 2 and fail it
        self.fake_runner.override_start_run_id = "native-run-2"
        res2 = self.dispatcher.start(job_id)
        job2 = self._get_job(job_id)
        self.attempts.observe(res2["id"], job2["token"], "failed")
        job2 = self._get_job(job_id)

        # Now 2 attempts in DB: cap 2 refuses
        with self.assertRaises(ValueError) as ctx:
            self.reviews.retry(job_id, self.reviewer_secret, job2["version"], max_attempts=2)
        self.assertIn("has reached maximum attempts (2 >= 2)", str(ctx.exception))

        # Cap 3 permits retry
        ret2 = self.reviews.retry(job_id, self.reviewer_secret, job2["version"], max_attempts=3)
        self.assertEqual(ret2["state"], "queued")

    # =========================================================================
    # Requirement 6: Stale version rejected
    # =========================================================================
    def test_06_stale_version_rejected_and_increments_on_retry(self) -> None:
        """6. stale version (job must match exact version, version mismatch rejected,
        old-version retry refuses after retry increments version).
        """
        job_id = self._create_job("req6-job")
        res = self.dispatcher.start(job_id)
        job = self._get_job(job_id)
        self.attempts.observe(res["id"], job["token"], "failed")
        job = self._get_job(job_id)
        current_version = job["version"]

        # Strict int validation on version
        for invalid_ver in [True, False, -1, 2.0, "1", None]:
            with self.subTest(version=invalid_ver):
                with self.assertRaises(ValueError):
                    self.reviews.retry(job_id, self.reviewer_secret, expected_version=invalid_ver)

        # Version mismatch before retry
        with self.assertRaises(ValueError) as ctx:
            self.reviews.retry(job_id, self.reviewer_secret, expected_version=current_version - 1)
        self.assertIn("version mismatch", str(ctx.exception))

        with self.assertRaises(ValueError) as ctx:
            self.reviews.retry(job_id, self.reviewer_secret, expected_version=current_version + 1)
        self.assertIn("version mismatch", str(ctx.exception))

        # Successful retry increments version
        retry_res = self.reviews.retry(
            job_id,
            self.reviewer_secret,
            expected_version=current_version,
        )
        new_version = retry_res["version"]
        self.assertEqual(new_version, current_version + 1)

        # Old-version retry refuses immediately
        with self.assertRaises(ValueError):
            self.reviews.retry(job_id, self.reviewer_secret, expected_version=current_version)

    # =========================================================================
    # Requirement 7: Old token callbacks fail
    # =========================================================================
    def test_07_old_token_callbacks_fail_after_requeue_and_next_attempt(self) -> None:
        """7. old token callbacks fail (prior owner callbacks with old token must fail
        after requeue / next attempt on observe and acknowledge).
        """
        job_id = self._create_job("req7-job")
        res1 = self.dispatcher.start(job_id)
        att1_id = res1["id"]
        job1 = self._get_job(job_id)
        token1 = job1["token"]

        self.attempts.observe(att1_id, token1, "failed")
        job1 = self._get_job(job_id)

        # Retry requeues job and clears owner/token
        self.reviews.retry(job_id, self.reviewer_secret, expected_version=job1["version"])

        # Callbacks with old token immediately after requeue fail
        with self.assertRaises(ValueError) as ctx:
            self.attempts.observe(att1_id, token1, "failed")
        self.assertIn("stale owner", str(ctx.exception))

        with self.assertRaises(ValueError) as ctx:
            self.attempts.acknowledge(att1_id, token1, "native-old-call")
        self.assertIn("stale ownership token on job", str(ctx.exception))

        # Launch second attempt with new token
        self.fake_runner.override_start_run_id = "native-attempt-2"
        res2 = self.dispatcher.start(job_id)
        att2_id = res2["id"]
        job2 = self._get_job(job_id)
        token2 = job2["token"]
        self.assertNotEqual(token1, token2)

        # Callbacks with old token after next attempt starts fail
        with self.assertRaises(ValueError) as ctx:
            self.attempts.observe(att1_id, token1, "failed")
        self.assertIn("stale owner", str(ctx.exception))

        with self.assertRaises(ValueError) as ctx:
            self.attempts.acknowledge(att1_id, token1, "native-old-call")
        self.assertIn("stale ownership token on job", str(ctx.exception))

        with self.assertRaises(ValueError) as ctx:
            self.attempts.observe(att2_id, token1, "running")
        self.assertIn("invalid ownership token for attempt", str(ctx.exception))

        with self.assertRaises(ValueError) as ctx:
            self.attempts.acknowledge(att2_id, token1, "native-attempt-2")
        self.assertIn("invalid ownership token for attempt", str(ctx.exception))

    # =========================================================================
    # Requirement 8: Old nativeID cannot be reused
    # =========================================================================
    def test_08_old_native_id_cannot_be_reused_unique_constraint(self) -> None:
        """8. old nativeID cannot be reused even after current binding cleared
        (idx_attempts_runtime_native constraint).
        """
        job_id = self._create_job("req8-job")
        reused_native_id = "native-fixed-duplicate-id"

        self.fake_runner.override_start_run_id = reused_native_id
        res1 = self.dispatcher.start(job_id)
        att1_id = res1["id"]
        job1 = self._get_job(job_id)
        token1 = job1["token"]

        self.attempts.observe(att1_id, token1, "failed")
        job1 = self._get_job(job_id)

        # Retry clears native_runs row
        self.reviews.retry(job_id, self.reviewer_secret, expected_version=job1["version"])

        # Confirm native_runs binding was cleared
        with self.store.connect() as db:
            row = db.execute("SELECT * FROM native_runs WHERE job_id=?", (job_id,)).fetchone()
            self.assertIsNone(row)

        # Second start with fake runner returning the SAME native ID
        self.fake_runner.override_start_run_id = reused_native_id
        res2 = self.dispatcher.start(job_id)
        # Dispatcher catches duplicate native ID in acknowledge and moves attempt to needs_reconcile
        self.assertEqual(res2["state"], "needs_reconcile")

        # Direct call to acknowledge with reused native ID raises duplicate native_id error
        job2 = self._get_job(job_id)
        with self.assertRaises(ValueError) as ctx:
            self.attempts.acknowledge(res2["id"], job2["token"], reused_native_id)
        self.assertIn("duplicate native_id in attempts for runtime", str(ctx.exception))

        # Direct SQL insertion confirms unique index idx_attempts_runtime_native blocks it
        with self.assertRaises(sqlite3.IntegrityError):
            with self.store.connect() as db:
                db.execute(
                    """INSERT INTO attempts (id, job_id, request_key, request_hash, runtime,
                       route_id, owner_token, native_id, state, created_at, updated_at)
                       VALUES ('manual-att-id', ?, 'dup-key', 'hash', 'antigravity', 'route',
                       'tok', ?, 'running', 1.0, 1.0)""",
                    (job_id, reused_native_id),
                )

    # =========================================================================
    # Requirement 9: Historical review/native attempts persist
    # =========================================================================
    def test_09_historical_review_and_native_attempts_persist(self) -> None:
        """9. historical review/native attempts persist (all attempts rows and review rows remain in DB)."""
        job_id = self._create_job("req9-job")

        # Attempt 1 -> completes -> awaiting_review -> rejected review
        self.fake_runner.override_start_run_id = "native-run-1"
        res1 = self.dispatcher.start(job_id)
        job1 = self._get_job(job_id)
        self.attempts.observe(res1["id"], job1["token"], "awaiting_review")
        job1 = self._get_job(job_id)

        dec1 = self._record_rejected_review(job_id, job1["version"])
        job1 = self._get_job(job_id)
        self.assertEqual(job1["state"], "rejected")

        # Retry 1
        self.reviews.retry(job_id, self.reviewer_secret, expected_version=job1["version"])

        # Attempt 2 -> fails
        self.fake_runner.override_start_run_id = "native-run-2"
        res2 = self.dispatcher.start(job_id)
        job2 = self._get_job(job_id)
        self.attempts.observe(res2["id"], job2["token"], "failed")
        job2 = self._get_job(job_id)

        # Retry 2
        self.reviews.retry(job_id, self.reviewer_secret, expected_version=job2["version"])

        # Attempt 3 -> running
        self.fake_runner.override_start_run_id = "native-run-3"
        res3 = self.dispatcher.start(job_id)

        # Verify all 3 historical attempts remain intact in DB
        attempts = self._get_attempts(job_id)
        self.assertEqual(len(attempts), 3)
        self.assertEqual(attempts[0]["id"], res1["id"])
        self.assertEqual(attempts[0]["native_id"], "native-run-1")
        self.assertEqual(attempts[1]["id"], res2["id"])
        self.assertEqual(attempts[1]["native_id"], "native-run-2")
        self.assertEqual(attempts[2]["id"], res3["id"])
        self.assertEqual(attempts[2]["native_id"], "native-run-3")

        # Verify review row remains in DB
        with self.store.connect() as db:
            reviews = db.execute("SELECT * FROM reviews WHERE job_id=?", (job_id,)).fetchall()
            self.assertEqual(len(reviews), 1)
            self.assertEqual(reviews[0]["id"], dec1["id"])
            self.assertEqual(reviews[0]["decision"], "rejected")

    # =========================================================================
    # Requirement 10: awaiting_review retry permitted only when rejected
    # =========================================================================
    def test_10_awaiting_review_attempt_permitted_only_when_rejected(self) -> None:
        """10. awaiting_review attempt permitted on retry only when job is rejected via reviewer decision."""
        job_id = self._create_job("req10-job")
        res = self.dispatcher.start(job_id)
        job = self._get_job(job_id)
        self.attempts.observe(res["id"], job["token"], "awaiting_review")
        job = self._get_job(job_id)

        # Case A: Job is still in awaiting_review state (refused)
        with self.assertRaises(ValueError) as ctx:
            self.reviews.retry(job_id, self.reviewer_secret, expected_version=job["version"])
        self.assertIn("cannot retry job in state 'awaiting_review'", str(ctx.exception))

        # Case B: Attempt is awaiting_review, job manually marked failed without rejection decision
        with self.store.connect() as db:
            db.execute("UPDATE jobs SET state='failed' WHERE id=?", (job_id,))
            ver = db.execute("SELECT version FROM jobs WHERE id=?", (job_id,)).fetchone()["version"]

        with self.assertRaises(ValueError) as ctx:
            self.reviews.retry(job_id, self.reviewer_secret, expected_version=ver)
        self.assertIn("attempt in awaiting_review state requires reviewer rejection decision", str(ctx.exception))

        # Case C: Job state is rejected without recorded reviewer rejection decision
        with self.store.connect() as db:
            db.execute("UPDATE attempts SET state='failed' WHERE id=?", (res["id"],))
            db.execute("UPDATE jobs SET state='rejected' WHERE id=?", (job_id,))
            ver = db.execute("SELECT version FROM jobs WHERE id=?", (job_id,)).fetchone()["version"]

        with self.assertRaises(ValueError) as ctx:
            self.reviews.retry(job_id, self.reviewer_secret, expected_version=ver)
        self.assertIn("job rejected state requires recorded reviewer rejection decision", str(ctx.exception))

        # Case D: Reviewer properly records rejection decision via Reviews.decide
        with self.store.connect() as db:
            db.execute("UPDATE attempts SET state='awaiting_review' WHERE id=?", (res["id"],))
            db.execute("UPDATE jobs SET state='awaiting_review' WHERE id=?", (job_id,))
            ver = db.execute("SELECT version FROM jobs WHERE id=?", (job_id,)).fetchone()["version"]

        self._record_rejected_review(job_id, ver)
        job = self._get_job(job_id)
        self.assertEqual(job["state"], "rejected")

        # Retry is now permitted!
        retry_res = self.reviews.retry(job_id, self.reviewer_secret, expected_version=job["version"])
        self.assertEqual(retry_res["state"], "queued")

    # =========================================================================
    # Requirement 11: Return values contain only public fields
    # =========================================================================
    def test_11_return_values_contain_only_public_fields(self) -> None:
        """11. Return values from Reviews.retry contain only public job_id, state, version (no secrets)."""
        job_id = self._create_job("req11-job")
        res = self.dispatcher.start(job_id)
        job = self._get_job(job_id)
        worker_token = job["token"]
        self.attempts.observe(res["id"], worker_token, "failed")
        job = self._get_job(job_id)

        result = self.reviews.retry(job_id, self.reviewer_secret, expected_version=job["version"])

        # Strict key assertion
        self.assertEqual(set(result.keys()), {"job_id", "state", "version"})
        self.assertEqual(result["job_id"], job_id)
        self.assertEqual(result["state"], "queued")
        self.assertEqual(result["version"], job["version"] + 1)

        # No secrets leaked
        result_str = json.dumps(result)
        self.assertNotIn(self.reviewer_secret, result_str)
        self.assertNotIn(worker_token, result_str)
        self.assertNotIn("token", result)
        self.assertNotIn("secret", result)

    # =========================================================================
    # Requirement 12: Store.event retry_queued recorded
    # =========================================================================
    def test_12_store_event_retry_queued_recorded(self) -> None:
        """12. Store.event retry_queued is recorded."""
        job_id = self._create_job("req12-job")
        res = self.dispatcher.start(job_id)
        job = self._get_job(job_id)
        self.attempts.observe(res["id"], job["token"], "failed")
        job = self._get_job(job_id)

        self.reviews.retry(job_id, self.reviewer_secret, expected_version=job["version"])

        with self.store.connect() as db:
            events = db.execute(
                "SELECT state FROM events WHERE job_id=? ORDER BY seq ASC",
                (job_id,),
            ).fetchall()
            event_states = [r["state"] for r in events]

        self.assertIn("retry_queued", event_states)
        # retry_queued occurs after failed
        idx_failed = event_states.index("failed")
        idx_retry = event_states.index("retry_queued")
        self.assertGreater(idx_retry, idx_failed)

    # =========================================================================
    # Requirement 13: Dispatcher request keys do not contain raw token
    # =========================================================================
    def test_13_dispatcher_request_keys_do_not_contain_raw_token(self) -> None:
        """13. Dispatcher request keys do not contain raw token."""
        job_id = self._create_job("req13-job")

        # Attempt 1
        res1 = self.dispatcher.start(job_id)
        job1 = self._get_job(job_id)
        token1 = job1["token"]
        self.attempts.observe(res1["id"], token1, "failed")
        job1 = self._get_job(job_id)

        # Retry
        self.reviews.retry(job_id, self.reviewer_secret, expected_version=job1["version"])

        # Attempt 2
        self.fake_runner.override_start_run_id = "native-attempt-2"
        res2 = self.dispatcher.start(job_id)
        job2 = self._get_job(job_id)
        token2 = job2["token"]

        attempts = self._get_attempts(job_id)
        self.assertEqual(len(attempts), 2)

        key1 = attempts[0]["request_key"]
        key2 = attempts[1]["request_key"]

        # Initial attempt request_key format
        self.assertEqual(key1, f"dispatch:{job_id}")

        # Subsequent attempt request_key uses SHA-256 digest of token, not raw token
        expected_hash = hashlib.sha256(token2.encode("utf-8")).hexdigest()
        self.assertEqual(key2, f"dispatch:{job_id}:{expected_hash}")

        # Assert raw tokens never appear anywhere in any request key
        self.assertNotIn(token1, key1)
        self.assertNotIn(token1, key2)
        self.assertNotIn(token2, key1)
        self.assertNotIn(token2, key2)

    # =========================================================================
    # Additional Guardrails: Legacy jobs & token mismatch
    # =========================================================================
    def test_14_legacy_job_without_attempts_refused(self) -> None:
        """Do not requeue legacy jobs lacking attempt evidence."""
        job_id = self._create_job("req14-legacy-job")
        # Manually set job state to failed without creating any attempt
        with self.store.connect() as db:
            db.execute("UPDATE jobs SET state='failed' WHERE id=?", (job_id,))
            ver = db.execute("SELECT version FROM jobs WHERE id=?", (job_id,)).fetchone()["version"]

        with self.assertRaises(ValueError) as ctx:
            self.reviews.retry(job_id, self.reviewer_secret, expected_version=ver)
        self.assertIn("has no existing attempts; cannot retry without attempt evidence", str(ctx.exception))

    def test_15_attempt_owner_token_mismatch_refused(self) -> None:
        """Latest attempt owner_token must match job token."""
        job_id = self._create_job("req15-mismatch-job")
        res = self.dispatcher.start(job_id)
        job = self._get_job(job_id)
        self.attempts.observe(res["id"], job["token"], "failed")
        job = self._get_job(job_id)

        # Corrupt job token to mismatch latest attempt
        with self.store.connect() as db:
            db.execute("UPDATE jobs SET token='corrupted-token' WHERE id=?", (job_id,))

        with self.assertRaises(ValueError) as ctx:
            self.reviews.retry(job_id, self.reviewer_secret, expected_version=job["version"])
        self.assertTrue(
            "current attempt matching job token not found" in str(ctx.exception)
            or "latest attempt owner_token does not match job token" in str(ctx.exception)
        )


if __name__ == "__main__":
    unittest.main()
