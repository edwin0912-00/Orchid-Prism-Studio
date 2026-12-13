"""Comprehensive unit tests for Orchid Review authority module (review.py).

Testing all 16 requirements:
 1. wrong token (capture & decide reject with ValueError or PermissionError)
 2. stale version (capture & decide reject if expected_version does not match current jobs.version)
 3. changed bytes/checks after capture (decide rejects if file content or checks differ from captured fingerprint)
 4. symlink escape (reject symlinks to files outside workspace, inside workspace, and symlink parent dirs)
 5. hardlinks reject (reject files with st_nlink > 1)
 6. invalid path handling (reject absolute paths, paths containing '..', '.git', empty/whitespace, directories)
 7. malformed checks reject (missing keys, non-string name/evidence, non-bool passed, empty checks list)
 8. failed checks deny acceptance (decision='accepted' with passed=False raises ValueError)
 9. valid rejection with failed checks (decision='rejected' with passed=False succeeds, transitions job to 'rejected', increments version, Store.event emitted)
10. valid acceptance (decision='accepted' with all passed=True succeeds, transitions job to 'accepted', increments version, Store.event emitted)
11. double decide / stale transition reject (calling decide twice or on non-awaiting_review job rejects)
12. no worker execution token acceptance (attempting to use job's worker token as reviewer token fails)
13. restart with same credential (create new Reviews(store, secret) instance and verify review_status(job_id) works)
14. post-accept file change invalidates status (modifying or deleting a file after accepted review causes review_status(job_id)['valid'] == False)
15. no token in outputs (capture, decide, review_status outputs do not contain reviewer_token, reviewer_secret, or worker token)
16. reviewer_secret length validation (requires string >= 32 characters, else ValueError)
"""

import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
import time
import unittest
import uuid

from board import Store
from review import Reviews, ReviewAuthError


def _valid_checks():
    return [
        {"name": "unit_tests", "passed": True, "evidence": "42 passed, 0 failed"},
        {"name": "typecheck", "passed": True, "evidence": "mypy passed cleanly"},
    ]


def _failed_checks():
    return [
        {"name": "unit_tests", "passed": False, "evidence": "1 test failed: test_auth"},
        {"name": "typecheck", "passed": True, "evidence": "mypy passed cleanly"},
    ]


class BaseReviewTestCase(unittest.TestCase):
    def setUp(self):
        self._temp_dir = tempfile.TemporaryDirectory()
        self.temp_path = Path(self._temp_dir.name).resolve()
        self.workspace_dir = self.temp_path / "workspace"
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.temp_path / "store.db"
        self.store = Store(self.db_path)
        self.reviewer_secret = "orchid_reviewer_master_key_secure_32_bytes_or_more!"
        self.reviews = Reviews(self.store, self.reviewer_secret)

    def tearDown(self):
        self._temp_dir.cleanup()

    def _setup_job(self, state="awaiting_review", files=None):
        if files is None:
            files = {"solution.py": b"print('valid solution')\n"}

        for rel_p, content in files.items():
            full_p = self.workspace_dir / rel_p
            full_p.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, str):
                content = content.encode("utf-8")
            full_p.write_bytes(content)

        req_key = f"req-{uuid.uuid4()}"
        job_id = self.store.submit(req_key, "implementation task", str(self.workspace_dir))
        worker_token = self.store.claim(job_id, "worker-orchid-1")

        if state in ("running", "awaiting_review", "accepted", "rejected"):
            self.store.mark_running(job_id, worker_token, "antigravity", f"native-{uuid.uuid4()}")

        if state in ("awaiting_review", "accepted", "rejected"):
            self.store.transition(job_id, worker_token, "awaiting_review")

        with self.store.connect() as db:
            row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            current_version = row["version"]

        return job_id, worker_token, current_version


