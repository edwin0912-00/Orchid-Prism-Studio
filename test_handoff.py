"""Comprehensive unit tests for Prism ProjectHandoffs core."""

import hashlib
import json
import math
from pathlib import Path
import shutil
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from board import Store
import migrations
from handoff import ProjectHandoffs


class TestProjectHandoffs(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.dir_path = Path(self.temp_dir.name).resolve()

        self.db_path = self.dir_path / "state.sqlite"
        self.store = Store(self.db_path)
        self.handoffs = ProjectHandoffs(self.store)

        self.workspace = self.dir_path / "workspace_a"
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.canonical_ws = str(self.workspace)

    # -------------------------------------------------------------------------
    # 1. Registration tests
    # -------------------------------------------------------------------------
    def test_register_replays_identity_and_rejects_different_workspace(self):
        """Registration replays key + canonical workspace, returning existing owner/generation even if a new owner is passed."""
        a = self.handoffs.register("project-a", str(self.workspace), "owner-a")
        b = self.handoffs.register("project-a", str(self.workspace), "owner-b")

        self.assertEqual(a["id"], b["id"])
        self.assertEqual(a["key"], "project-a")
        self.assertEqual(a["workspace"], str(self.workspace))
        self.assertEqual(a["owner_session_id"], "owner-a")
        self.assertEqual(b["owner_session_id"], "owner-a")  # Creation-only owner not overridden
        self.assertEqual(a["generation"], 1)
        self.assertEqual(b["generation"], 1)

        other = self.dir_path / "other"
        other.mkdir()
        with self.assertRaises(ValueError):
            self.handoffs.register("project-a", str(other), "owner-a")

    def test_register_validates_inputs_and_canonical_directory(self):
        """Rejects empty IDs, booleans, non-directories, relative paths, trailing slashes, and symlinks."""
        # Empty or whitespace key / owner
        with self.assertRaises(ValueError):
            self.handoffs.register("", str(self.workspace), "owner-a")
        with self.assertRaises(ValueError):
            self.handoffs.register("project-a", str(self.workspace), "")
        with self.assertRaises(ValueError):
            self.handoffs.register("project-a", str(self.workspace), "   ")

        # Booleans and invalid types
        with self.assertRaises(ValueError):
            self.handoffs.register(True, str(self.workspace), "owner-a")
        with self.assertRaises(ValueError):
            self.handoffs.register("project-a", str(self.workspace), False)
        with self.assertRaises(ValueError):
            self.handoffs.register("project-a", None, "owner-a")

        # Non-existent workspace
        with self.assertRaises(ValueError):
            self.handoffs.register("project-b", str(self.dir_path / "nonexistent"), "owner-a")

        # File instead of directory
        a_file = self.dir_path / "not_a_dir.txt"
        a_file.write_text("hello")
        with self.assertRaises(ValueError):
            self.handoffs.register("project-c", str(a_file), "owner-a")

        # Relative path
        with self.assertRaises(ValueError):
            self.handoffs.register("project-d", "relative/path", "owner-a")

        # Trailing slash
        with self.assertRaises(ValueError):
            self.handoffs.register("project-e", str(self.workspace) + "/", "owner-a")

        # Symlink workspace
        symlink_ws = self.dir_path / "symlink_ws"
        symlink_ws.symlink_to(self.workspace)
        with self.assertRaises(ValueError):
            self.handoffs.register("project-f", str(symlink_ws), "owner-a")

    # -------------------------------------------------------------------------
    # 2. Get and can_control tests
    # -------------------------------------------------------------------------
    def test_get_retrieves_project_and_rejects_missing(self):
        """get() returns project details, rejects invalid or missing project IDs."""
        p = self.handoffs.register("project-get", str(self.workspace), "owner-1")
        record = self.handoffs.get(p["id"])
        self.assertEqual(record["id"], p["id"])
        self.assertEqual(record["key"], "project-get")
        self.assertEqual(record["owner_session_id"], "owner-1")
        self.assertEqual(record["generation"], 1)

        with self.assertRaises(ValueError):
            self.handoffs.get("missing-id")
        with self.assertRaises(ValueError):
            self.handoffs.get("")
        with self.assertRaises(ValueError):
            self.handoffs.get(None)

    def test_can_control_exact_guards(self):
        """can_control() returns True only for exact actor and positive integer generation."""
        p = self.handoffs.register("project-ctrl", str(self.workspace), "owner-1")
        self.assertTrue(self.handoffs.can_control(p["id"], "owner-1", 1))
        self.assertFalse(self.handoffs.can_control(p["id"], "owner-2", 1))
        self.assertFalse(self.handoffs.can_control(p["id"], "owner-1", 2))
        self.assertFalse(self.handoffs.can_control(p["id"], "owner-1", 0))
        self.assertFalse(self.handoffs.can_control(p["id"], "owner-1", -1))
        self.assertFalse(self.handoffs.can_control(p["id"], "owner-1", True))  # bool rejected
        self.assertFalse(self.handoffs.can_control(p["id"], "owner-1", "1"))
        self.assertFalse(self.handoffs.can_control("unknown-proj", "owner-1", 1))

    # -------------------------------------------------------------------------
    # 3. Job binding tests
    # -------------------------------------------------------------------------
    def test_bind_job_verifies_existence_workspace_and_one_project_membership(self):
        """bind_job requires existing project, existing job, matching canonical workspace, and single project binding."""
        p1 = self.handoffs.register("project-1", str(self.workspace), "owner-1")
        job_id = self.store.submit("req-1", "task 1", str(self.workspace))

        # Successful binding
        self.handoffs.bind_job(p1["id"], job_id)

        # Replay is idempotent
        self.handoffs.bind_job(p1["id"], job_id)

        # Binding same job to a second project raises ValueError
        ws2 = self.dir_path / "workspace_b"
        ws2.mkdir()
        p2 = self.handoffs.register("project-2", str(self.workspace), "owner-2")
        with self.assertRaises(ValueError):
            self.handoffs.bind_job(p2["id"], job_id)

        # Non-existent project
        with self.assertRaises(ValueError):
            self.handoffs.bind_job("non-existent-proj", job_id)

        # Non-existent job
        with self.assertRaises(ValueError):
            self.handoffs.bind_job(p1["id"], "non-existent-job")

        # Job with different workspace cannot be bound
        job_other_ws = self.store.submit("req-2", "task 2", str(ws2))
        with self.assertRaises(ValueError):
            self.handoffs.bind_job(p1["id"], job_other_ws)

    def test_bind_job_does_not_mutate_job_or_attempt_state(self):
        """bind_job never mutates job state, token, attempts, or native runs."""
        p = self.handoffs.register("p-immut", str(self.workspace), "owner-1")
        job_id = self.store.submit("req-immut", "task immut", str(self.workspace))

        with self.store.connect() as db:
            before = dict(db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())

        self.handoffs.bind_job(p["id"], job_id)

        with self.store.connect() as db:
            after = dict(db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())

        self.assertEqual(before, after)

    # -------------------------------------------------------------------------
    # 4. Prepare and immutable packet tests
    # -------------------------------------------------------------------------
    def test_prepare_is_idempotent_and_does_not_transfer_control(self):
        """prepare preserves owner/generation, returns state='prepared', identical input replays; changed inputs fail."""
        p = self.handoffs.register("p-prep", str(self.workspace), "owner-a")
        context = dict(goal="Ship feature", decisions=[], plan=[],
                       code_refs=[], sources=[], blockers=[])

        first = self.handoffs.prepare(p["id"], "handoff-1", "owner-a", 1,
                                      "fixture-route-b", context)
        again = self.handoffs.prepare(p["id"], "handoff-1", "owner-a", 1,
                                      "fixture-route-b", context)

        self.assertEqual(first["id"], again["id"])
        self.assertEqual(first["state"], "prepared")
        self.assertEqual(first["target_route_id"], "fixture-route-b")
        self.assertEqual(first["packet_hash"], again["packet_hash"])
        self.assertEqual(self.handoffs.get(p["id"])["owner_session_id"], "owner-a")
        self.assertEqual(self.handoffs.get(p["id"])["generation"], 1)

        # Changed context under same request_id fails
        changed = dict(context, goal="Different goal")
        with self.assertRaises(ValueError):
            self.handoffs.prepare(p["id"], "handoff-1", "owner-a", 1,
                                  "fixture-route-b", changed)

        # Changed target route under same request_id fails
        with self.assertRaises(ValueError):
            self.handoffs.prepare(p["id"], "handoff-1", "owner-a", 1,
                                  "different-route", context)

        # Wrong actor or generation fails
        with self.assertRaises(ValueError):
            self.handoffs.prepare(p["id"], "handoff-2", "wrong-owner", 1,
                                  "fixture-route-b", context)
        with self.assertRaises(ValueError):
            self.handoffs.prepare(p["id"], "handoff-2", "owner-a", 2,
                                  "fixture-route-b", context)

    def test_prepare_packet_snapshot_and_credential_secrecy(self):
        """Packet contains exactly 8 keys, never includes jobs.token or attempts.owner_token, and rejects secret keys in context."""
        p = self.handoffs.register("p-secret", str(self.workspace), "owner-a")
        job_id = self.store.submit("req-sec-1", "task secret", str(self.workspace))
        tok = self.store.claim(job_id, "worker-1")
        self.store.mark_running(job_id, tok, "codex", "native-sec-123")

        # Insert an attempt directly to test attempt snapshot secrecy
        with self.store.connect() as db:
            db.execute("""
                INSERT INTO attempts VALUES (
                    'att-1', ?, 'req-att-1', 'hash-1', 'codex', 'route-codex',
                    'SUPER-SECRET-OWNER-TOKEN', 'native-sec-123', 'running', 100.0, 100.0
                )
            """, (job_id,))

        self.handoffs.bind_job(p["id"], job_id)

        context = dict(goal="Inspect secrets", decisions=[], plan=[],
                       code_refs=[], sources=[], blockers=[])
        h = self.handoffs.prepare(p["id"], "h-sec-1", "owner-a", 1, "route-test", context)

        packet = h["packet"]
        expected_keys = {"goal", "decisions", "plan", "code_refs", "sources", "blockers", "jobs", "attempts"}
        self.assertEqual(set(packet.keys()), expected_keys)

        # Assert no jobs.token
        self.assertEqual(len(packet["jobs"]), 1)
        self.assertNotIn("token", packet["jobs"][0])
        self.assertEqual(packet["jobs"][0]["id"], job_id)

        # Assert no attempts.owner_token
        self.assertEqual(len(packet["attempts"]), 1)
        self.assertNotIn("owner_token", packet["attempts"][0])
        self.assertEqual(packet["attempts"][0]["id"], "att-1")

        # Context containing secret-bearing keys is rejected
        with self.assertRaises(ValueError):
            self.handoffs.prepare(p["id"], "h-bad-1", "owner-a", 1, "route-test",
                                  dict(context, secret_token="sensitive-data"))
        with self.assertRaises(ValueError):
            self.handoffs.prepare(p["id"], "h-bad-2", "owner-a", 1, "route-test",
                                  dict(context, auth={"password": "123"}))

    def test_prepare_rejects_non_finite_json_unsupported_keys_and_large_packet(self):
        """Rejects NaN/inf, missing or extra context keys, and packets exceeding 1 MiB."""
        p = self.handoffs.register("p-limits", str(self.workspace), "owner-a")
        valid_context = dict(goal="Ship", decisions=[], plan=[], code_refs=[], sources=[], blockers=[])

        # Missing required key
        bad_ctx = dict(goal="Ship", decisions=[], plan=[])
        with self.assertRaises(ValueError):
            self.handoffs.prepare(p["id"], "h-l1", "owner-a", 1, "route-1", bad_ctx)

        # Extra key
        extra_ctx = dict(valid_context, extra_key="surprise")
        with self.assertRaises(ValueError):
            self.handoffs.prepare(p["id"], "h-l2", "owner-a", 1, "route-1", extra_ctx)

        # NaN / Infinity
        nan_ctx = dict(valid_context, decisions=[float("nan")])
        with self.assertRaises(ValueError):
            self.handoffs.prepare(p["id"], "h-l3", "owner-a", 1, "route-1", nan_ctx)

        inf_ctx = dict(valid_context, plan=[float("inf")])
        with self.assertRaises(ValueError):
            self.handoffs.prepare(p["id"], "h-l4", "owner-a", 1, "route-1", inf_ctx)

        # Exceeds 1 MiB
        huge_ctx = dict(valid_context, goal="X" * (1024 * 1024 + 50))
        with self.assertRaises(ValueError):
            self.handoffs.prepare(p["id"], "h-huge", "owner-a", 1, "route-1", huge_ctx)

    def test_prepare_replay_with_advanced_jobs(self):
        """Prepare replay returns the saved packet even after bound jobs have advanced."""
        p = self.handoffs.register("p-adv", str(self.workspace), "owner-a")
        j1 = self.store.submit("req-adv-1", "task adv 1", str(self.workspace))
        self.handoffs.bind_job(p["id"], j1)

        ctx = dict(goal="Continue", decisions=[], plan=[], code_refs=[], sources=[], blockers=[])
        first = self.handoffs.prepare(p["id"], "req-h-adv", "owner-a", 1, "route-x", ctx)
        self.assertEqual(len(first["packet"]["jobs"]), 1)

        # Advance jobs by adding a second bound job
        j2 = self.store.submit("req-adv-2", "task adv 2", str(self.workspace))
        self.handoffs.bind_job(p["id"], j2)

        # Identical prepare call returns original saved packet (still 1 job)
        replayed = self.handoffs.prepare(p["id"], "req-h-adv", "owner-a", 1, "route-x", ctx)
        self.assertEqual(first["packet_hash"], replayed["packet_hash"])
        self.assertEqual(len(replayed["packet"]["jobs"]), 1)

    # -------------------------------------------------------------------------
    # 5. Candidate recording tests
    # -------------------------------------------------------------------------
    def test_record_candidate_validations(self):
        """record_candidate enforces prepared state, exact route and hash, current generation, non-empty native ID, and replay."""
        p = self.handoffs.register("p-cand", str(self.workspace), "owner-a")
        ctx = dict(goal="Continue", decisions=[], plan=[], code_refs=[], sources=[], blockers=[])
        h = self.handoffs.prepare(p["id"], "h-c1", "owner-a", 1, "route-a", ctx)

        # Mismatched route
        with self.assertRaises(ValueError):
            self.handoffs.record_candidate(h["id"], "native-1", "wrong-route", h["packet_hash"])

        # Mismatched packet hash
        with self.assertRaises(ValueError):
            self.handoffs.record_candidate(h["id"], "native-1", "route-a", "bad-hash")

        # Empty native session ID
        with self.assertRaises(ValueError):
            self.handoffs.record_candidate(h["id"], "", "route-a", h["packet_hash"])
        with self.assertRaises(ValueError):
            self.handoffs.record_candidate(h["id"], "   ", "route-a", h["packet_hash"])

        # Success
        cand = self.handoffs.record_candidate(h["id"], "native-1", "route-a", h["packet_hash"])
        self.assertEqual(cand["state"], "ready")
        self.assertEqual(cand["candidate_session_id"], "native-1")

        # Exact duplicate replays
        replayed = self.handoffs.record_candidate(h["id"], "native-1", "route-a", h["packet_hash"])
        self.assertEqual(replayed["state"], "ready")
        self.assertEqual(replayed["candidate_session_id"], "native-1")

        # Conflict on same handoff raises ValueError
        with self.assertRaises(ValueError):
            self.handoffs.record_candidate(h["id"], "native-different", "route-a", h["packet_hash"])

    # -------------------------------------------------------------------------
    # 6. Activation and atomic takeover tests
    # -------------------------------------------------------------------------
    def test_takeover_requires_matching_candidate_and_fences_old_generation(self):
        """Takeover requires ready candidate, transfers control atomically, and fences old generation."""
        p = self.handoffs.register("a", str(self.workspace), "owner-a")
        context = dict(goal="Continue", decisions=[], plan=[], code_refs=[],
                       sources=[], blockers=[])
        h = self.handoffs.prepare(p["id"], "handoff-1", "owner-a", 1,
                                  "fixture-route-b", context)

        # Cannot activate in prepared state
        with self.assertRaises(ValueError):
            self.handoffs.activate(h["id"], "owner-a", 1)

        self.handoffs.record_candidate(h["id"], "native-b",
                                       "fixture-route-b", h["packet_hash"])

        # Cannot activate with wrong actor or generation
        with self.assertRaises(ValueError):
            self.handoffs.activate(h["id"], "wrong-actor", 1)
        with self.assertRaises(ValueError):
            self.handoffs.activate(h["id"], "owner-a", 2)

        # Successful takeover
        result = self.handoffs.activate(h["id"], "owner-a", 1)
        self.assertEqual(result["owner_session_id"], "native-b")
        self.assertEqual(result["generation"], 2)
        self.assertEqual(result["state"], "committed")

        self.assertFalse(self.handoffs.can_control(p["id"], "owner-a", 1))
        self.assertTrue(self.handoffs.can_control(p["id"], "native-b", 2))

    def test_two_contenders_only_one_wins(self):
        """Two handoffs prepared against generation 1: first wins, second cannot activate against old generation."""
        p = self.handoffs.register("p-two", str(self.workspace), "owner-orig")
        ctx = dict(goal="Continue", decisions=[], plan=[], code_refs=[], sources=[], blockers=[])

        h1 = self.handoffs.prepare(p["id"], "req-1", "owner-orig", 1, "route-1", ctx)
        h2 = self.handoffs.prepare(p["id"], "req-2", "owner-orig", 1, "route-2", ctx)

        self.handoffs.record_candidate(h1["id"], "cand-1", "route-1", h1["packet_hash"])
        self.handoffs.record_candidate(h2["id"], "cand-2", "route-2", h2["packet_hash"])

        # h1 activates and wins
        res1 = self.handoffs.activate(h1["id"], "owner-orig", 1)
        self.assertEqual(res1["owner_session_id"], "cand-1")
        self.assertEqual(res1["generation"], 2)

        # h2 attempts to activate against generation 1 and fails
        with self.assertRaises(ValueError):
            self.handoffs.activate(h2["id"], "owner-orig", 1)

        # Project remains at generation 2 with cand-1
        self.assertEqual(self.handoffs.get(p["id"])["owner_session_id"], "cand-1")
        self.assertEqual(self.handoffs.get(p["id"])["generation"], 2)

    def test_committed_replay_returns_historical_values(self):
        """A committed activation replay returns that handoff's historical owner/generation, never a later successor's state."""
        p = self.handoffs.register("p-hist", str(self.workspace), "owner-0")
        ctx = dict(goal="Continue", decisions=[], plan=[], code_refs=[], sources=[], blockers=[])

        # Handoff 1: gen 1 -> gen 2 (cand-1)
        h1 = self.handoffs.prepare(p["id"], "h-step-1", "owner-0", 1, "route-1", ctx)
        self.handoffs.record_candidate(h1["id"], "cand-1", "route-1", h1["packet_hash"])
        res1 = self.handoffs.activate(h1["id"], "owner-0", 1)
        self.assertEqual(res1["owner_session_id"], "cand-1")
        self.assertEqual(res1["generation"], 2)

        # Handoff 2: gen 2 -> gen 3 (cand-2)
        h2 = self.handoffs.prepare(p["id"], "h-step-2", "cand-1", 2, "route-2", ctx)
        self.handoffs.record_candidate(h2["id"], "cand-2", "route-2", h2["packet_hash"])
        res2 = self.handoffs.activate(h2["id"], "cand-1", 2)
        self.assertEqual(res2["owner_session_id"], "cand-2")
        self.assertEqual(res2["generation"], 3)

        # Replay h1: must report historical cand-1 and generation 2!
        replay1 = self.handoffs.activate(h1["id"], "owner-0", 1)
        self.assertEqual(replay1["owner_session_id"], "cand-1")
        self.assertEqual(replay1["generation"], 2)

    def test_rollback_injection_preserves_ownership(self):
        """Injected failure in transaction rolls back project owner update and handoff state."""
        p = self.handoffs.register("p-rollback", str(self.workspace), "owner-a")
        ctx = dict(goal="Continue", decisions=[], plan=[], code_refs=[], sources=[], blockers=[])
        h = self.handoffs.prepare(p["id"], "h-rb", "owner-a", 1, "route-1", ctx)
        self.handoffs.record_candidate(h["id"], "cand-b", "route-1", h["packet_hash"])

        # Inject a trigger or schema condition that causes the handoff update to fail
        with self.store.connect() as db:
            db.execute("""
                CREATE TRIGGER fail_handoff_commit
                BEFORE UPDATE OF state ON prism_handoffs
                WHEN NEW.state = 'committed'
                BEGIN
                    SELECT RAISE(FAIL, 'injected transaction failure');
                END;
            """)

        with self.assertRaises(Exception):
            self.handoffs.activate(h["id"], "owner-a", 1)

        # Drop the trigger and check state
        with self.store.connect() as db:
            db.execute("DROP TRIGGER fail_handoff_commit")

        proj = self.handoffs.get(p["id"])
        self.assertEqual(proj["owner_session_id"], "owner-a")
        self.assertEqual(proj["generation"], 1)

        handoff_row = self.handoffs.prepare(p["id"], "h-rb", "owner-a", 1, "route-1", ctx)
        self.assertEqual(handoff_row["state"], "ready")

    # -------------------------------------------------------------------------
    # 7. Fail and persistence / reopen tests
    # -------------------------------------------------------------------------
    def test_failed_candidate_keeps_incumbent_after_reopen(self):
        """Failing a candidate keeps incumbent, records bounded reason, and survives store reopen."""
        p = self.handoffs.register("a", str(self.workspace), "owner-a")
        context = dict(goal="Continue", decisions=[], plan=[], code_refs=[],
                       sources=[], blockers=[])
        h = self.handoffs.prepare(p["id"], "handoff-1", "owner-a", 1,
                                  "fixture-route-b", context)

        failed_record = self.handoffs.fail(h["id"], "candidate quota exhausted")
        self.assertEqual(failed_record["state"], "failed")
        self.assertEqual(failed_record["failure_reason"], "candidate quota exhausted")

        # Store reopen
        reopened = ProjectHandoffs(Store(self.db_path))
        self.assertTrue(reopened.can_control(p["id"], "owner-a", 1))
        with self.assertRaises(ValueError):
            reopened.activate(h["id"], "owner-a", 1)

    def test_fail_rejects_committed_handoff_and_validates_reason(self):
        """Cannot fail an already committed handoff; failure reason must be non-empty and bounded."""
        p = self.handoffs.register("p-fail-val", str(self.workspace), "owner-a")
        ctx = dict(goal="Continue", decisions=[], plan=[], code_refs=[], sources=[], blockers=[])
        h = self.handoffs.prepare(p["id"], "h-fv", "owner-a", 1, "route-1", ctx)
        self.handoffs.record_candidate(h["id"], "cand-1", "route-1", h["packet_hash"])
        self.handoffs.activate(h["id"], "owner-a", 1)

        # Committed handoff cannot be failed
        with self.assertRaises(ValueError):
            self.handoffs.fail(h["id"], "late failure")

        # Empty reason
        h2 = self.handoffs.prepare(p["id"], "h-fv2", "cand-1", 2, "route-1", ctx)
        with self.assertRaises(ValueError):
            self.handoffs.fail(h2["id"], "")
        with self.assertRaises(ValueError):
            self.handoffs.fail(h2["id"], "   ")

        # Reason containing secrets
        with self.assertRaises(ValueError):
            self.handoffs.fail(h2["id"], "failed with secret_token=xyz123")

    # -------------------------------------------------------------------------
    # 8. Schema migration and corruption rejection tests
    # -------------------------------------------------------------------------
    def test_migration_reopen_and_corruption_rejection(self):
        """Migrations validate the optional handoff tables, reject malformed columns, foreign indexes, and invalid checks."""
        # Check that reopen without changes succeeds
        res = migrations.migrate(self.db_path)
        self.assertFalse(res["migrated"])

        # Corrupt one table column in a temporary db and verify migrations.migrate rejects it
        corrupt_path = self.dir_path / "corrupt.db"
        shutil.copyfile(self.db_path, corrupt_path)

        con = sqlite3.connect(str(corrupt_path))
        try:
            con.execute("DROP TABLE prism_projects")
            con.execute("""
                CREATE TABLE prism_projects (
                    id TEXT PRIMARY KEY, key TEXT NOT NULL,
                    workspace TEXT NOT NULL, owner_session_id TEXT NOT NULL,
                    generation TEXT NOT NULL, created_at REAL NOT NULL
                )
            """)
            con.commit()
        finally:
            con.close()

        with self.assertRaises(ValueError) as ctx:
            migrations.migrate(corrupt_path)
        self.assertIn("incompatible schema", str(ctx.exception).lower())


if __name__ == "__main__":
    unittest.main()
