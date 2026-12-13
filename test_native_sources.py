"""Focused security and pagination checks for native conversation imports."""

from pathlib import Path
import json
import tempfile
import unittest
import uuid
from unittest.mock import patch

from board import Store
from native_sources import NativeSourceError, NativeSources
from native_sources import _secure_open
from prism_state import PrincipalStore


class NativeSourceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.workspace = root / "workspace"
        self.workspace.mkdir()
        self.other_workspace = root / "other"
        self.other_workspace.mkdir()
        self.profile = self.workspace / "profile"
        (self.profile / "sessions").mkdir(parents=True)
        self.claude_profile = self.workspace / "claude"
        (self.claude_profile / "projects" / "demo").mkdir(parents=True)
        self.store = Store(root / "state.sqlite", schema_version=2)
        self.project_id = str(uuid.uuid4())
        self.other_project_id = str(uuid.uuid4())
        with self.store.connect() as db:
            for project_id, workspace, owner in (
                (self.project_id, self.workspace, "owner-a"),
                (self.other_project_id, self.other_workspace, "owner-b"),
            ):
                db.execute(
                    "INSERT INTO prism_projects "
                    "(id,key,workspace,owner_session_id,generation,created_at) "
                    "VALUES(?,?,?,?,?,?)",
                    (project_id, project_id, str(workspace), owner, 1, 1.0),
                )
        principals = PrincipalStore(self.store)
        self.owner = principals.issue(
            "owner", project_id=self.project_id, generation=1, session_id="owner-a",
            allowed_actions=("source.attach", "source.read"),
        )["token"]
        self.other_owner = principals.issue(
            "owner", project_id=self.other_project_id, generation=1, session_id="owner-b",
            allowed_actions=("source.attach", "source.read"),
        )["token"]
        self.worker = principals.issue(
            "worker", project_id=self.project_id, generation=1, session_id="worker-a",
            allowed_actions=("source.attach", "source.read"),
        )["token"]
        self.operator = principals.issue("operator", allowed_actions=("*",))["token"]
        self.routes = [
            {"id": "codex-main", "provider": "codex", "profile": str(self.profile)},
            {"id": "claude-main", "provider": "claude", "profile": str(self.claude_profile)},
        ]
        self.sources = NativeSources(self.store, self.routes)

    @staticmethod
    def _write_codex(profile: Path, session_id: str, text: str = "") -> Path:
        path = profile / "sessions" / f"rollout-{session_id}.jsonl"
        rows = [{"type": "thread.started", "thread_id": session_id},
                {"type": "message", "text": text, "api_key": "secret-token"}]
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        return path

    def test_codex_exact_id_idempotent_pagination_and_redaction(self):
        session_id = str(uuid.uuid4())
        path = self._write_codex(self.profile, session_id, "hello " + "x" * 200)
        before = path.read_bytes()
        source = self.sources.attach(
            self.project_id, f"codex://threads/{session_id}", "codex-main", self.owner,
        )
        replay = self.sources.attach(self.project_id, session_id, "codex-main", self.owner)
        self.assertEqual(source["id"], replay["id"])
        self.assertEqual(source["location"], f"codex://threads/{session_id}")
        self.assertNotIn(str(self.profile), repr(source))
        self.assertNotIn("profile", source)
        self.assertEqual(path.read_bytes(), before)

        chunks = []
        cursor = 0
        while True:
            page = self.sources.read(self.project_id, source["id"], self.owner,
                                     cursor=cursor, limit=64)
            chunks.append(page["text"])
            if page["next_cursor"] is None:
                self.assertFalse(page["truncated"])
                break
            self.assertTrue(page["truncated"])
            cursor = page["next_cursor"]
        self.assertIn("hello", "".join(chunks))
        joined = "".join(chunks)
        self.assertIn("[REDACTED]", joined)
        self.assertNotIn("secret-token", joined)
        self.assertEqual(path.read_bytes(), before)

    def test_attach_accepts_verified_append_during_snapshot_read(self):
        session_id = str(uuid.uuid4())
        path = self._write_codex(self.profile, session_id, 'initial')
        baseline = path.read_bytes()
        appended = json.dumps({'type': 'response_item', 'payload': {
            'type': 'message', 'role': 'assistant',
            'content': [{'type': 'output_text', 'text': 'later'}]}}).encode() + b'\n'
        did_append = False
        def growing_open(value, *, allow_growth=False):
            nonlocal did_append
            stream, info = _secure_open(value, allow_growth=allow_growth)
            if not did_append:
                did_append = True
                with path.open('ab') as writer:
                    writer.write(appended)
            return stream, info
        with patch('native_sources._secure_open', side_effect=growing_open):
            source = self.sources.attach(self.project_id, session_id, 'codex-main', self.owner)
        self.assertEqual(source['availability'], 'available')
        self.assertEqual(source['summary']['size'], len(baseline))
        self.assertEqual(path.read_bytes(), baseline + appended)

    def test_uri_resolves_across_profiles_without_guessing_on_duplicates(self):
        session_id = str(uuid.uuid4())
        second = self.other_workspace / 'profile'
        (second / 'sessions').mkdir(parents=True)
        self._write_codex(second, session_id, 'original context')
        sources = NativeSources(self.store, [*self.routes,
            {'id': 'codex-desktop', 'provider': 'codex', 'profile': str(second)}])
        uri = 'codex://threads/' + session_id
        self.assertEqual(sources.resolve_route(uri), 'codex-desktop')
        self._write_codex(self.profile, session_id, 'duplicate')
        with self.assertRaisesRegex(NativeSourceError, 'multiple profiles'):
            sources.resolve_route(uri)
        self.assertEqual(sources.resolve_route(uri, 'codex-desktop'), 'codex-desktop')

    def test_native_session_meta_owns_identity_and_workspace_not_tool_payload(self):
        profile = self.other_workspace / 'outside-profile'
        (profile / 'sessions').mkdir(parents=True)
        sid = str(uuid.uuid4())
        path = profile / 'sessions' / ('rollout-' + sid + '.jsonl')
        path.write_text(json.dumps({'type': 'session_meta', 'payload': {'id': sid, 'cwd': str(self.workspace)}}) + '\n')
        sources = NativeSources(self.store, [{'id': 'desktop', 'provider': 'codex', 'profile': str(profile)}])
        result = sources.attach(self.project_id, sid, 'desktop', self.owner)
        self.assertEqual(result['availability'], 'available')
        path.write_text(json.dumps({'type': 'session_meta', 'payload': {'id': str(uuid.uuid4()), 'cwd': str(self.workspace)}}) + '\n' +
                        json.dumps({'type': 'response_item', 'payload': {'arguments': {'thread_id': sid}}}) + '\n')
        denied = sources.attach(self.project_id, sid, 'desktop', self.operator)
        self.assertEqual(denied['availability'], 'denied')

    def test_claude_wrong_profile_and_duplicate_are_unavailable(self):
        session_id = str(uuid.uuid4())
        path = self.claude_profile / "projects" / "demo" / f"{session_id}.jsonl"
        path.write_text(json.dumps({"type": "system", "sessionId": session_id}) + "\n", encoding="utf-8")
        wrong = NativeSources(self.store, [{
            "id": "wrong", "provider": "claude", "profile": str(self.other_workspace),
        }])
        wrong_id = str(uuid.uuid4())
        missing = wrong.attach(self.project_id, wrong_id, "wrong", self.operator)
        self.assertEqual(missing["availability"], "missing")

        source = self.sources.attach(
            self.project_id, f"claude://sessions/{session_id}", "claude-main", self.owner,
        )
        self.assertEqual(source["availability"], "available")
        duplicate = self.claude_profile / "projects" / "other" / f"{session_id}.jsonl"
        duplicate.parent.mkdir()
        duplicate.write_text(json.dumps({"session_id": session_id}) + "\n", encoding="utf-8")
        ambiguous = self.sources.metadata(self.project_id, source["id"], self.owner)
        self.assertEqual(ambiguous["availability"], "denied")

    def test_symlink_hardlink_and_worker_rejected(self):
        session_id = str(uuid.uuid4())
        real = self._write_codex(self.profile, session_id)
        symlink_id = str(uuid.uuid4())
        symlink = self.profile / "sessions" / f"rollout-{symlink_id}.jsonl"
        symlink.symlink_to(real)
        with self.assertRaises(NativeSourceError):
            self.sources.attach(self.project_id, symlink_id, "codex-main", self.operator)

        hardlink_id = str(uuid.uuid4())
        hardlink = self.profile / "sessions" / f"rollout-{hardlink_id}.jsonl"
        hardlink.hardlink_to(real)
        with self.assertRaises(NativeSourceError):
            self.sources.attach(self.project_id, hardlink_id, "codex-main", self.operator)
        with self.assertRaises(NativeSourceError):
            self.sources.attach(self.project_id, session_id, "codex-main", self.worker)

    def test_project_isolation_and_stale_source(self):
        session_id = str(uuid.uuid4())
        path = self._write_codex(self.profile, session_id)
        source = self.sources.attach(self.project_id, session_id, "codex-main", self.owner)
        with self.assertRaises(NativeSourceError):
            self.sources.metadata(self.other_project_id, source["id"], self.other_owner)
        path.write_text(json.dumps({"type": "thread.started", "thread_id": session_id}) + "\n" +
                        json.dumps({"text": "changed"}) + "\n", encoding="utf-8")
        with self.assertRaises(NativeSourceError):
            self.sources.read(self.project_id, source["id"], self.owner)
        stale = self.sources.metadata(self.project_id, source["id"], self.owner)
        self.assertEqual(stale["availability"], "stale")

    def test_agi_uses_injected_locator_without_model_process(self):
        session_id = str(uuid.uuid4())
        path = self.workspace / "bridge.jsonl"
        path.write_text(json.dumps({"run_id": session_id, "text": "bridge"}) + "\n", encoding="utf-8")
        calls = []

        def locator(route, selected):
            calls.append((route["id"], selected))
            return {"path": str(path), "run_id": selected}

        agy = NativeSources(self.store, [{"id": "agy", "provider": "antigravity", "profile": "bridge"}],
                            transcript_locator=locator)
        source = agy.attach(self.project_id, f"antigravity://conversations/{session_id}", "agy", self.owner)
        self.assertEqual(source["availability"], "available")
        self.assertEqual(calls, [("agy", session_id)])
        self.assertIn("bridge", agy.read(self.project_id, source["id"], self.owner)["text"])


if __name__ == "__main__":
    unittest.main()