class TestReviewAuthErrorAndSecret(BaseReviewTestCase):
    """Requirement 16 & Class hierarchy."""

    def test_review_auth_error_inheritance(self):
        self.assertTrue(issubclass(ReviewAuthError, PermissionError))
        self.assertTrue(issubclass(ReviewAuthError, ValueError))
        err = ReviewAuthError("auth failure")
        self.assertIsInstance(err, PermissionError)
        self.assertIsInstance(err, ValueError)

    def test_reviewer_secret_length_validation(self):
        # 16. reviewer_secret length validation (requires string >= 32 characters, else ValueError)
        # Less than 32 chars
        with self.assertRaises(ValueError):
            Reviews(self.store, "short_key")

        with self.assertRaises(ValueError):
            Reviews(self.store, "a" * 31)

        # Empty string
        with self.assertRaises(ValueError):
            Reviews(self.store, "")

        # Whitespace string of 32 chars
        with self.assertRaises(ValueError):
            Reviews(self.store, " " * 32)

        # Non-string types
        with self.assertRaises(ValueError):
            Reviews(self.store, None)

        with self.assertRaises(ValueError):
            Reviews(self.store, 12345678901234567890123456789012345)

        with self.assertRaises(ValueError):
            Reviews(self.store, b"a" * 32)

        # Exactly 32 characters succeeds
        valid_32 = Reviews(self.store, "a" * 32)
        self.assertIsNotNone(valid_32)

        # Greater than 32 characters succeeds
        valid_64 = Reviews(self.store, "k" * 64)
        self.assertIsNotNone(valid_64)

    def test_secret_not_stored_as_plaintext(self):
        # Secret should only be stored as digest internally, never plain secret
        for attr_val in self.reviews.__dict__.values():
            self.assertNotEqual(attr_val, self.reviewer_secret)


class TestAuthentication(BaseReviewTestCase):
    """Requirements 1 & 12."""

    def test_wrong_token_rejects_capture_and_decide(self):
        # 1. wrong token (capture & decide reject with ValueError or PermissionError)
        job_id, _, version = self._setup_job()
        wrong_token = "wrong_reviewer_token_value_32_chars_long!"

        with self.assertRaises((ValueError, PermissionError)):
            self.reviews.capture(job_id, wrong_token, version, ["solution.py"], _valid_checks())

        with self.assertRaises((ValueError, PermissionError)):
            self.reviews.capture(job_id, "", version, ["solution.py"], _valid_checks())

        # Now capture with valid token to get valid fingerprint
        cap = self.reviews.capture(job_id, self.reviewer_secret, version, ["solution.py"], _valid_checks())
        fingerprint = cap["fingerprint"]

        # decide rejects with wrong token
        with self.assertRaises((ValueError, PermissionError)):
            self.reviews.decide(
                job_id, wrong_token, version, ["solution.py"], _valid_checks(), fingerprint, "accepted"
            )

        with self.assertRaises((ValueError, PermissionError)):
            self.reviews.decide(
                job_id, "", version, ["solution.py"], _valid_checks(), fingerprint, "accepted"
            )

    def test_worker_token_cannot_be_reviewer_token(self):
        # 12. no worker execution token acceptance (attempting to use job's worker token as reviewer token fails)
        job_id, worker_token, version = self._setup_job()

        with self.assertRaises((ValueError, PermissionError)):
            self.reviews.capture(job_id, worker_token, version, ["solution.py"], _valid_checks())

        cap = self.reviews.capture(job_id, self.reviewer_secret, version, ["solution.py"], _valid_checks())
        fingerprint = cap["fingerprint"]

        with self.assertRaises((ValueError, PermissionError)):
            self.reviews.decide(
                job_id, worker_token, version, ["solution.py"], _valid_checks(), fingerprint, "accepted"
            )

    def test_worker_token_matching_secret_still_fails(self):
        # Even if reviewer_secret happens to equal worker_token, worker token must be rejected
        worker_matching_secret = "a" * 32
        reviews_special = Reviews(self.store, worker_matching_secret)

        req_key = f"req-{uuid.uuid4()}"
        job_id = self.store.submit(req_key, "task", str(self.workspace_dir))
        # Claim with that specific secret as worker token by patching or direct db setup
        with self.store.connect() as db:
            db.execute(
                "UPDATE jobs SET state='leased', owner='worker', token=?, version=version+1 WHERE id=?",
                (worker_matching_secret, job_id),
            )
            db.execute(
                "UPDATE jobs SET state='running', version=version+1 WHERE id=?",
                (job_id,),
            )
            db.execute(
                "UPDATE jobs SET state='awaiting_review', version=version+1 WHERE id=?",
                (job_id,),
            )
            row = db.execute("SELECT version FROM jobs WHERE id=?", (job_id,)).fetchone()
            ver = row["version"]

        (self.workspace_dir / "solution.py").write_bytes(b"content")

        with self.assertRaises(ReviewAuthError):
            reviews_special.capture(job_id, worker_matching_secret, ver, ["solution.py"], _valid_checks())


