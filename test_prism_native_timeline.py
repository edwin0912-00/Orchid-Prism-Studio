"""Append-safe projections from attached native JSONL conversations."""

from pathlib import Path
from datetime import datetime, timezone
import hashlib
import json
import os
import tempfile
import unittest
import uuid
from unittest import mock

from board import Store
import native_sources as native_sources_module
from native_sources import MAX_SOURCE_BYTES, NativeSources
from prism_state import PrincipalStore


class NativeTimelineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.workspace = root / "workspace"
        self.workspace.mkdir()
        self.profile = self.workspace / "profile"
        (self.profile / "sessions").mkdir(parents=True)
        self.claude_profile = self.workspace / "claude"
        (self.claude_profile / "projects" / "demo").mkdir(parents=True)
        self.store = Store(root / "state.sqlite", schema_version=2)
        self.project_id = str(uuid.uuid4())
        with self.store.connect() as db:
            db.execute(
                "INSERT INTO prism_projects "
                "(id,key,workspace,owner_session_id,generation,created_at) "
                "VALUES(?,?,?,?,?,?)",
                (self.project_id, self.project_id, str(self.workspace), "owner", 1, 1.0),
            )
        self.owner = PrincipalStore(self.store).issue(
            "owner", project_id=self.project_id, generation=1, session_id="owner",
            allowed_actions=("source.attach", "source.read"),
        )["token"]
        self.routes = [
            {"id": "codex-main", "provider": "codex", "profile": str(self.profile)},
            {"id": "claude-main", "provider": "claude", "profile": str(self.claude_profile)},
        ]
        self.sources = NativeSources(self.store, self.routes)

    @staticmethod
    def _line(value):
        return (json.dumps(value, separators=(",", ":"), ensure_ascii=False) + "\n").encode()

    def _source_row(self, source_id):
        with self.store.connect() as db:
            return db.execute("SELECT * FROM prism_context_sources WHERE id=?", (source_id,)).fetchone()

    def _binding(self, source, provider, route_id, session_id, profile):
        return {
            "project_id": self.project_id,
            "source_id": source["id"],
            "runtime": provider,
            "route_id": route_id,
            "profile_scope": str(profile),
            "native_session_id": session_id,
            "workspace": str(self.workspace),
            "state": "active",
        }

    @staticmethod
    def _cursor(path, offset=0):
        data = path.read_bytes()[:offset]
        info = path.stat()
        return {
            "source_device": info.st_dev,
            "source_inode": info.st_ino,
            "committed_byte_offset": offset,
            "committed_prefix_sha256": hashlib.sha256(data).hexdigest(),
        }

    def _codex_source(self):
        session_id = str(uuid.uuid4())
        path = self.profile / "sessions" / f"rollout-{session_id}.jsonl"
        initial = self._line({
            "type": "session_meta",
            "payload": {"id": session_id, "cwd": str(self.workspace)},
        }) + self._line({"type": "thread.started", "thread_id": session_id})
        path.write_bytes(initial)
        source = self.sources.attach(self.project_id, session_id, "codex-main", self.owner)
        return session_id, path, initial, self._source_row(source["id"]), source

    def test_codex_append_redacts_and_omits_private_tool_output_with_replay(self):
        session_id, path, initial, row, public = self._codex_source()
        user = self._line({
            "type": "response_item", "payload": {
                "type": "message", "id": "user-item-1", "role": "user",
                "content": [{"type": "input_text", "text": "Authorization: Bearer abcdefghijklmnop"}],
            },
        })
        assistant = self._line({
            "type": "response_item", "payload": {
                "type": "message", "id": "assistant-item-1", "role": "assistant",
                "turn_id": "turn-1",
                "content": [{"type": "output_text", "text": "Visible answer"}],
            },
        })
        hidden = self._line({"type": "response_item", "payload": {
            "type": "reasoning", "text": "private chain of thought",
        }})
        tool = self._line({"type": "response_item", "payload": {
            "type": "function_call", "id": "tool-item-1", "name": "read_file",
            "arguments": "private prompt and secret",
        }})
        tool_result = self._line({"type": "response_item", "payload": {
            "type": "function_call_output", "output": "private output secret",
        }})
        path.write_bytes(initial + user + assistant + hidden + tool + tool_result)
        cursor = self._cursor(path, len(initial))
        binding = self._binding(public, "codex", "codex-main", session_id, self.profile)

        first = self.sources.inspect_append(row, cursor, 4096, binding=binding)
        replay = self.sources.inspect_append(row, cursor, 4096, binding=binding)

        self.assertEqual(first["state"], "current")
        self.assertEqual(first["items"], replay["items"])
        self.assertEqual(first["next_cursor"], replay["next_cursor"])
        self.assertEqual([item["kind"] for item in first["items"]],
                         ["user", "assistant", "tool", "tool"])
        joined = " ".join(item["text"] for item in first["items"])
        self.assertIn("[REDACTED]", joined)
        self.assertIn("Visible answer", joined)
        self.assertNotIn("abcdefghijklmnop", joined)
        self.assertNotIn("chain of thought", joined)
        self.assertNotIn("private prompt", joined)
        self.assertNotIn("private output", joined)
        self.assertEqual(first["items"][1]["native_item_id"], "assistant-item-1")
        self.assertEqual(first["items"][1]["native_turn_id"], "turn-1")
        self.assertEqual(first["source_identity"]["inode"], path.stat().st_ino)
        self.assertEqual(first["source_identity"]["committed_prefix_sha256"],
                         hashlib.sha256(path.read_bytes()[:first["next_cursor"]]).hexdigest())

    def test_codex_child_reply_and_custom_tools_use_only_visible_fields(self):
        session_id, path, initial, row, public = self._codex_source()
        agent = self._line({"type": "response_item", "payload": {
            "type": "agent_message", "id": "child-reply-1",
            "author": "/root/prism_handoff_manager", "recipient": "assistant",
            "content": [{"type": "input_text", "text": "Visible child reply"},
                        {"type": "encrypted_content", "text": "HIDDEN_CIPHERTEXT"}],
            "metadata": {"turn_id": "turn-child-1", "create_time": "2026-09-24T08:12:34Z"},
        }})
        tool_call = self._line({"type": "response_item", "payload": {
            "type": "custom_tool_call", "id": "custom-call-1", "call_id": "call-1",
            "name": "mcp__prism__read", "status": "running",
            "timestamp": "2026-09-24T09:12:34+01:00",
            "input": {"prompt": "PRIVATE_INPUT"},
        }})
        tool_output = self._line({"type": "response_item", "payload": {
            "type": "custom_tool_call_output", "id": "custom-output-1", "call_id": "call-1",
            "name": "mcp__prism__read", "status": "completed",
            "output": "PRIVATE_OUTPUT",
        }})
        approval = self._line({"type": "event_msg", "payload": {
            "type": "approval_required", "tool_name": "shell",
            "reason": "PRIVATE_APPROVAL_DETAILS",
        }})
        path.write_bytes(initial + agent + tool_call + tool_output + approval)
        cursor = self._cursor(path, len(initial))
        binding = self._binding(public, "codex", "codex-main", session_id, self.profile)

        result = self.sources.inspect_append(row, cursor, 4096, binding=binding)
        reply, call, output, approval_item = result["items"]

        self.assertEqual(reply["kind"], "assistant")
        self.assertEqual(reply["author_kind"], "worker")
        self.assertEqual(reply["author_display"], "prism_handoff_manager")
        self.assertEqual(reply["native_item_id"], "child-reply-1")
        self.assertEqual(reply["native_turn_id"], "turn-child-1")
        self.assertEqual(reply["created_at"], datetime(2026, 9, 24, 8, 12, 34,
                                                         tzinfo=timezone.utc).timestamp())
        self.assertEqual(reply["native_child_id"], "/root/prism_handoff_manager")
        self.assertNotIn("HIDDEN_CIPHERTEXT", reply["text"])
        self.assertEqual((call["kind"], call["observed_state"]), ("tool", "running"))
        self.assertEqual((output["kind"], output["observed_state"]), ("tool", "completed"))
        self.assertNotIn("created_at", call)
        self.assertEqual([call["native_item_id"], output["native_item_id"]],
                         ["custom-call-1", "custom-output-1"])
        self.assertEqual((approval_item["kind"], approval_item["observed_state"]),
                         ("approval", "waiting_on_approval"))
        self.assertIn("shell", approval_item["text"])
        joined = " ".join(item["text"] for item in result["items"])
        self.assertNotIn("PRIVATE_INPUT", joined)
        self.assertNotIn("PRIVATE_OUTPUT", joined)
        self.assertNotIn("PRIVATE_APPROVAL_DETAILS", joined)

    def test_canonical_child_paths_keep_same_display_names_distinct(self):
        session_id, path, initial, row, public = self._codex_source()
        records = []
        for index, author in enumerate(('/root/team_a/reviewer',
                                         '/root/team_b/reviewer',
                                         '/root/../reviewer')):
            records.append(self._line({'type': 'response_item', 'payload': {
                'type': 'agent_message', 'id': f'child-{index}', 'author': author,
                'content': [{'type': 'text', 'text': 'Observed work'}]}}))
        path.write_bytes(initial + b''.join(records))
        binding = self._binding(public, 'codex', 'codex-main', session_id, self.profile)
        items = self.sources.inspect_append(row, self._cursor(path, len(initial)),
                                            4096, binding=binding)['items']
        self.assertEqual([item['author_display'] for item in items],
                         ['reviewer', 'reviewer', 'reviewer'])
        self.assertEqual([item.get('native_child_id') for item in items],
                         ['/root/team_a/reviewer', '/root/team_b/reviewer', None])

    def test_partial_line_waits_then_projects_once_complete(self):
        session_id, path, initial, row, public = self._codex_source()
        record = self._line({"type": "response_item", "payload": {
            "type": "message", "id": "later-user", "role": "user",
            "content": [{"type": "input_text", "text": "later"}],
        }}).rstrip(b"\n")
        split = len(record) // 2
        path.write_bytes(initial + record[:split])
        cursor = self._cursor(path, len(initial))
        binding = self._binding(public, "codex", "codex-main", session_id, self.profile)

        partial = self.sources.inspect_append(row, cursor, 2048, binding=binding)
        self.assertEqual(partial["state"], "current")
        self.assertEqual(partial["items"], [])
        self.assertEqual(partial["next_cursor"], len(initial))

        path.write_bytes(initial + record + b"\n")
        complete = self.sources.inspect_append(row, cursor, 2048, binding=binding)
        self.assertEqual(len(complete["items"]), 1)
        self.assertEqual(complete["items"][0]["native_item_id"], "later-user")

    def test_budget_boundary_commits_only_prior_complete_records(self):
        session_id, path, initial, row, public = self._codex_source()
        first = self._line({"type": "user", "text": "first"})
        second = self._line({"type": "assistant", "text": "second"})
        path.write_bytes(initial + first + second)
        cursor = self._cursor(path, len(initial))
        binding = self._binding(public, "codex", "codex-main", session_id, self.profile)

        page = self.sources.inspect_append(row, cursor, len(first) + 1, binding=binding)
        self.assertEqual(page["state"], "current")
        self.assertEqual(page["reason"], "read_budget_reached")
        self.assertEqual([item["text"] for item in page["items"]], ["first"])
        self.assertEqual(page["next_cursor"], len(initial) + len(first))

        following = self.sources.inspect_append(
            row, {"committed_byte_offset": page["next_cursor"], **page["source_identity"]},
            2048, binding=binding,
        )
        self.assertEqual([item["text"] for item in following["items"]], ["second"])

    def test_same_inode_append_during_read_keeps_complete_prefix_current(self):
        session_id, path, initial, row, public = self._codex_source()
        first = self._line({"type": "user", "id": "during-read-1", "text": "first"})
        second = self._line({"type": "assistant", "id": "during-read-2", "text": "second"})
        path.write_bytes(initial + first)
        cursor = self._cursor(path, len(initial))
        binding = self._binding(public, "codex", "codex-main", session_id, self.profile)
        original_hash_prefix = native_sources_module._hash_prefix
        appended = False

        def append_after_hash(stream, size):
            nonlocal appended
            result = original_hash_prefix(stream, size)
            if not appended:
                with path.open("ab") as output:
                    output.write(second)
                appended = True
            return result

        with mock.patch.object(native_sources_module, "_hash_prefix", side_effect=append_after_hash):
            page = self.sources.inspect_append(row, cursor, 2048, binding=binding)

        self.assertTrue(appended)
        self.assertEqual(page["state"], "current")
        self.assertEqual([item["text"] for item in page["items"]], ["first"])
        following = self.sources.inspect_append(
            row, {"committed_byte_offset": page["next_cursor"], **page["source_identity"]},
            2048, binding=binding,
        )
        self.assertEqual(following["state"], "current")
        self.assertEqual([item["text"] for item in following["items"]], ["second"])

    def test_source_larger_than_64_mib_attaches_and_projects_appends(self):
        session_id = str(uuid.uuid4())
        path = self.profile / "sessions" / f"rollout-{session_id}.jsonl"
        initial = self._line({"type": "session_meta", "payload": {
            "id": session_id, "cwd": str(self.workspace),
        }})
        target_size = 64 * 1024 * 1024 + 1
        if target_size >= MAX_SOURCE_BYTES:
            self.fail("native source cap does not include the 64 MiB regression fixture")
        padding = target_size - len(initial)
        block = b" " * 65535 + b"\n"
        with path.open("wb") as output:
            output.write(initial)
            while padding >= len(block):
                output.write(block)
                padding -= len(block)
            if padding:
                output.write(b" " * (padding - 1) + b"\n")
        baseline_size = path.stat().st_size
        public = self.sources.attach(self.project_id, session_id, "codex-main", self.owner)
        row = self._source_row(public["id"])
        appended = self._line({"type": "assistant", "text": "Large history append"})
        with path.open("ab") as output:
            output.write(appended)
        info = path.stat()
        cursor = {
            "source_device": info.st_dev,
            "source_inode": info.st_ino,
            "committed_byte_offset": baseline_size,
            "committed_prefix_sha256": row["sha256"],
        }

        result = self.sources.inspect_append(
            row, cursor, 2048,
            binding=self._binding(public, "codex", "codex-main", session_id, self.profile),
        )

        self.assertGreater(baseline_size, 64 * 1024 * 1024)
        self.assertEqual(result["state"], "current")
        self.assertEqual([item["text"] for item in result["items"]], ["Large history append"])

    def test_unbound_operator_attachment_uses_attached_workspace_but_binding_is_strict(self):
        session_id = str(uuid.uuid4())
        path = self.profile / "sessions" / f"rollout-{session_id}.jsonl"
        native_workspace = Path(self.tmp.name)
        initial = self._line({"type": "session_meta", "payload": {
            "id": session_id, "cwd": str(native_workspace),
        }})
        user = self._line({"type": "response_item", "payload": {
            "type": "message", "id": "historical-user", "role": "user",
            "content": [{"type": "input_text", "text": "Historical message"}],
        }})
        path.write_bytes(initial + user)
        public = self.sources.attach(self.project_id, session_id, "codex-main", self.owner)
        row = self._source_row(public["id"])

        historical = self.sources.inspect_append(row, 0, 2048)
        binding = self._binding(public, "codex", "codex-main", session_id, self.profile)
        live = self.sources.inspect_append(row, 0, 2048, binding=binding)

        self.assertEqual([item["text"] for item in historical["items"]], ["Historical message"])
        self.assertEqual(historical["state"], "current")
        self.assertEqual(live["state"], "stale")

    def test_replacement_truncation_and_binding_mismatch_are_stale(self):
        session_id, path, initial, row, public = self._codex_source()
        binding = self._binding(public, "codex", "codex-main", session_id, self.profile)
        cursor = self._cursor(path, len(initial))

        replacement = path.with_suffix(".replacement")
        replacement.write_bytes(initial)
        os.replace(replacement, path)
        replaced = self.sources.inspect_append(row, cursor, 2048, binding=binding)
        self.assertEqual(replaced["state"], "stale")

        session_id, path, initial, row, public = self._codex_source()
        binding = self._binding(public, "codex", "codex-main", session_id, self.profile)
        cursor = self._cursor(path, len(initial))
        path.write_bytes(initial + self._line({"type": "assistant", "text": "done"}))
        progressed = self.sources.inspect_append(row, cursor, 2048, binding=binding)
        self.assertGreater(progressed["next_cursor"], len(initial))
        path.write_bytes(initial)
        truncated = self.sources.inspect_append(
            row, {**progressed["source_identity"], "committed_byte_offset": progressed["next_cursor"]},
            2048, binding=binding,
        )
        self.assertEqual(truncated["state"], "stale")

        wrong_binding = dict(binding, workspace=str(self.tmp.name) + "/elsewhere")
        mismatch = self.sources.inspect_append(row, cursor, 2048, binding=wrong_binding)
        self.assertEqual(mismatch["state"], "stale")
        wrong_profile = dict(binding, profile_scope=str(self.claude_profile))
        mismatch = self.sources.inspect_append(row, cursor, 2048, binding=wrong_profile)
        self.assertEqual(mismatch["state"], "stale")

    def test_claude_projects_visible_text_tool_action_and_exact_parent_id(self):
        session_id = str(uuid.uuid4())
        path = self.claude_profile / "projects" / "demo" / f"{session_id}.jsonl"
        initial = self._line({"type": "system", "sessionId": session_id,
                              "cwd": str(self.workspace), "subtype": "init"})
        path.write_bytes(initial)
        public = self.sources.attach(self.project_id, session_id, "claude-main", self.owner)
        row = self._source_row(public["id"])
        path.write_bytes(initial + b"".join([
            self._line({"type": "user", "sessionId": session_id, "cwd": str(self.workspace),
                       "uuid": "user-uuid", "message": {"role": "user", "content": [
                           {"type": "text", "text": "Please inspect"}]}}),
            self._line({"type": "assistant", "sessionId": session_id, "cwd": str(self.workspace),
                       "uuid": "assistant-uuid", "parentUuid": "user-uuid", "message": {
                           "content": [{"type": "thinking", "thinking": "secret reasoning"},
                                       {"type": "text", "text": "Safe reply"},
                                       {"type": "tool_use", "id": "tool-use-1", "name": "Read",
                                        "input": {"file_path": "/secret"}}]}}),
            self._line({"type": "user", "sessionId": session_id, "cwd": str(self.workspace),
                       "uuid": "tool-result-uuid", "message": {"content": [
                           {"type": "text", "text": "Tool is done"},
                           {"type": "tool_result", "tool_use_id": "tool-use-1",
                            "content": "secret command output"}]}}),
        ]))
        cursor = self._cursor(path, len(initial))
        binding = self._binding(public, "claude", "claude-main", session_id, self.claude_profile)

        result = self.sources.inspect_append(row, cursor, 4096, binding=binding)
        joined = " ".join(item["text"] for item in result["items"])
        self.assertEqual([item["kind"] for item in result["items"]],
                         ["user", "assistant", "tool", "user", "tool"])
        self.assertIn("Safe reply", joined)
        self.assertNotIn("secret reasoning", joined)
        self.assertNotIn("secret command output", joined)
        self.assertEqual(result["items"][1]["parent_native_item_id"], "user-uuid")
        self.assertEqual(result["items"][2]["native_item_id"], "tool-use-1")
        item_ids = [item["native_item_id"] for item in result["items"]]
        self.assertEqual(len(item_ids), len(set(item_ids)))

    def test_antigravity_child_census_emits_exact_child_without_model_claim(self):
        session_id = str(uuid.uuid4())
        path = self.workspace / "bridge.jsonl"
        initial = self._line({"run_id": session_id, "type": "run_started"})
        path.write_bytes(initial)
        agy = NativeSources(
            self.store,
            [{"id": "agy", "provider": "antigravity", "profile": str(self.workspace)}],
            transcript_locator=lambda route, selected: {"path": str(path), "run_id": selected},
        )
        public = agy.attach(self.project_id, session_id, "agy", self.owner)
        row = self._source_row(public["id"])
        path.write_bytes(initial + self._line({
            "type": "agent", "conversation_id": "child-run-7", "parent_id": session_id,
            "status": "running", "requested_model": "gemini-flash-high",
        }))
        cursor = self._cursor(path, len(initial))
        binding = self._binding(public, "antigravity", "agy", session_id, self.workspace)

        result = agy.inspect_append(row, cursor, 2048, binding=binding)

        self.assertEqual(result["state"], "current")
        self.assertEqual(len(result["items"]), 1)
        self.assertEqual(result["items"][0]["native_child_id"], "child-run-7")
        self.assertNotIn("gemini", result["items"][0]["text"].casefold())

    def test_antigravity_repeated_census_child_state_has_distinct_event_ids(self):
        session_id = str(uuid.uuid4())
        path = self.workspace / 'census.jsonl'
        initial = self._line({'run_id': session_id, 'type': 'run_started'})
        path.write_bytes(initial)
        agy = NativeSources(self.store,
            [{'id': 'agy', 'provider': 'antigravity', 'profile': str(self.workspace)}],
            transcript_locator=lambda route, selected: {'path': str(path), 'run_id': selected})
        source = agy.attach(self.project_id, session_id, 'agy', self.owner)
        path.write_bytes(initial + self._line({'run_id': session_id, 'type': 'census',
            'agents': [{'id': 'stable-child-id', 'conversation_id': 'child-1',
                        'parent_id': session_id, 'state': 'running'}]}) +
            self._line({'run_id': session_id, 'type': 'census',
            'agents': [{'id': 'stable-child-id', 'conversation_id': 'child-1',
                        'parent_id': session_id, 'state': 'completed'}]}))
        result = agy.inspect_append(self._source_row(source['id']),
            self._cursor(path, len(initial)), 4096,
            binding=self._binding(source, 'antigravity', 'agy', session_id, self.workspace))
        self.assertEqual(result['state'], 'current')
        self.assertEqual([item['observed_state'] for item in result['items']],
                         ['running', 'completed'])
        self.assertEqual(len({item['native_item_id'] for item in result['items']}), 2)


if __name__ == "__main__":
    unittest.main()
