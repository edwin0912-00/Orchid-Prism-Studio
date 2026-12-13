"""Focused v1/v2 session-versus-attempt migration checks."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from attempts import Attempts
from board import Store
from native_runtime import NativeSessionStore


class NativeSessionMigrationTests(unittest.TestCase):
    def _store(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "state.sqlite"
        return directory, Store(path, schema_version=2)

    def _attempt(self, store: Store, attempts: Attempts, suffix: str):
        job = store.submit(f"request-{suffix}", "read-only fixture", str(Path(store.path).parent))
        token = store.claim(job, "owner")
        return job, token, attempts.prepare(job, token, f"attempt-{suffix}", "hash", "codex", "codex-configured")

    def _handle(self, workspace: str, thread: str = "thread-shared", turn: str = "turn-repeated"):
        return {
            "runtime": "codex", "profile": "profile", "workspace": str(Path(workspace).resolve()),
            "native_session_id": thread, "thread_id": thread, "turn_id": turn,
            "requested_model": "example-codex-model-a", "effort": "medium",
        }

    def test_v2_keeps_attempt_history_and_allows_sequential_same_session_turn(self):
        directory, store = self._store()
        attempts = Attempts(store)
        sessions = NativeSessionStore(store)
        handle = self._handle(directory.name)
        session = sessions.bind(handle)
        job1, token1, first = self._attempt(store, attempts, "one")
        sessions.lease(session["id"], first["id"])
        attempts.acknowledge(first["id"], token1, native_handle=handle)
        attempts.observe(first["id"], token1, "failed")

        job2, token2, second = self._attempt(store, attempts, "two")
        sessions.lease(session["id"], second["id"])
        bound = attempts.acknowledge(second["id"], token2, native_handle=handle)
        self.assertEqual(bound["session_ref"], session["id"])
        self.assertEqual(bound["native_id"], "turn-repeated")
        with store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM attempts").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM native_sessions").fetchone()[0], 1)

    def test_existing_native_session_cannot_cross_workspace(self):
        directory, store = self._store()
        attempts = Attempts(store)
        _, token, first = self._attempt(store, attempts, 'first')
        handle = self._handle(directory.name)
        attempts.acknowledge(first['id'], token, native_handle=handle)
        attempts.observe(first['id'], token, 'failed')
        other = Path(directory.name).resolve() / 'other'
        other.mkdir()
        job = store.submit('other', 'other workspace', str(other))
        owner = store.claim(job, 'owner')
        second = attempts.prepare(job, owner, 'other-attempt', 'hash', 'codex', 'codex-configured')
        with self.assertRaisesRegex(ValueError, 'scope mismatch'):
            attempts.acknowledge(second['id'], owner, native_handle={**handle, 'workspace': str(other), 'turn_id': 'next'})
        self.assertIsNone(attempts.get(second['id'])['native_id'])

    def test_concurrent_lease_same_session_is_rejected_and_timeout_keeps_lease(self):
        directory, store = self._store()
        attempts = Attempts(store)
        sessions = NativeSessionStore(store)
        session = sessions.bind(self._handle(directory.name))
        _, token1, first = self._attempt(store, attempts, "one")
        _, _, second = self._attempt(store, attempts, "two")
        sessions.lease(session["id"], first["id"])
        with self.assertRaises(ValueError):
            sessions.lease(session["id"], second["id"])
        attempts.observe(first["id"], token1, "needs_reconcile")
        self.assertEqual(sessions.get(session["id"])["active_attempt_id"], first["id"])
        with self.assertRaises(ValueError):
            sessions.release(session["id"], first["id"])
        attempts.observe(first["id"], token1, "failed")
        self.assertIsNone(sessions.get(session["id"])["active_attempt_id"])

    def test_v1_attempts_keep_legacy_native_id_uniqueness(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = Store(Path(directory.name) / "legacy.sqlite")
        attempts = Attempts(store)
        job = store.submit("legacy-request", "fixture", directory.name)
        token = store.claim(job, "owner")
        prepared = attempts.prepare(job, token, "legacy-attempt", "hash", "codex", "route")
        bound = attempts.acknowledge(prepared["id"], token, "legacy-native")
        self.assertEqual(bound["native_id"], "legacy-native")
        with store.connect() as db:
            self.assertNotIn("session_ref", {row[1] for row in db.execute("PRAGMA table_info(attempts)")})


if __name__ == "__main__":
    unittest.main()