class TestVersionAndStateGuards(BaseReviewTestCase):
    """Requirements 2 & 11."""

    def test_stale_version_rejects_capture_and_decide(self):
        # 2. stale version (capture & decide reject if expected_version does not match current jobs.version)
        job_id, _, version = self._setup_job()

        # Capture with stale expected_version
        with self.assertRaises(ValueError):
            self.reviews.capture(job_id, self.reviewer_secret, version - 1, ["solution.py"], _valid_checks())

        with self.assertRaises(ValueError):
            self.reviews.capture(job_id, self.reviewer_secret, version + 1, ["solution.py"], _valid_checks())

        # Capture with correct version
        cap = self.reviews.capture(job_id, self.reviewer_secret, version, ["solution.py"], _valid_checks())
        fingerprint = cap["fingerprint"]

        # Decide with stale expected_version
        with self.assertRaises(ValueError):
            self.reviews.decide(
                job_id, self.reviewer_secret, version - 1, ["solution.py"], _valid_checks(), fingerprint, "accepted"
            )

        with self.assertRaises(ValueError):
            self.reviews.decide(
                job_id, self.reviewer_secret, version + 1, ["solution.py"], _valid_checks(), fingerprint, "accepted"
            )

    def test_version_bump_between_capture_and_decide_rejects(self):
        job_id, _, version = self._setup_job()
        cap = self.reviews.capture(job_id, self.reviewer_secret, version, ["solution.py"], _valid_checks())
        fingerprint = cap["fingerprint"]

        # Bump version out-of-band in store
        with self.store.connect() as db:
            db.execute("UPDATE jobs SET version=version+1 WHERE id=?", (job_id,))

        with self.assertRaises(ValueError):
            self.reviews.decide(
                job_id, self.reviewer_secret, version, ["solution.py"], _valid_checks(), fingerprint, "accepted"
            )

    def test_double_decide_and_non_awaiting_review_rejects(self):
        # 11. double decide / stale transition reject (calling decide twice or on non-awaiting_review job rejects)
        job_id, _, version = self._setup_job()
        cap = self.reviews.capture(job_id, self.reviewer_secret, version, ["solution.py"], _valid_checks())
        fingerprint = cap["fingerprint"]

        # First decide succeeds
        dec = self.reviews.decide(
            job_id, self.reviewer_secret, version, ["solution.py"], _valid_checks(), fingerprint, "accepted"
        )
        self.assertEqual(dec["decision"], "accepted")

        # Second decide call with original version rejects
        with self.assertRaises(ValueError):
            self.reviews.decide(
                job_id, self.reviewer_secret, version, ["solution.py"], _valid_checks(), fingerprint, "accepted"
            )

        # Second decide call with new version also rejects (state is now 'accepted', not 'awaiting_review')
        with self.assertRaises(ValueError):
            self.reviews.decide(
                job_id, self.reviewer_secret, version + 1, ["solution.py"], _valid_checks(), fingerprint, "accepted"
            )

    def test_capture_and_decide_reject_on_other_job_states(self):
        for initial_state in ("queued", "leased", "running"):
            with self.subTest(state=initial_state):
                j_id, _, ver = self._setup_job(state=initial_state)
                with self.assertRaises(ValueError):
                    self.reviews.capture(j_id, self.reviewer_secret, ver, ["solution.py"], _valid_checks())


