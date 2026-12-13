"""Context provenance and continuation packet checks."""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from board import Store
from prism_context import ContextStore
from prism_controller import PrismController
from native_sources import NativeSources
from prism_state import PrincipalStore
import json
import uuid


class ContextCompletionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name).resolve()
        self.workspace = root / "workspace"
        self.workspace.mkdir()
        self.state = root / "state"
        self.store = Store(root / "state.sqlite", schema_version=2)
        self.controller = PrismController(self.store, state_dir=self.state)
        self.project = self.controller.create_project("Context", self.workspace, "continue")

    def test_cross_host_packet_preserves_sources_without_copying_agents(self):
        history = self.workspace / "conversation.json"
        history.write_text('{"messages":["<script>text</script>"]}', encoding="utf-8")
        first = self.controller.attach_project(self.project["id"],
                                               [{"path": "conversation.json", "kind": "conversation"}])
        second = self.controller.attach_project(self.project["id"],
                                                [{"path": "conversation.json", "kind": "conversation"}])
        self.assertEqual(first["sources"][0]["id"], second["sources"][0]["id"])
        packet = ContextStore(self.store).packet(self.project["id"])
        self.assertEqual(packet["sources"][0]["sha256"], first["sources"][0]["sha256"])
        self.assertNotIn("messages", packet)
        self.assertNotIn("token", repr(packet))

    def test_missing_original_history_is_retained_as_unavailable_reference(self):
        missing = self.controller.attach_project(self.project["id"],
                                                 [{"path": "old-chat.log", "kind": "conversation"}])
        self.assertEqual(missing["sources"][0]["availability"], "missing")
        context = self.controller.context.get(self.project["id"])
        self.assertEqual(context["sources"][0]["availability"], "missing")
        self.assertIn("original_location", context["sources"][0])

    def test_source_import_cannot_read_backend_state_credentials_or_another_project(self):
        root = Path(self.tmp.name).resolve()
        backend_secret = root / "state" / "credentials.json"
        backend_secret.parent.mkdir(exist_ok=True)
        backend_secret.write_text('{"secret":"private"}', encoding="utf-8")
        other = root / "other"
        other.mkdir()
        (other / "notes.txt").write_text("other project", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.controller.context.attach(self.project["id"], str(backend_secret), "document")
        with self.assertRaises(ValueError):
            self.controller.context.attach(self.project["id"], str(other / "notes.txt"), "document")
        with self.assertRaises(ValueError):
            self.controller.context.attach(self.project["id"], ".env", "document")

    def test_refresh_never_opens_sources_outside_current_roots(self):
        outside = self.workspace.parent / 'external.txt'
        context = self.controller.context
        context.attach(self.project['id'], str(outside), 'document')
        outside.write_text('appeared after import')
        with patch('prism_context._sha256_file', side_effect=AssertionError('outside file opened')):
            self.assertEqual(context.get(self.project['id'])['sources'][0]['availability'], 'missing')
        # Legacy or previously approved roots must also be checked on refresh.
        with self.store.connect() as db:
            db.execute("UPDATE prism_context_sources SET availability='available' WHERE project_id=?",
                       (self.project['id'],))
        with patch('prism_context._sha256_file', side_effect=AssertionError('old root opened')):
            self.assertEqual(context.get(self.project['id'])['sources'][0]['availability'], 'missing')

    def test_controller_native_source_attach_and_read_stays_out_of_filesystem_hashing(self):
        profile = self.workspace / "profile"
        sessions = profile / "sessions"
        sessions.mkdir(parents=True)
        session_id = str(uuid.uuid4())
        history = sessions / f"rollout-{session_id}.jsonl"
        history.write_text(json.dumps({"thread_id": session_id, "text": "native"}) + "\n", encoding="utf-8")
        sources = NativeSources(self.store, [{"id": "codex-main", "provider": "codex", "profile": str(profile)}])
        controller = PrismController(self.store, state_dir=Path(self.tmp.name).resolve() / "native-state",
                                     native_sources=sources)
        project = controller.create_project("Native", self.workspace)
        owner = PrincipalStore(self.store).issue(
            "owner", project_id=project["id"], generation=1, session_id=project["owner_session_id"],
            allowed_actions=("project.read", "project.events", "source.attach"))
        snap = controller.project_snapshot(project["id"], owner["token"])
        request = {"request_id": "native-source", "ref": {"product_id": "prism", "object_type": "project", "object_id": project["id"]},
                   "action_id": "source.attach", "params": {"path": f"codex://threads/{session_id}", "kind": "conversation"},
                   "expected_revision": snap["revision"]}
        completed = controller.submit_action(request, owner["token"])
        self.assertEqual(completed["status"], "completed")
        source = controller.project_snapshot(project["id"], owner["token"])["data"]["context"]["sources"][0]
        self.assertEqual(source["location"], f"codex://threads/{session_id}")
        self.assertEqual(controller.read_source(owner["token"], project["id"], source["id"])["text"].strip(),
                         json.dumps({"thread_id": session_id, "text": "native"}))


if __name__ == "__main__":
    unittest.main()
