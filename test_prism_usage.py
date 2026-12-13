"""Exact native usage projection and durable deduplication."""

import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
import uuid

from board import Store
from migrations import migrate
from native_timeline import parse_record
from prism_conversation import ConversationStore
from prism_controller import PrismController
from prism_state import PrincipalStore
from prism_usage import UsageStore


def projected(provider, record, session):
    raw = json.dumps(record, separators=(',', ':')).encode()
    return parse_record(provider, record, session, 100, raw,
                        lambda text: (text, 0))


class UsageTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.database = Path(temporary.name) / 'state.sqlite'
        Store(self.database, schema_version=5)
        self.migration = migrate(self.database, version=6)
        self.store = Store(self.database, schema_version=6)
        self.projects = [str(uuid.uuid4()), str(uuid.uuid4())]
        self.sources = [str(uuid.uuid4()), str(uuid.uuid4())]
        self.claude_source = str(uuid.uuid4())
        self.codex_copy_source = str(uuid.uuid4())
        with self.store.connect() as db:
            for index, (project, source) in enumerate(zip(self.projects, self.sources)):
                db.execute('''INSERT INTO prism_projects
                    (id,key,workspace,owner_session_id,generation,created_at)
                    VALUES(?,?,?,?,1,1)''',
                    (project, f'project-{index}', temporary.name, f'owner-{index}'))
                db.execute('''INSERT INTO prism_context_sources
                    (id,project_id,kind,location,availability,observed_at)
                    VALUES(?,?,'conversation',?,'available',1)''',
                    (source, project, f'codex://threads/{uuid.uuid4()}'))
            for source, provider in ((self.claude_source, 'claude'),
                                     (self.codex_copy_source, 'codex')):
                db.execute('''INSERT INTO prism_context_sources
                    (id,project_id,kind,location,availability,observed_at)
                    VALUES(?,?,'conversation',?,'available',1)''',
                    (source, self.projects[0], f'{provider}://sessions/{uuid.uuid4()}'))
        self.usage = UsageStore(self.store)

    def test_v5_upgrade_keeps_a_verified_backup(self):
        self.assertEqual(self.migration['version'], 6)
        backup = Path(self.migration['backup_path'])
        self.assertTrue(backup.is_file())
        with sqlite3.connect(backup) as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 5)
        with self.store.connect() as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 6)
            self.assertIsNotNone(db.execute(
                "SELECT name FROM sqlite_master WHERE name='prism_native_usage'").fetchone())

    def test_codex_cumulative_turn_replaces_earlier_and_survives_replay(self):
        def record(total):
            return {'type': 'token_usage_record', 'payload': {
                'thread_id': 'thread-1', 'turn_id': 'turn-1',
                'turn_token_usage': {'input_tokens': total,
                                     'cached_input_tokens': total // 2,
                                     'cache_write_input_tokens': 0,
                                     'output_tokens': total // 10}}}
        first = next(item for item in projected('codex', record(100), 'thread-1')
                     if item['kind'] == 'usage')
        last = next(item for item in projected('codex', record(130), 'thread-1')
                    if item['kind'] == 'usage')
        with self.store.connect() as db:
            self.usage.upsert(self.projects[0], self.sources[0], first, db=db)
            self.usage.upsert(self.projects[0], self.sources[0], {**last, 'native_offset': 200}, db=db)
            self.usage.upsert(self.projects[0], self.sources[0], first, db=db)
            value = self.usage.totals(self.projects[0], 'thread-1', db=db)
        self.assertEqual(value['input_tokens'], 130)
        self.assertEqual(value['output_tokens'], 13)
        self.assertEqual(value['cached_input_tokens'], 65)
        self.assertEqual(value['scope'], 'native_session')
        reopened = UsageStore(Store(self.database, schema_version=6))
        self.assertEqual(reopened.totals(self.projects[0], 'thread-1')['input_tokens'], 130)
        self.assertIsNone(reopened.totals(self.projects[1], 'thread-1'))
        with self.assertRaises(ValueError):
            self.usage.upsert(self.projects[1], self.sources[0], first)
        with self.store.connect() as db:
            self.usage.upsert(self.projects[0], self.codex_copy_source, first, db=db)
            deduplicated = self.usage.totals(self.projects[0], 'thread-1', db=db)
        self.assertEqual(deduplicated['input_tokens'], 130,
                         'two attached copies of one native turn remain one scope')

    def test_claude_message_usage_deduplicates_streamed_updates(self):
        def record(output):
            return {'type': 'assistant', 'sessionId': 'claude-session',
                    'message': {'id': 'msg-1', 'role': 'assistant',
                                'content': [{'type': 'text', 'text': 'Checked task'}],
                                'usage': {'input_tokens': 10,
                                          'cache_creation_input_tokens': 4,
                                          'cache_read_input_tokens': 8,
                                          'output_tokens': output}}}
        first = next(item for item in projected('claude', record(3), 'claude-session')
                     if item['kind'] == 'usage')
        last = next(item for item in projected('claude', record(7), 'claude-session')
                    if item['kind'] == 'usage')
        self.assertEqual(first['scope_key'], 'message:msg-1')
        with self.store.connect() as db:
            self.usage.upsert(self.projects[0], self.claude_source, first, db=db)
            self.usage.upsert(self.projects[0], self.claude_source, {**last, 'native_offset': 250}, db=db)
            value = self.usage.totals(self.projects[0], 'claude-session', db=db)
        self.assertEqual(value['input_tokens'], 10)
        self.assertEqual(value['output_tokens'], 7)
        self.assertEqual(value['cached_input_tokens'], 8)
        self.assertEqual(value['cache_write_input_tokens'], 4)
        with self.assertRaises(ValueError):
            self.usage.upsert(self.projects[0], self.sources[0], first)

    def test_invalid_usage_is_not_projected(self):
        codex = {'type': 'token_usage_record', 'payload': {
            'thread_id': 'thread-1', 'turn_id': 'turn-1',
            'turn_token_usage': {'input_tokens': -1, 'output_tokens': 3}}}
        self.assertFalse(any(item['kind'] == 'usage' for item in
                             projected('codex', codex, 'thread-1')))
        claude = {'type': 'assistant', 'sessionId': 'claude-session',
                  'message': {'id': 'msg-1', 'role': 'assistant',
                              'content': [{'type': 'text', 'text': 'No usage'}],
                              'usage': {'input_tokens': True, 'output_tokens': 1}}}
        self.assertFalse(any(item['kind'] == 'usage' for item in
                             projected('claude', claude, 'claude-session')))

    def test_timeline_ingests_usage_without_exposing_it_as_chat(self):
        record = {'type': 'token_usage_record', 'payload': {
            'thread_id': 'thread-1', 'turn_id': 'turn-1',
            'turn_token_usage': {'input_tokens': 120, 'output_tokens': 12}}}
        usage = next(item for item in projected('codex', record, 'thread-1')
                     if item['kind'] == 'usage')
        reply = {'kind': 'assistant', 'author_kind': 'worker',
                 'author_display': 'Codex child', 'text': 'Checked source',
                 'observed_state': 'running', 'native_session_id': 'thread-1',
                 'native_turn_id': 'turn-1', 'native_child_id': 'thread-1',
                 'native_item_id': 'child-item'}
        other_child = {**reply, 'author_display': 'Other child',
                       'text': 'Separate work', 'native_child_id': 'child-2',
                       'native_item_id': 'child-item-2'}
        target_source = self.sources[0]

        class Source:
            def inspect_append(self, _source, cursor, *_args, **_kwargs):
                old = cursor['committed_byte_offset'] if isinstance(cursor, dict) else 0
                selected = _source['id'] == target_source
                return {'state': 'current', 'items': [] if old or not selected else [usage, reply, other_child],
                        'next_cursor': old or (200 if selected else 0),
                        'source_identity': {'device': 1, 'inode': 2,
                            'committed_prefix_sha256': hashlib.sha256(b'source').hexdigest()},
                        'has_more': False}

        controller = PrismController(self.store, state_dir=self.database.parent / 'private',
                                     routes=[], native_sources=Source())
        token = PrincipalStore(self.store).issue('operator',
                                                 allowed_actions=['project.read'])['token']
        first = controller.read_timeline(self.projects[0], token=token)
        self.assertEqual([item['text'] for item in first['messages']],
                         ['Checked source', 'Separate work'])
        self.assertTrue(all(item['kind'] != 'usage' for item in first['messages']))
        controller.read_timeline(self.projects[0], token=token)
        overview = controller.read_runtime(self.projects[0], token)
        lane = next(item for item in overview['lane_overview']
                    if item['kind'] == 'worker' and item['child_id'] == 'thread-1')
        focused = controller.read_runtime(self.projects[0], token,
                                          selected_lane_id=lane['id'])
        self.assertEqual(focused['selected_lane']['usage']['input_tokens'], 120)
        self.assertEqual(focused['selected_lane']['usage']['records'], 1)
        other = next(item for item in overview['lane_overview']
                     if item['kind'] == 'worker' and item['child_id'] == 'child-2')
        isolated = controller.read_runtime(self.projects[0], token,
                                           selected_lane_id=other['id'])
        self.assertIsNone(isolated['selected_lane']['usage'],
                          'root session usage cannot be assigned to another child')

    def test_backfill_reads_only_committed_attached_history_and_is_idempotent(self):
        record = {'type': 'token_usage_record', 'payload': {
            'thread_id': 'thread-1', 'turn_id': 'turn-1',
            'turn_token_usage': {'input_tokens': 88, 'output_tokens': 8}}}
        usage = next(item for item in projected('codex', record, 'thread-1')
                     if item['kind'] == 'usage')
        usage['native_offset'] = 0
        child = next(item for item in projected('codex', {'type': 'response_item',
            'payload': {'type': 'agent_message', 'id': 'child-observed',
                        'author': '/root/reviewer',
                        'content': [{'type': 'text', 'text': 'Review complete'}]}},
            'thread-1') if item['kind'] == 'assistant')
        ConversationStore(self.store).append(self.projects[0], {
            **child, 'native_child_id': None, 'native_source_id': self.sources[0]})
        with self.store.connect() as db:
            db.execute('''INSERT INTO prism_native_cursors
                (source_id,project_id,source_device,source_inode,committed_byte_offset,
                 committed_prefix_sha256,last_item_id,observed_at,state)
                VALUES(?,?,1,2,100,?,NULL,1,'current')''',
                (self.sources[0], self.projects[0], hashlib.sha256(b'source').hexdigest()))

        class AttachedSource:
            def inspect_append(self, _source, cursor, _max_bytes, *, binding=None):
                at = cursor['committed_byte_offset'] if isinstance(cursor, dict) else 0
                return {'state': 'current', 'items': [usage, child] if at == 0 else [],
                    'next_cursor': 50 if at == 0 else 100,
                    'source_identity': {'device': 1, 'inode': 2,
                        'committed_prefix_sha256': hashlib.sha256(b'source').hexdigest()}}

        self.assertEqual(self.usage.backfill_source(
            self.projects[0], self.sources[0], AttachedSource(), max_bytes=50),
            {'usage': 1, 'children': 1})
        self.assertEqual(self.usage.backfill_source(
            self.projects[0], self.sources[0], AttachedSource(), max_bytes=50),
            {'usage': 0, 'children': 0})
        self.assertEqual(self.usage.totals(self.projects[0], 'thread-1')['input_tokens'], 88)
        with self.store.connect() as db:
            self.assertEqual(db.execute('''SELECT native_child_id FROM prism_messages
                WHERE native_source_id=? AND native_item_id='child-observed' ''',
                (self.sources[0],)).fetchone()[0], '/root/reviewer')
        with self.assertRaises(ValueError):
            self.usage.backfill_source(self.projects[1], self.sources[0],
                                       AttachedSource(), max_bytes=50)


if __name__ == '__main__':
    unittest.main()