class TestTamperingAndFingerprint(BaseReviewTestCase):
    """Requirement 3."""

    def test_changed_bytes_after_capture_rejects_decide(self):
        # 3. changed bytes/checks after capture (decide rejects if file content or checks differ from captured fingerprint)
        job_id, _, version = self._setup_job(files={"main.py": b"original content"})
        cap = self.reviews.capture(job_id, self.reviewer_secret, version, ["main.py"], _valid_checks())
        fingerprint = cap["fingerprint"]

        # Mutate file content
        (self.workspace_dir / "main.py").write_bytes(b"tampered content")

        with self.assertRaises(ValueError):
            self.reviews.decide(
                job_id, self.reviewer_secret, version, ["main.py"], _valid_checks(), fingerprint, "accepted"
            )

    def test_changed_checks_after_capture_rejects_decide(self):
        job_id, _, version = self._setup_job()
        initial_checks = _valid_checks()
        cap = self.reviews.capture(job_id, self.reviewer_secret, version, ["solution.py"], initial_checks)
        fingerprint = cap["fingerprint"]

        # Mutate check evidence
        tampered_checks = [
            {"name": initial_checks[0]["name"], "passed": True, "evidence": "tampered evidence"},
            initial_checks[1],
        ]

        with self.assertRaises(ValueError):
            self.reviews.decide(
                job_id, self.reviewer_secret, version, ["solution.py"], tampered_checks, fingerprint, "accepted"
            )

    def test_tampered_fingerprint_rejects_decide(self):
        job_id, _, version = self._setup_job()
        self.reviews.capture(job_id, self.reviewer_secret, version, ["solution.py"], _valid_checks())
        bogus_fingerprint = "0" * 64

        with self.assertRaises(ValueError):
            self.reviews.decide(
                job_id, self.reviewer_secret, version, ["solution.py"], _valid_checks(), bogus_fingerprint, "accepted"
            )

    def test_file_deleted_after_capture_rejects_decide(self):
        job_id, _, version = self._setup_job(files={"app.py": b"code"})
        cap = self.reviews.capture(job_id, self.reviewer_secret, version, ["app.py"], _valid_checks())
        fingerprint = cap["fingerprint"]

        (self.workspace_dir / "app.py").unlink()

        with self.assertRaises(ValueError):
            self.reviews.decide(
                job_id, self.reviewer_secret, version, ["app.py"], _valid_checks(), fingerprint, "accepted"
            )


class TestSymlinksAndHardlinks(BaseReviewTestCase):
    """Requirements 4 & 5."""

    def test_symlink_pointing_outside_workspace_rejected(self):
        # 4. symlink escape (reject symlinks to files outside workspace, inside workspace, and symlink parent dirs)
        outside_file = self.temp_path / "external_secret.txt"
        outside_file.write_bytes(b"sensitive data")

        job_id, _, version = self._setup_job()
        link_path = self.workspace_dir / "external_symlink.txt"
        os.symlink(outside_file, link_path)

        with self.assertRaises(ValueError):
            self.reviews.capture(job_id, self.reviewer_secret, version, ["external_symlink.txt"], _valid_checks())

    def test_symlink_pointing_inside_workspace_rejected(self):
        job_id, _, version = self._setup_job(files={"target.txt": b"internal"})
        link_path = self.workspace_dir / "internal_symlink.txt"
        os.symlink(self.workspace_dir / "target.txt", link_path)

        with self.assertRaises(ValueError):
            self.reviews.capture(job_id, self.reviewer_secret, version, ["internal_symlink.txt"], _valid_checks())

    def test_symlink_parent_directory_rejected(self):
        outside_dir = self.temp_path / "outside_dir"
        outside_dir.mkdir()
        (outside_dir / "nested.txt").write_bytes(b"inside outside dir")

        job_id, _, version = self._setup_job()
        sym_dir = self.workspace_dir / "linked_parent"
        os.symlink(outside_dir, sym_dir)

        with self.assertRaises(ValueError):
            self.reviews.capture(
                job_id, self.reviewer_secret, version, ["linked_parent/nested.txt"], _valid_checks()
            )

    def test_hardlinks_rejected(self):
        # 5. hardlinks reject (reject files with st_nlink > 1)
        job_id, _, version = self._setup_job(files={"original.txt": b"shared content"})
        os.link(self.workspace_dir / "original.txt", self.workspace_dir / "hardlink.txt")

        # Test original file with st_nlink > 1 in capture
        with self.assertRaises(ValueError):
            self.reviews.capture(job_id, self.reviewer_secret, version, ["original.txt"], _valid_checks())

        # Test hardlink file with st_nlink > 1 in capture
        with self.assertRaises(ValueError):
            self.reviews.capture(job_id, self.reviewer_secret, version, ["hardlink.txt"], _valid_checks())

    def test_decide_rejects_symlink_and_hardlink(self):
        # Create valid capture first
        job_id, _, version = self._setup_job(files={"normal.txt": b"normal content"})
        cap = self.reviews.capture(job_id, self.reviewer_secret, version, ["normal.txt"], _valid_checks())
        fingerprint = cap["fingerprint"]

        # 1. Replace normal.txt with a symlink to outside file before decide
        outside = self.temp_path / "outside.txt"
        outside.write_bytes(b"normal content")
        (self.workspace_dir / "normal.txt").unlink()
        os.symlink(outside, self.workspace_dir / "normal.txt")

        with self.assertRaises(ValueError):
            self.reviews.decide(
                job_id, self.reviewer_secret, version, ["normal.txt"], _valid_checks(), fingerprint, "accepted"
            )

        # 2. Hardlink created to normal.txt before decide
        (self.workspace_dir / "normal.txt").unlink()
        (self.workspace_dir / "normal.txt").write_bytes(b"normal content")
        os.link(self.workspace_dir / "normal.txt", self.workspace_dir / "hl.txt")

        with self.assertRaises(ValueError):
            self.reviews.decide(
                job_id, self.reviewer_secret, version, ["normal.txt"], _valid_checks(), fingerprint, "accepted"
            )


