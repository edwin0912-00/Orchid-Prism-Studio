"""Conversation migration, isolation and replay checks."""

import hashlib
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
import uuid

from board import Store
import migrations
from native_sources import NativeSources
from prism_conversation import ConversationStore
from prism_controller import PrismController
from prism_state import PrincipalStore, CommandLedger


class ConversationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'state.sqlite'
        self.store = Store(self.path, schema_version=2)
        self.projects = [str(uuid.uuid4()), str(uuid.uuid4())]
        self.sources = [str(uuid.uuid4()), str(uuid.uuid4())]
        with self.store.connect() as db:
            for index, (project, source) in enumerate(zip(self.projects, self.sources)):
                db.execute('''INSERT INTO prism_projects
                    (id,key,workspace,owner_session_id,generation,created_at)
                    VALUES(?,?,?,?,1,1)''',
                    (project, f'project-{index}', str(Path(self.tmp.name).resolve()), f'owner-{index}'))
                db.execute('''INSERT INTO prism_context_sources
                    (id,project_id,kind,location,availability,observed_at)
                    VALUES(?,?,'conversation',?,'available',1)''',
                    (source, project, f'codex://threads/{uuid.uuid4()}'))
        self.migration = migrations.migrate(self.path, version=3)
        self.store = Store(self.path, schema_version=3)
        self.conversation = ConversationStore(self.store)

    def message(self, text='Hello', **extra):
        return {'kind': 'user', 'author_kind': 'user', 'author_display': 'User',
                'text': text, 'observed_state': 'completed', **extra}

    def test_v2_records_survive_upgrade_and_reopen(self):
        self.assertEqual(self.migration['version'], 3)
        self.assertTrue(Path(self.migration['backup_path']).exists())
        with closing(sqlite3.connect(self.migration['backup_path'])) as backup:
            self.assertEqual(backup.execute('PRAGMA user_version').fetchone()[0], 2)
            self.assertEqual(backup.execute('SELECT count(*) FROM prism_projects').fetchone()[0], 2)
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM prism_projects').fetchone()[0], 2)
            self.assertEqual(db.execute('SELECT count(*) FROM prism_context_sources').fetchone()[0], 2)
        self.assertFalse(migrations.migrate(self.path, version=3)['migrated'])

    def test_failed_ddl_rolls_back_to_v2(self):
        failed = Path(self.tmp.name) / 'failed.sqlite'
        # Recreate a v2 file, then inject a failing last statement.
        with closing(sqlite3.connect(self.migration['backup_path'])) as source, closing(sqlite3.connect(failed)) as target:
            source.backup(target)
        real = migrations._v3_statements
        with patch.object(migrations, '_v3_statements', side_effect=lambda: real() + ['CREATE TABLE broken (']):
            with self.assertRaises(sqlite3.OperationalError):
                migrations.migrate(failed, version=3)
        with closing(sqlite3.connect(failed)) as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 2)
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='prism_messages'").fetchone())

    def test_project_isolation_replay_redaction_and_page(self):
        first = self.conversation.append(self.projects[0], self.message(
            'api_key=secret value', native_source_id=self.sources[0], native_item_id='line-1'))
        replay = self.conversation.append(self.projects[0], self.message(
            'api_key=secret value', native_source_id=self.sources[0], native_item_id='line-1'))
        self.assertEqual(first['id'], replay['id'])
        self.assertNotIn('secret', first['text'])
        second = self.conversation.append(self.projects[1], self.message('Hello'))
        self.assertEqual(len(self.conversation.page(self.projects[0])['messages']), 1)
        self.assertEqual(self.conversation.page(self.projects[1])['messages'][0]['id'], second['id'])
        self.assertEqual(self.conversation.page(self.projects[0], after=first['cursor'])['messages'], [])
        with self.assertRaises(ValueError):
            self.conversation.append(self.projects[1], self.message(
                'wrong', native_source_id=self.sources[0], native_item_id='line-2'))
        with self.assertRaises(ValueError):
            self.conversation.append(self.projects[1], self.message('child', parent_message_id=first['id']))
        with self.assertRaises(ValueError):
            self.conversation.append(self.projects[0], self.message('x' * 65537))

    def test_exact_binding_and_cursor_fence(self):
        binding = {'runtime': 'codex', 'route_id': 'codex-main', 'profile_scope': 'profile-a',
                   'native_session_id': str(uuid.uuid4()), 'workspace': str(Path(self.tmp.name).resolve())}
        first = self.conversation.bind_session(self.projects[0], binding, self.sources[0])
        self.assertEqual(self.conversation.bind_session(self.projects[0], binding, self.sources[0])['id'], first['id'])
        with self.assertRaises(ValueError):
            self.conversation.bind_session(self.projects[1], binding, self.sources[1])
        identity = {'device': 1, 'inode': 2, 'committed_prefix_sha256': hashlib.sha256(b'a').hexdigest()}
        self.assertEqual(self.conversation.advance_cursor(self.sources[0], 0, 1, identity)['committed_byte_offset'], 1)
        with self.assertRaises(ValueError):
            self.conversation.advance_cursor(self.sources[0], 0, 2, identity)
        with self.assertRaises(ValueError):
            self.conversation.advance_cursor(self.sources[0], 1, 2, {**identity, 'inode': 3})

    def test_initial_page_is_latest_and_older_history_is_bounded(self):
        for index in range(60):
            self.conversation.append(self.projects[0], self.message(f'message-{index}'))
        latest = self.conversation.page(self.projects[0])
        self.assertEqual(len(latest['messages']), 50)
        self.assertEqual(latest['messages'][0]['text'], 'message-10')
        self.assertTrue(latest['has_older'])
        self.assertFalse(latest['has_more'])
        older = self.conversation.page(self.projects[0], before=latest['previous_cursor'])
        self.assertEqual(len(older['messages']), 10)
        self.assertEqual(older['messages'][0]['text'], 'message-0')
        self.assertFalse(older['has_older'])
        self.assertEqual(self.conversation.page(self.projects[0], after=latest['next_cursor'])['messages'], [])

    def test_tool_storm_does_not_hide_latest_chat(self):
        self.conversation.append(self.projects[0], self.message('Question'))
        self.conversation.append(self.projects[0], {'kind': 'assistant', 'author_kind': 'owner',
            'author_display': 'Codex', 'text': 'Answer', 'observed_state': 'completed'})
        for index in range(80):
            self.conversation.append(self.projects[0], {'kind': 'tool', 'author_kind': 'owner',
                'author_display': 'Codex', 'text': f'Tool {index}', 'observed_state': 'completed'})
        page = self.conversation.page(self.projects[0])
        self.assertEqual([message['text'] for message in page['messages']], ['Question', 'Answer'])
        self.assertEqual(page['latest_message']['text'], 'Answer')
        self.assertEqual(len(page['activities']), 50)

    def test_exact_native_turn_reconciles_synthetic_user_message_once(self):
        project = self.projects[0]
        token = PrincipalStore(self.store).issue('operator', allowed_actions=['*'])['token']
        request = {'request_id': str(uuid.uuid4()),
                   'ref': {'product_id': 'prism', 'object_type': 'project', 'object_id': project},
                   'action_id': 'conversation.send', 'params': {'text': 'My request'},
                   'expected_revision': 1}
        def admitted(db, command):
            self.conversation.append(project, self.message('My request',
                id=str(uuid.uuid5(uuid.NAMESPACE_URL, 'prism:send:' + command['id'])),
                command_id=command['id'], native_session_id='thread-a', native_turn_id='turn-a'), db=db)
        command = CommandLedger(self.store).admit(token, request, action='conversation.send',
                                                   target_id=project, on_admit=admitted)
        native = self.message('{"project context":"My request"}',
            native_source_id=self.sources[0], native_item_id='native-user-1',
            native_session_id='thread-a', native_turn_id='turn-a')
        linked = self.conversation.append(project, native)
        self.assertEqual(linked['command_id'], command['id'])
        self.assertEqual(linked['text'], 'My request')
        self.assertEqual(self.conversation.append(project, native)['id'], linked['id'])
        with self.assertRaisesRegex(ValueError, 'native item changed'):
            self.conversation.append(project, {**native, 'text': 'Changed source'})
        self.assertEqual(len(self.conversation.page(project)['messages']), 1)

    def test_native_child_and_late_parent_lineage_is_preserved(self):
        project, source = self.projects[0], self.sources[0]
        child = self.conversation.append(project, {'kind': 'assistant', 'author_kind': 'worker',
            'author_display': 'Subagent', 'text': 'Child reply',
            'native_source_id': source, 'native_item_id': 'child-item',
            'native_child_id': 'child-session', 'parent_native_item_id': 'parent-item',
            'observed_state': 'completed'})
        self.assertIsNone(child['parent_message_id'])
        parent = self.conversation.append(project, self.message('Parent work',
            native_source_id=source, native_item_id='parent-item'))
        page = self.conversation.page(project)
        saved = next(item for item in page['messages'] if item['id'] == child['id'])
        self.assertEqual(saved['parent_message_id'], parent['id'])
        self.assertEqual(saved['native_child_id'], 'child-session')

    def test_verified_prompt_hash_reconciles_claude_user_without_turn_id(self):
        project = self.projects[0]
        token = PrincipalStore(self.store).issue('operator', allowed_actions=['*'])['token']
        request = {'request_id': str(uuid.uuid4()),
                   'ref': {'product_id': 'prism', 'object_type': 'project', 'object_id': project},
                   'action_id': 'conversation.send', 'params': {'text': 'Claude prompt'},
                   'expected_revision': 1}
        def admitted(db, command):
            self.conversation.append(project, self.message('Claude prompt',
                id=str(uuid.uuid5(uuid.NAMESPACE_URL, 'prism:send:' + command['id'])),
                command_id=command['id'], native_session_id='claude-session'), db=db)
        command = CommandLedger(self.store).admit(token, request, action='conversation.send',
                                                   target_id=project, on_admit=admitted)
        with self.store.connect() as db:
            db.execute('UPDATE prism_messages SET sent_prompt_sha256=? WHERE command_id=?',
                       (hashlib.sha256(b'Claude prompt').hexdigest(), command['id']))
        linked = self.conversation.append(project, self.message('Claude prompt',
            native_source_id=self.sources[0], native_item_id='claude-native-user',
            native_session_id='claude-session'))
        self.assertEqual(linked['command_id'], command['id'])
        self.assertEqual(len(self.conversation.page(project)['messages']), 1)

    def test_long_claude_prompt_uses_full_hash_not_truncated_preview(self):
        project = self.projects[0]
        body = 'A' * 65520
        native_prompt = 'project context: ' + body + ' final context suffix'
        token = PrincipalStore(self.store).issue('operator', allowed_actions=['*'])['token']
        request = {'request_id': str(uuid.uuid4()),
                   'ref': {'product_id': 'prism', 'object_type': 'project', 'object_id': project},
                   'action_id': 'conversation.send', 'params': {'text': body}, 'expected_revision': 1}
        def admitted(db, command):
            self.conversation.append(project, self.message(body,
                id=str(uuid.uuid5(uuid.NAMESPACE_URL, 'prism:send:' + command['id'])),
                command_id=command['id'], native_session_id='claude-long'), db=db)
        command = CommandLedger(self.store).admit(token, request, action='conversation.send',
                                                   target_id=project, on_admit=admitted)
        with self.store.connect() as db:
            db.execute('UPDATE prism_messages SET sent_prompt_sha256=? WHERE command_id=?',
                       (hashlib.sha256(native_prompt.encode()).hexdigest(), command['id']))
        linked = self.conversation.append(project, self.message(native_prompt[:65536],
            native_full_text_sha256=hashlib.sha256(native_prompt.encode()).hexdigest(),
            native_source_id=self.sources[0], native_item_id='claude-long-native',
            native_session_id='claude-long'))
        self.assertEqual(linked['command_id'], command['id'])
        self.assertEqual(len(self.conversation.page(project)['messages']), 1)

    def test_activated_successor_gets_current_generation_binding(self):
        project = self.projects[0]
        thread = str(uuid.uuid4())
        handoff = str(uuid.uuid4())
        profile = str(Path(self.tmp.name).resolve() / 'profile')
        Path(profile).mkdir()
        workspace = str(Path(self.tmp.name).resolve())
        handle = {'runtime': 'codex', 'profile': profile, 'workspace': workspace,
                  'route_id': 'codex-test', 'native_session_id': thread,
                  'thread_id': thread, 'turn_id': str(uuid.uuid4()), 'read_only': True}
        with self.store.connect() as db:
            db.execute('UPDATE prism_projects SET generation=2,owner_session_id=? WHERE id=?',
                       (thread, project))
            db.execute('''INSERT INTO prism_handoffs
                (id,project_id,request_id,from_owner,from_generation,target_route_id,
                 packet_hash,packet_json,state,candidate_session_id,created_at,updated_at)
                VALUES(?,?,?,?,?,?,'hash','{}','committed',?,1,1)''',
                (handoff, project, str(uuid.uuid4()), 'old-owner', 1, 'codex-test', thread))
            db.execute('''INSERT INTO prism_context_sources
                (id,project_id,kind,location,native_handle_json,availability,observed_at)
                VALUES(?,?,'result',?,?,'available',1)''',
                (str(uuid.uuid4()), project, 'handoff:' + handoff, json.dumps(handle)))
        route = {'id': 'codex-test', 'provider': 'codex', 'profile': profile,
                 'enabled': True, 'trusted': True}
        controller = PrismController(self.store, state_dir=Path(workspace),
            routes=[route], native_sources=NativeSources(self.store, [route]))
        controller._link_handoff_successor(project, handoff)
        with self.store.connect() as db:
            binding = db.execute('SELECT * FROM prism_session_bindings WHERE project_id=?',
                                 (project,)).fetchone()
        self.assertEqual(binding['native_session_id'], thread)
        self.assertEqual(binding['owner_generation'], 2)

    def test_history_source_is_not_live_bound_without_verified_workspace(self):
        project, source = self.projects[0], self.sources[0]
        root = str(Path(self.tmp.name).resolve())
        profile = str(Path(root) / 'profile')
        Path(profile).mkdir()
        native_id = str(uuid.uuid4())
        handle = {'provider': 'codex', 'route_id': 'codex-test',
                  'native_session_id': native_id, 'attached_workspaces': ['/tmp/prism-example']}
        with self.store.connect() as db:
            db.execute('UPDATE prism_context_sources SET native_handle_json=? WHERE id=?',
                       (json.dumps(handle), source))
        route = {'id': 'codex-test', 'provider': 'codex', 'profile': profile,
                 'enabled': True, 'trusted': True}
        controller = PrismController(self.store, state_dir=Path(root),
            routes=[route], native_sources=NativeSources(self.store, [route]))
        token = PrincipalStore(self.store).issue('operator', allowed_actions=['*'])['token']
        request = {'request_id': str(uuid.uuid4()),
                   'ref': {'product_id': 'prism', 'object_type': 'project', 'object_id': project},
                   'action_id': 'conversation.attach',
                   'params': {'source_id': source, 'workspace': root}, 'expected_revision': 1}
        self.assertEqual(controller.submit_action(request, token)['status'], 'rejected')
        with self.store.connect() as db:
            self.assertIsNone(db.execute('SELECT id FROM prism_session_bindings WHERE project_id=?',
                                         (project,)).fetchone())
            db.execute('UPDATE prism_context_sources SET native_handle_json=? WHERE id=?',
                       (json.dumps({**handle, 'attached_workspaces': [root]}), source))
        accepted = controller.submit_action({**request, 'request_id': str(uuid.uuid4())}, token)
        self.assertEqual(accepted['status'], 'completed',
                         controller.result(accepted['operation_id'], token))
        self.assertEqual(controller.project_snapshot(project, token)['data']['conversation']['state'],
                         'route_required')

    def test_send_admission_is_idempotent_and_native_completion_is_observed(self):
        auth_store = self.store
        expected_project = self.projects[0]
        class Runtime:
            starts = 0
            resumes = 0
            def start(self, packet):
                assert packet['read_only'] is True
                scoped = PrincipalStore(auth_store).authenticate(Path(packet['principal_file']).read_text())
                assert scoped['role'] == 'worker' and scoped['project_id'] == expected_project
                self.starts += 1
                return {'state': 'running', 'handle': {
                    'runtime': 'codex', 'profile': profile, 'workspace': root,
                    'route_id': 'codex-test', 'native_session_id': thread,
                    'thread_id': thread, 'turn_id': str(uuid.uuid4()), 'read_only': True}}
            def observe(self, handle):
                return {'state': 'completed'}
            def result(self, handle):
                return {'state': 'completed', 'output': 'done'}
            def resume(self, previous, packet):
                self.resumes += 1
                assert previous['thread_id'] == thread and packet['read_only'] is True
                return {'state': 'running', 'handle': {
                    **previous, 'turn_id': str(uuid.uuid4())}}
        root = str(Path(self.tmp.name).resolve())
        profile = str(Path(root) / 'profile')
        Path(profile).mkdir()
        thread = str(uuid.uuid4())
        runtime = Runtime()
        controller = PrismController(self.store, state_dir=Path(root),
            routes=[{'id': 'codex-test', 'provider': 'codex', 'profile': profile,
                     'enabled': True, 'trusted': True}],
            runtime_factory=lambda route: runtime,
            route_selector=lambda project_id, task_id: {'route_id': 'codex-test'})
        token = PrincipalStore(self.store).issue('operator', allowed_actions=['*'])['token']
        project = self.projects[0]
        request = {'request_id': str(uuid.uuid4()),
                   'ref': {'product_id': 'prism', 'object_type': 'project', 'object_id': project},
                   'action_id': 'conversation.send', 'params': {'text': 'Do this'},
                   'expected_revision': 1}
        first = controller.submit_action(request, token)
        self.assertEqual(first['status'], 'accepted', first)
        self.assertEqual(controller.submit_action(request, token)['operation_id'], first['operation_id'])
        self.assertEqual(runtime.starts, 1)
        with self.store.connect() as db:
            active = db.execute('SELECT active_attempt_id FROM native_sessions WHERE runtime=? AND native_session_id=?',
                                ('codex', thread)).fetchone()
        self.assertEqual(active['active_attempt_id'], first['operation_id'])
        with self.assertRaises(ValueError):
            controller.submit_action({**request, 'params': {'text': 'Different', 'route_id': 'codex-test'}}, token)
        page = controller.read_timeline(project, token=token)
        self.assertEqual([(m['text'], m['observed_state']) for m in page['messages']], [('Do this', 'submitted')])
        self.assertEqual(controller.result(first['operation_id'], token)['state'], 'observed')
        self.assertEqual(controller.read_timeline(project, token=token)['messages'][0]['observed_state'], 'completed')
        self.conversation.bind_session(project, {'runtime': 'codex', 'route_id': 'codex-test',
            'profile_scope': profile, 'native_session_id': thread, 'workspace': root}, self.sources[0])
        followup = {**request, 'request_id': str(uuid.uuid4()), 'params': {'text': 'Next'},
                    'expected_revision': 2}
        second = controller.submit_action(followup, token)
        self.assertEqual(second['status'], 'accepted')
        self.assertEqual(runtime.resumes, 1)
        self.assertEqual(controller.result(second['operation_id'], token)['state'], 'observed')
        with self.store.connect() as db:
            session = db.execute('SELECT active_attempt_id FROM native_sessions WHERE runtime=? AND native_session_id=?',
                                 ('codex', thread)).fetchone()
        self.assertIsNone(session['active_attempt_id'])

    def test_send_without_native_route_is_rejected_without_launch(self):
        controller = PrismController(self.store, state_dir=Path(self.tmp.name).resolve(),
            routes=[], runtime_factory=lambda route: None)
        token = PrincipalStore(self.store).issue('operator', allowed_actions=['*'])['token']
        project = self.projects[0]
        request = {'request_id': str(uuid.uuid4()),
                   'ref': {'product_id': 'prism', 'object_type': 'project', 'object_id': project},
                   'action_id': 'conversation.send', 'params': {'text': 'Hello'},
                   'expected_revision': 1}
        self.assertEqual(controller.submit_action(request, token)['status'], 'rejected')
        self.assertEqual(controller.read_timeline(project, token=token)['messages'][0]['observed_state'], 'rejected')

    def test_worker_cannot_impersonate_user_send(self):
        controller = PrismController(self.store, state_dir=Path(self.tmp.name).resolve(),
            routes=[], runtime_factory=lambda route: None)
        principals = PrincipalStore(self.store)
        worker = principals.issue('worker', project_id=self.projects[0], generation=1,
            session_id='worker-a', allowed_actions=['conversation.send'])['token']
        operator = principals.issue('operator', allowed_actions=['*'])['token']
        request = {'request_id': str(uuid.uuid4()),
                   'ref': {'product_id': 'prism', 'object_type': 'project', 'object_id': self.projects[0]},
                   'action_id': 'conversation.send', 'params': {'text': 'Pretend to be user'},
                   'expected_revision': 1}
        with self.assertRaisesRegex(ValueError, 'worker action is restricted'):
            controller.submit_action(request, worker)
        self.assertEqual(controller.read_timeline(self.projects[0], token=operator)['messages'], [])

    def test_pre_effect_rejection_revokes_scoped_chat_credential(self):
        root = str(Path(self.tmp.name).resolve())
        profile = str(Path(root) / 'profile')
        Path(profile).mkdir()
        class Runtime:
            credential = None
            path = None
            def start(self, packet):
                self.path = Path(packet['principal_file'])
                self.credential = self.path.read_text()
                return {'external_effect': False, 'state': 'failed',
                        'reason': 'native route rejected before execution'}
        runtime = Runtime()
        controller = PrismController(self.store, state_dir=Path(root),
            routes=[{'id': 'codex-test', 'provider': 'codex', 'profile': profile,
                     'enabled': True, 'trusted': True}], runtime_factory=lambda route: runtime)
        token = PrincipalStore(self.store).issue('operator', allowed_actions=['*'])['token']
        request = {'request_id': str(uuid.uuid4()),
                   'ref': {'product_id': 'prism', 'object_type': 'project', 'object_id': self.projects[0]},
                   'action_id': 'conversation.send',
                   'params': {'text': 'Do this', 'route_id': 'codex-test'}, 'expected_revision': 1}
        self.assertEqual(controller.submit_action(request, token)['status'], 'rejected')
        self.assertFalse(runtime.path.exists())
        with self.assertRaises(ValueError):
            PrincipalStore(self.store).authenticate(runtime.credential)

    def test_unknown_native_acknowledgement_never_resends(self):
        class Runtime:
            starts = 0
            def start(self, packet):
                self.starts += 1
                raise TimeoutError('ack lost after possible native effect')
        runtime = Runtime()
        profile = str(Path(self.tmp.name).resolve() / 'profile')
        Path(profile).mkdir()
        controller = PrismController(self.store, state_dir=Path(self.tmp.name).resolve(),
            routes=[{'id': 'codex-test', 'provider': 'codex', 'profile': profile,
                     'enabled': True, 'trusted': True}], runtime_factory=lambda route: runtime)
        token = PrincipalStore(self.store).issue('operator', allowed_actions=['*'])['token']
        request = {'request_id': str(uuid.uuid4()),
                   'ref': {'product_id': 'prism', 'object_type': 'project', 'object_id': self.projects[0]},
                   'action_id': 'conversation.send', 'params': {'text': 'Do this', 'route_id': 'codex-test'},
                   'expected_revision': 1}
        self.assertEqual(controller.submit_action(request, token)['status'], 'unknown')
        self.assertEqual(controller.submit_action(request, token)['status'], 'unknown')
        self.assertEqual(runtime.starts, 1)
        blocked = controller.submit_action({**request, 'request_id': str(uuid.uuid4())}, token)
        self.assertEqual(blocked['status'], 'rejected')
        self.assertEqual(controller.read_timeline(self.projects[0], token=token)['messages'][-1]['observed_state'],
                         'blocked')

    def test_provider_cards_deduplicate_routes_and_ignore_unknown_cli(self):
        routes = [
            {'id': 'codex-a', 'provider': 'codex', 'enabled': True, 'trusted': True},
            {'id': 'codex-b', 'provider': 'codex', 'enabled': True, 'trusted': True},
            {'id': 'unknown-cli', 'provider': 'unknown', 'enabled': False},
        ]
        controller = PrismController(self.store, state_dir=Path(self.tmp.name).resolve(),
            routes=routes, health_probe={'codex-a': {'state': 'unknown', 'availability': 'unknown'},
                                         'codex-b': {'state': 'ready', 'availability': 'available',
                                                      'identity_verified': True}})
        token = PrincipalStore(self.store).issue('operator', allowed_actions=['*'])['token']
        snapshot = controller.project_snapshot(self.projects[0], token)
        providers = snapshot['data']['providers']
        self.assertEqual([item['provider'] for item in providers],
                         ['codex', 'codex', 'claude', 'antigravity'])
        self.assertEqual(providers[0]['availability'], 'unknown')
        self.assertEqual(providers[1]['availability'], 'available')
        self.assertEqual(len(snapshot['data']['routes']), 3)

    def test_unknown_codex_send_recovers_exact_turn_without_relaunch(self):
        root = str(Path(self.tmp.name).resolve())
        profile = str(Path(root) / 'profile')
        Path(profile).mkdir()
        thread = str(uuid.uuid4())
        turn = str(uuid.uuid4())
        handle = {'runtime': 'codex', 'profile': profile, 'workspace': root,
                  'route_id': 'codex-test', 'native_session_id': thread,
                  'thread_id': thread, 'turn_id': turn, 'read_only': True}

        class Runtime:
            starts = 0
            def start(self, packet):
                self.starts += 1
                folder = Path(root) / 'native-commands'
                folder.mkdir(mode=0o700)
                journal = folder / (packet['command_id'] + '.json')
                journal.write_text(json.dumps({
                    'command_id': packet['command_id'], 'route_id': 'codex-test',
                    'workspace': root, 'read_only': True,
                    'client_user_message_id': packet['command_id'],
                    'prompt_hash': hashlib.sha256(packet['prompt'].encode()).hexdigest(),
                    'handle': handle}), encoding='utf-8')
                journal.chmod(0o600)
                raise TimeoutError('native effect may have happened')
            def recover_codex_partial(self, partial, *, prompt_hash, client_user_message_id,
                                      expected_thread_id):
                assert partial['thread_id'] == thread and expected_thread_id is None
                assert len(prompt_hash) == 64 and client_user_message_id
                return {**handle, 'prompt_hash': prompt_hash,
                        'client_user_message_id': client_user_message_id}
            def observe(self, value):
                return {'state': 'completed'}
            def result(self, value):
                return {'state': 'completed', 'output': 'Verified exact turn'}

        runtime = Runtime()
        controller = PrismController(self.store, state_dir=Path(root),
            routes=[{'id': 'codex-test', 'provider': 'codex', 'profile': profile,
                     'enabled': True, 'trusted': True}], runtime_factory=lambda route: runtime)
        token = PrincipalStore(self.store).issue('operator', allowed_actions=['*'])['token']
        request = {'request_id': str(uuid.uuid4()),
                   'ref': {'product_id': 'prism', 'object_type': 'project', 'object_id': self.projects[0]},
                   'action_id': 'conversation.send',
                   'params': {'text': 'Recover me', 'route_id': 'codex-test'}, 'expected_revision': 1}
        sent = controller.submit_action(request, token)
        self.assertEqual(sent['status'], 'unknown')
        result = controller.result(sent['operation_id'], token)
        self.assertEqual(result['state'], 'observed')
        self.assertEqual(runtime.starts, 1)
        self.assertEqual(controller.read_timeline(self.projects[0], token=token)['messages'][0]['observed_state'],
                         'completed')

    def test_unknown_claude_resume_recovers_one_exact_native_turn_without_resending(self):
        root = str(Path(self.tmp.name).resolve())
        profile = Path(root) / 'claude-profile'
        profile.mkdir()
        session = str(uuid.uuid4())
        prior = {'runtime': 'claude', 'profile': str(profile), 'workspace': root,
                 'route_id': 'claude-test', 'native_session_id': session,
                 'execution_id': 'previous-user', 'read_only': True,
                 'process_start_identity': {'pid': 101, 'started_at': 1790590000000}}
        history = profile / 'projects' / 'workspace' / f'{session}.jsonl'
        history.parent.mkdir(parents=True)

        class Runtime:
            starts = 0
            resumes = 0

            def start(self, packet):
                self.starts += 1
                return {'state': 'running', 'handle': prior}

            def resume(self, previous, packet):
                self.resumes += 1
                self.partial = {**previous, 'process_start_identity':
                                {'pid': 202, 'started_at': 1790596830628}}
                self.partial.pop('execution_id')
                rows = [
                    {'type': 'user', 'sessionId': session, 'cwd': root,
                     'uuid': 'new-user', 'timestamp': '2026-09-28T12:00:30.875Z',
                     'message': {'content': packet['prompt']}},
                    {'type': 'assistant', 'sessionId': session, 'cwd': root,
                     'uuid': 'new-answer', 'timestamp': '2026-09-28T12:00:31.000Z',
                     'message': {'model': 'claude-sonnet-4-6', 'stop_reason': 'end_turn',
                                 'content': [{'type': 'text', 'text': 'Verified answer'}]}},
                ]
                history.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')
                journal_dir = Path(root) / 'native-commands'
                journal_dir.mkdir(mode=0o700, exist_ok=True)
                self.journal = journal_dir / (packet['command_id'] + '.json')
                self.journal.write_text(json.dumps({
                    'command_id': packet['command_id'], 'route_id': 'claude-test',
                    'workspace': root, 'read_only': True,
                    'phase': 'resume_identity_unverified',
                    'client_user_message_id': packet['command_id'],
                    'prompt_hash': hashlib.sha256(packet['prompt'].encode()).hexdigest(),
                    'handle': self.partial}), encoding='utf-8')
                self.journal.chmod(0o600)
                return {'state': 'needs_reconcile', 'handle': None, 'observed': True}

            def observe(self, handle):
                return {'state': 'completed'}

            def result(self, handle):
                return {'state': 'completed', 'output': 'Verified answer'}

        runtime = Runtime()
        controller = PrismController(self.store, state_dir=Path(root),
            routes=[{'id': 'claude-test', 'provider': 'claude', 'profile': str(profile),
                     'model': 'claude-sonnet-4-6', 'enabled': True, 'trusted': True}],
            runtime_factory=lambda route: runtime)
        token = PrincipalStore(self.store).issue('operator', allowed_actions=['*'])['token']
        project = self.projects[0]
        request = {'request_id': str(uuid.uuid4()),
                   'ref': {'product_id': 'prism', 'object_type': 'project', 'object_id': project},
                   'action_id': 'conversation.send', 'params': {'text': 'First', 'route_id': 'claude-test'},
                   'expected_revision': 1}
        first = controller.submit_action(request, token)
        self.assertEqual(controller.result(first['operation_id'], token)['state'], 'observed')
        self.conversation.bind_session(project, {'runtime': 'claude', 'route_id': 'claude-test',
            'profile_scope': str(profile), 'native_session_id': session, 'workspace': root}, self.sources[0])
        followup = {**request, 'request_id': str(uuid.uuid4()), 'expected_revision': 2,
                    'params': {'text': 'Recover Claude', 'route_id': 'claude-test'}}
        sent = controller.submit_action(followup, token)
        self.assertEqual(sent['status'], 'unknown')
        journal = json.loads(runtime.journal.read_text())
        runtime.journal.write_text(json.dumps({**journal, 'prompt_hash': hashlib.sha256(b'wrong').hexdigest()}))
        self.assertEqual(controller.result(sent['operation_id'], token)['state'], 'unknown')
        runtime.journal.write_text(json.dumps(journal))
        self.assertEqual(controller.result(sent['operation_id'], token)['state'], 'observed')
        self.assertEqual((runtime.starts, runtime.resumes), (1, 1))
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM prism_messages WHERE command_id=?',
                                        (sent['operation_id'],)).fetchone()[0], 1)


if __name__ == '__main__':
    unittest.main()