class TestPathHandling(BaseReviewTestCase):
    """Requirement 6."""

    def test_invalid_paths_handling(self):
        # 6. invalid path handling (reject absolute paths, paths containing '..', '.git', empty/whitespace, directories)
        job_id, _, version = self._setup_job(files={"valid.txt": b"content"})
        (self.workspace_dir / "sub_dir").mkdir()

        invalid_cases = [
            "/etc/passwd",
            str(self.workspace_dir / "valid.txt"),
            "../escape.txt",
            "sub_dir/../../escape.txt",
            ".git",
            ".git/config",
            "sub_dir/.git/HEAD",
            "",
            "   ",
            "\t",
            "\n",
            "sub_dir",  # Directory, not a regular file
            "valid.txt/",  # Trailing slash
            "nonexistent_file.txt",
            "val\0id.txt",
        ]

        for bad_p in invalid_cases:
            with self.subTest(path=bad_p):
                with self.assertRaises(ValueError):
                    self.reviews.capture(
                        job_id, self.reviewer_secret, version, [bad_p], _valid_checks()
                    )

    def test_duplicate_paths_rejected(self):
        job_id, _, version = self._setup_job(files={"file1.txt": b"a", "file2.txt": b"b"})
        with self.assertRaises(ValueError):
            self.reviews.capture(
                job_id, self.reviewer_secret, version, ["file1.txt", "file1.txt"], _valid_checks()
            )

    def test_empty_paths_list_rejected(self):
        job_id, _, version = self._setup_job()
        with self.assertRaises(ValueError):
            self.reviews.capture(job_id, self.reviewer_secret, version, [], _valid_checks())


class TestChecksValidation(BaseReviewTestCase):
    """Requirement 7."""

    def test_malformed_checks_rejected(self):
        # 7. malformed checks reject (missing keys, non-string name/evidence, non-bool passed, empty checks list)
        job_id, _, version = self._setup_job()

        malformed_cases = [
            [],  # Empty checks list
            "not a list",
            [{"name": "test", "passed": True}],  # Missing evidence
            [{"name": "test", "evidence": "ok"}],  # Missing passed
            [{"passed": True, "evidence": "ok"}],  # Missing name
            [{"name": "test", "passed": True, "evidence": "ok", "extra": "forbidden"}],  # Extra key
            [{"name": 123, "passed": True, "evidence": "ok"}],  # Non-string name
            [{"name": "", "passed": True, "evidence": "ok"}],  # Empty name
            [{"name": "   ", "passed": True, "evidence": "ok"}],  # Whitespace name
            [{"name": "a\0b", "passed": True, "evidence": "ok"}],  # NUL in name
            [{"name": "test", "passed": 1, "evidence": "ok"}],  # Non-bool passed (int)
            [{"name": "test", "passed": "True", "evidence": "ok"}],  # Non-bool passed (str)
            [{"name": "test", "passed": None, "evidence": "ok"}],  # Non-bool passed (None)
            [{"name": "test", "passed": True, "evidence": 456}],  # Non-string evidence
            [{"name": "test", "passed": True, "evidence": ""}],  # Empty evidence
            [{"name": "test", "passed": True, "evidence": "   "}],  # Whitespace evidence
            [{"name": "test", "passed": True, "evidence": "ev\0idence"}],  # NUL in evidence
            ["not a dict"],
            [None],
        ]

        for bad_check in malformed_cases:
            with self.subTest(check=bad_check):
                with self.assertRaises(ValueError):
                    self.reviews.capture(
                        job_id, self.reviewer_secret, version, ["solution.py"], bad_check
                    )


class TestDecisionsAndTransitions(BaseReviewTestCase):
    """Requirements 8, 9, 10."""

    def test_failed_checks_deny_acceptance(self):
        # 8. failed checks deny acceptance (decision='accepted' with passed=False raises ValueError)
        job_id, _, version = self._setup_job()
        failed = _failed_checks()
        cap = self.reviews.capture(job_id, self.reviewer_secret, version, ["solution.py"], failed)
        fingerprint = cap["fingerprint"]

        # Attempting accepted decision with failed checks raises ValueError
        with self.assertRaises(ValueError):
            self.reviews.decide(
                job_id, self.reviewer_secret, version, ["solution.py"], failed, fingerprint, "accepted"
            )

        # Non-supported decision strings also raise ValueError
        for invalid_decision in ("approved", "pass", "fail", "", None):
            with self.subTest(decision=invalid_decision):
                with self.assertRaises(ValueError):
                    self.reviews.decide(
                        job_id, self.reviewer_secret, version, ["solution.py"], failed, fingerprint, invalid_decision
                    )

    def test_valid_rejection_with_failed_checks(self):
        # 9. valid rejection with failed checks (decision='rejected' with passed=False succeeds,
        # transitions job to 'rejected', increments version, Store.event emitted)
        job_id, _, version = self._setup_job()
        failed = _failed_checks()
        cap = self.reviews.capture(job_id, self.reviewer_secret, version, ["solution.py"], failed)
        fingerprint = cap["fingerprint"]

        dec = self.reviews.decide(
            job_id, self.reviewer_secret, version, ["solution.py"], failed, fingerprint, "rejected"
        )

        self.assertEqual(dec["decision"], "rejected")
        self.assertEqual(dec["job_id"], job_id)
        self.assertEqual(dec["fingerprint"], fingerprint)
        self.assertEqual(dec["version"], version + 1)

        # Check job in database
        with self.store.connect() as db:
            row = db.execute("SELECT state, version FROM jobs WHERE id=?", (job_id,)).fetchone()
            self.assertEqual(row["state"], "rejected")
            self.assertEqual(row["version"], version + 1)

            # Check event was emitted
            ev = db.execute(
                "SELECT * FROM events WHERE job_id=? AND state='rejected'", (job_id,)
            ).fetchone()
            self.assertIsNotNone(ev)

        # Check review_status
        status = self.reviews.review_status(job_id)
        self.assertIsNotNone(status)
        self.assertTrue(status["valid"])
        self.assertEqual(status["decision"], "rejected")

    def test_valid_acceptance(self):
        # 10. valid acceptance (decision='accepted' with all passed=True succeeds,
        # transitions job to 'accepted', increments version, Store.event emitted)
        job_id, _, version = self._setup_job(files={"app.py": b"code\n", "sub/lib.py": b"util\n"})
        valid = _valid_checks()
        paths = ["app.py", "sub/lib.py"]
        cap = self.reviews.capture(job_id, self.reviewer_secret, version, paths, valid)
        fingerprint = cap["fingerprint"]

        dec = self.reviews.decide(
            job_id, self.reviewer_secret, version, paths, valid, fingerprint, "accepted"
        )

        self.assertEqual(dec["decision"], "accepted")
        self.assertEqual(dec["job_id"], job_id)
        self.assertEqual(dec["fingerprint"], fingerprint)
        self.assertEqual(dec["version"], version + 1)

        # Verify job updated in database
        with self.store.connect() as db:
            row = db.execute("SELECT state, version FROM jobs WHERE id=?", (job_id,)).fetchone()
            self.assertEqual(row["state"], "accepted")
            self.assertEqual(row["version"], version + 1)

            # Verify Store.event emitted
            ev = db.execute(
                "SELECT * FROM events WHERE job_id=? AND state='accepted'", (job_id,)
            ).fetchone()
            self.assertIsNotNone(ev)

        # Verify review_status
        status = self.reviews.review_status(job_id)
        self.assertIsNotNone(status)
        self.assertTrue(status["valid"])
        self.assertEqual(status["decision"], "accepted")
        self.assertEqual(status["fingerprint"], fingerprint)


    def test_valid_rejection_with_passed_checks(self):
        # A reviewer may reject even if checks pass (e.g. policy violation)
        job_id, _, version = self._setup_job()
        valid = _valid_checks()
        cap = self.reviews.capture(job_id, self.reviewer_secret, version, ["solution.py"], valid)
        fingerprint = cap["fingerprint"]

        dec = self.reviews.decide(
            job_id, self.reviewer_secret, version, ["solution.py"], valid, fingerprint, "rejected"
        )
        self.assertEqual(dec["decision"], "rejected")


class TestPersistenceAndStatus(BaseReviewTestCase):
    """Requirements 13 & 14."""

    def test_restart_with_same_credential(self):
        # 13. restart with same credential (create new Reviews(store, secret) instance and verify review_status(job_id) works)
        job_id, _, version = self._setup_job()
        valid = _valid_checks()
        cap = self.reviews.capture(job_id, self.reviewer_secret, version, ["solution.py"], valid)
        self.reviews.decide(
            job_id, self.reviewer_secret, version, ["solution.py"], valid, cap["fingerprint"], "accepted"
        )

        # Simulate service restart: create new Reviews instance with same Store and secret
        reviews_restarted = Reviews(self.store, self.reviewer_secret)
        status = reviews_restarted.review_status(job_id)

        self.assertIsNotNone(status)
        self.assertTrue(status["valid"])
        self.assertEqual(status["decision"], "accepted")
        self.assertEqual(status["fingerprint"], cap["fingerprint"])

        # Can also operate on a fresh job
        job_id_2, _, version_2 = self._setup_job()
        cap_2 = reviews_restarted.capture(
            job_id_2, self.reviewer_secret, version_2, ["solution.py"], valid
        )
        dec_2 = reviews_restarted.decide(
            job_id_2, self.reviewer_secret, version_2, ["solution.py"], valid, cap_2["fingerprint"], "accepted"
        )
        self.assertEqual(dec_2["decision"], "accepted")

    def test_post_accept_file_modification_invalidates_status(self):
        # 14. post-accept file change invalidates status (modifying or deleting a file after accepted review causes review_status(job_id)['valid'] == False)
        job_id, _, version = self._setup_job(files={"code.py": b"v1 content"})
        cap = self.reviews.capture(job_id, self.reviewer_secret, version, ["code.py"], _valid_checks())
        self.reviews.decide(
            job_id, self.reviewer_secret, version, ["code.py"], _valid_checks(), cap["fingerprint"], "accepted"
        )

        self.assertTrue(self.reviews.review_status(job_id)["valid"])

        # Mutate file content
        (self.workspace_dir / "code.py").write_bytes(b"v2 modified content")
        self.assertFalse(self.reviews.review_status(job_id)["valid"])

        # Restoring original bytes makes it valid again
        (self.workspace_dir / "code.py").write_bytes(b"v1 content")
        self.assertTrue(self.reviews.review_status(job_id)["valid"])

    def test_post_accept_file_deletion_invalidates_status(self):
        job_id, _, version = self._setup_job(files={"code.py": b"content"})
        cap = self.reviews.capture(job_id, self.reviewer_secret, version, ["code.py"], _valid_checks())
        self.reviews.decide(
            job_id, self.reviewer_secret, version, ["code.py"], _valid_checks(), cap["fingerprint"], "accepted"
        )

        (self.workspace_dir / "code.py").unlink()
        self.assertFalse(self.reviews.review_status(job_id)["valid"])

    def test_post_accept_symlink_replacement_invalidates_status(self):
        job_id, _, version = self._setup_job(files={"code.py": b"content"})
        cap = self.reviews.capture(job_id, self.reviewer_secret, version, ["code.py"], _valid_checks())
        self.reviews.decide(
            job_id, self.reviewer_secret, version, ["code.py"], _valid_checks(), cap["fingerprint"], "accepted"
        )

        (self.workspace_dir / "code.py").unlink()
        other = self.temp_path / "other.py"
        other.write_bytes(b"content")
        os.symlink(other, self.workspace_dir / "code.py")

        self.assertFalse(self.reviews.review_status(job_id)["valid"])

    def test_post_accept_directory_replacement_invalidates_status(self):
        job_id, _, version = self._setup_job(files={"code.py": b"content"})
        cap = self.reviews.capture(job_id, self.reviewer_secret, version, ["code.py"], _valid_checks())
        self.reviews.decide(
            job_id, self.reviewer_secret, version, ["code.py"], _valid_checks(), cap["fingerprint"], "accepted"
        )

        (self.workspace_dir / "code.py").unlink()
        (self.workspace_dir / "code.py").mkdir()
        self.assertFalse(self.reviews.review_status(job_id)["valid"])

    def test_post_accept_workspace_deletion_invalidates_status(self):
        job_id, _, version = self._setup_job(files={"code.py": b"content"})
        cap = self.reviews.capture(job_id, self.reviewer_secret, version, ["code.py"], _valid_checks())
        self.reviews.decide(
            job_id, self.reviewer_secret, version, ["code.py"], _valid_checks(), cap["fingerprint"], "accepted"
        )

        # Point job workspace to non-existent directory
        with self.store.connect() as db:
            db.execute("UPDATE jobs SET workspace=? WHERE id=?", (str(self.temp_path / "gone"), job_id))

        self.assertFalse(self.reviews.review_status(job_id)["valid"])

    def test_review_status_unreviewed_job(self):
        job_id, _, _ = self._setup_job()
        self.assertIsNone(self.reviews.review_status(job_id))

    def test_review_status_invalid_job_id(self):
        with self.assertRaises(ValueError):
            self.reviews.review_status("")

        with self.assertRaises(ValueError):
            self.reviews.review_status("   ")

        with self.assertRaises(ValueError):
            self.reviews.review_status(None)


class TestNoTokensInOutputsAndDB(BaseReviewTestCase):
    """Requirement 15."""

    def test_no_token_in_outputs(self):
        # 15. no token in outputs (capture, decide, review_status outputs do not contain reviewer_token, reviewer_secret, or worker token)
        job_id, worker_token, version = self._setup_job()
        valid = _valid_checks()

        cap_res = self.reviews.capture(job_id, self.reviewer_secret, version, ["solution.py"], valid)
        dec_res = self.reviews.decide(
            job_id, self.reviewer_secret, version, ["solution.py"], valid, cap_res["fingerprint"], "accepted"
        )
        stat_res = self.reviews.review_status(job_id)

        forbidden_tokens = [self.reviewer_secret, worker_token]

        def assert_no_forbidden(obj, label):
            dumped = json.dumps(obj, default=str)
            for tok in forbidden_tokens:
                self.assertNotIn(
                    tok,
                    dumped,
                    f"Forbidden token found in {label} output!"
                )

        assert_no_forbidden(cap_res, "capture")
        assert_no_forbidden(dec_res, "decide")
        assert_no_forbidden(stat_res, "review_status")

    def test_no_token_in_database(self):
        job_id, worker_token, version = self._setup_job()
        valid = _valid_checks()
        cap_res = self.reviews.capture(job_id, self.reviewer_secret, version, ["solution.py"], valid)
        self.reviews.decide(
            job_id, self.reviewer_secret, version, ["solution.py"], valid, cap_res["fingerprint"], "accepted"
        )

        with self.store.connect() as db:
            review_rows = db.execute("SELECT * FROM reviews WHERE job_id=?", (job_id,)).fetchall()
            for r in review_rows:
                r_dict = dict(r)
                dumped = json.dumps(r_dict, default=str)
                self.assertNotIn(self.reviewer_secret, dumped)
                # The reviews table shouldn't even store the worker token
                self.assertNotIn(worker_token, dumped)


class TestDeterministicFingerprint(BaseReviewTestCase):
    """Verify deterministic fingerprinting with multiple files & check sorting."""

    def test_fingerprint_is_deterministic(self):
        job_id, _, version = self._setup_job(
            files={"a.txt": b"content_a", "b.txt": b"content_b"}
        )
        checks = _valid_checks()

        # Capture twice on exact same state
        cap1 = self.reviews.capture(job_id, self.reviewer_secret, version, ["a.txt", "b.txt"], checks)
        cap2 = self.reviews.capture(job_id, self.reviewer_secret, version, ["b.txt", "a.txt"], checks)

        self.assertEqual(cap1["fingerprint"], cap2["fingerprint"])

    def test_fingerprint_differs_on_content_change(self):
        job_id, _, version = self._setup_job(files={"a.txt": b"first"})
        cap1 = self.reviews.capture(job_id, self.reviewer_secret, version, ["a.txt"], _valid_checks())

        # Create second job with different content
        job_id_2, _, version_2 = self._setup_job(files={"a.txt": b"second"})
        cap2 = self.reviews.capture(job_id_2, self.reviewer_secret, version_2, ["a.txt"], _valid_checks())

        self.assertNotEqual(cap1["fingerprint"], cap2["fingerprint"])


if __name__ == "__main__":
    unittest.main()
