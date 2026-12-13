"""Private HTTP and installed MCP reads for Prism runtime cards."""

import asyncio
import importlib.util
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
import uuid

from orchid_mcp import BackendClient, BackendError, _monitor_snapshot
from prism_conversation import ConversationStore
from service import make_server


class RuntimeMCPTests(unittest.TestCase):
    def test_monitor_does_not_repeat_bulk_history_and_keeps_all_lanes(self):
        value = {'lane_overview': [{'id': str(i)} for i in range(200)],
                 'selected_lane': {'id': 'one', 'events': [{'text': 'Read: completed'}]},
                 'sessions': [{'id': 'one', 'observed_turn_count': 5,
                               'lanes': [{'text': 'private-history ' * 8000}]}],
                 'observations': [{'text': 'old event ' * 8000}]}
        compact = _monitor_snapshot(value)
        self.assertEqual(len(compact['lane_overview']), 200)
        self.assertEqual(compact['selected_lane'], value['selected_lane'])
        self.assertEqual(compact['sessions'][0]['observed_turn_count'], 5)
        self.assertEqual(compact['observations'], [])
        self.assertLess(len(json.dumps(compact)), 5000)
        self.assertTrue(value['observations'])
        self.assertIn('lanes', value['sessions'][0])

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name).resolve()
        self.state = root / 'state'
        self.state.mkdir(mode=0o700)
        workspace = root / 'project'
        workspace.mkdir()
        self.server = make_server(self.state, prism=True,
                                  dispatch_policy={'enabled': False, 'routes': []},
                                  runtime_factory=lambda _route: None)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (self.server.shutdown(), self.server.server_close(), thread.join(timeout=5)))
        self.client = BackendClient(self.state)
        catalog = self.client.request('GET', '/prism/snapshot')
        request = {'request_id': str(uuid.uuid4()), 'ref': catalog['ref'],
                   'action_id': 'project.create', 'expected_revision': catalog['revision'],
                   'params': {'name': 'Runtime fixture', 'workspace': str(workspace)}}
        created = self.client.request('POST', '/prism/actions', request)
        self.project = self.client.request('GET', '/prism/result?operation_id=' +
                                           created['operation_id'])['result']['project_id']
        ConversationStore(self.server.prism_api.store).append(self.project, {
            'kind': 'assistant', 'author_kind': 'owner', 'author_display': 'Codex',
            'text': 'Native activity', 'observed_state': 'completed',
            'native_session_id': 'native-fixture', 'native_turn_id': 'turn-1'})
        ConversationStore(self.server.prism_api.store).append(self.project, {
            'kind': 'assistant', 'author_kind': 'worker', 'author_display': 'Child',
            'text': 'Checking source', 'observed_state': 'running',
            'native_session_id': 'native-fixture', 'native_turn_id': 'turn-1',
            'native_child_id': 'child-fixture'})

    def test_private_runtime_read_is_bounded_authorized_and_non_mutating(self):
        path = (f'/prism/runtime?project_id={self.project}'
                '&after_message=0&after_event=0')
        with self.server.prism_api.store.connect() as db:
            before = db.execute('SELECT count(*) FROM external_commands').fetchone()[0]
        result = self.client.request('GET', path)
        self.assertEqual(result['project_id'], self.project)
        self.assertEqual(result['sessions'][0]['observed_turn_count'], 1)
        self.assertEqual(result['session_offset'], 0)
        lane_id = result['lane_overview'][0]['id']
        focused = self.client.request('GET', path + '&selected_lane_id=' + lane_id)
        self.assertEqual(focused['selected_lane']['id'], lane_id)
        self.assertEqual(focused['selected_lane']['events'][0]['text'], 'Checking source')
        self.assertEqual(self.client.request('GET', path + '&session_offset=1')['sessions'], [])
        with self.server.prism_api.store.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM external_commands').fetchone()[0], before)
        for invalid in ('-1', 'true', ' 1', '9' * 19):
            with self.subTest(invalid=invalid), self.assertRaises(BackendError):
                self.client.request('GET', path.replace('after_message=0', 'after_message=' + invalid))
        with self.assertRaises(BackendError):
            self.client.request('GET', path + '&session_offset=256')
        with self.assertRaises(BackendError):
            self.client.request('GET', path + '&selected_lane_id=worker:invalid')
        foreign = str(uuid.uuid4())
        with self.assertRaises(BackendError):
            self.client.request('GET', path.replace(self.project, foreign))
        worker = self.server.prism_api.principals.issue('worker', project_id=self.project,
            generation=1, allowed_actions=['source.read'])
        credential = self.state / 'restricted-worker-token'
        credential.write_text(worker['token'])
        credential.chmod(0o600)
        scoped = BackendClient(self.state, principal_file=credential)
        with self.assertRaises(BackendError):
            scoped.request('GET', path)

    def test_verified_attempt_source_is_attached_once_without_resending_model_work(self):
        api = self.server.prism_api
        calls = []

        class Sources:
            def attach(_self, project_id, uri, route_id, token):
                principal = api.principals.authorize(token, 'source.attach', project_id)
                self.assertEqual(principal['role'], 'owner')
                calls.append((project_id, uri, route_id))
                with api.store.connect() as db:
                    db.execute('''INSERT INTO prism_context_sources
                        (id,project_id,kind,location,availability,observed_at)
                        VALUES(?,?,'conversation',?,'available',1)''',
                        (str(uuid.uuid4()), project_id, uri))

        api.controller.native_sources = Sources()
        expected = []
        for runtime, field, prefix in (('codex', 'native_session_id', 'codex://threads/'),
                                       ('claude', 'native_session_id', 'claude://sessions/'),
                                       ('antigravity', 'conversation_id', 'antigravity://conversations/')):
            native_id = str(uuid.uuid4())
            handle = {'runtime': runtime, field: native_id, 'route_id': runtime + '-qa'}
            api.controller._attach_attempt_source(self.project, handle)
            api.controller._attach_attempt_source(self.project, handle)
            expected.append((self.project, prefix + native_id, runtime + '-qa'))
        api.controller._attach_attempt_source(self.project,
            {'runtime': 'antigravity', 'route_id': 'antigravity-qa'})
        self.assertEqual(calls, expected)

    @unittest.skipUnless(importlib.util.find_spec('mcp'), 'requires installed MCP runtime')
    def test_stdio_runtime_tool_uses_same_private_backend(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        import sys

        async def run():
            params = StdioServerParameters(command=sys.executable,
                args=[str(Path(__file__).parent / 'orchid_mcp.py'), '--state-dir', str(self.state),
                      '--product', 'prism'], env={'PYTHONDONTWRITEBYTECODE': '1'})
            async with stdio_client(params) as (reader, writer):
                async with ClientSession(reader, writer) as session:
                    await session.initialize()
                    tools = await session.list_tools()
                    names = {tool.name for tool in tools.tools}
                    self.assertIn('prism_runtime_snapshot', names)
                    result = await session.call_tool('prism_runtime_snapshot',
                                                     {'project_id': self.project})
                    self.assertFalse(result.isError)
                    value = result.structuredContent or json.loads(result.content[0].text)
                    self.assertEqual(value['project_id'], self.project)
                    self.assertEqual(value['sessions'][0]['observed_turn_count'], 1)
                    self.assertTrue(value['history_omitted'])
                    full = await session.call_tool('prism_runtime_snapshot',
                        {'project_id': self.project, 'include_history': True})
                    self.assertNotIn('history_omitted', full.structuredContent)
                    self.assertIn('lanes', full.structuredContent['sessions'][0])
                    lane_id = value['lane_overview'][0]['id']
                    focused = await session.call_tool('prism_runtime_snapshot',
                        {'project_id': self.project, 'selected_lane_id': lane_id})
                    self.assertFalse(focused.isError)
                    self.assertEqual(focused.structuredContent['selected_lane']['id'], lane_id)
                    page_two = await session.call_tool('prism_runtime_snapshot',
                        {'project_id': self.project, 'session_offset': 1})
                    self.assertFalse(page_two.isError)
                    self.assertEqual(page_two.structuredContent['session_offset'], 1)
        asyncio.run(run())

    @unittest.skipUnless(importlib.util.find_spec('mcp'), 'requires installed MCP runtime')
    def test_panel_keeps_distinct_accounts_and_all_windows(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        import sys

        routes = [
            {'id': 'codex-a-primary', 'provider': 'codex', 'model': 'example-codex-model-a',
             'profile': '/profiles/codex-a', 'enabled': True, 'trusted': True},
            {'id': 'codex-a-alternate', 'provider': 'codex', 'model': 'example-codex-model-b',
             'profile': '/profiles/codex-a', 'enabled': True, 'trusted': True},
            {'id': 'codex-b-primary', 'provider': 'codex', 'model': 'example-codex-model-a',
             'profile': '/profiles/codex-b', 'enabled': True, 'trusted': True},
        ]
        now = time.time()
        health = {}
        for route in routes:
            pool = 'pool-b' if route['id'] == 'codex-b-primary' else 'pool-a'
            health[route['id']] = {'state': 'ready', 'availability': 'available',
                'identity_verified': True, 'account_pool_id': pool,
                'profile_id': route['profile'], 'checked_at': now,
                'quota': {'remaining_percent': 61 if pool == 'pool-a' else 29,
                          'window_minutes': 10080, 'checked_at': now,
                          'resets_at': now + 86400},
                'windows': [
                    {'window_id': 'codex:weekly', 'kind': 'weekly',
                     'remaining': 61 if pool == 'pool-a' else 29,
                     'checked_at': now, 'reset_at': now + 86400,
                     'source': 'Codex CLI'},
                    {'window_id': 'codex:five-hour', 'kind': 'five_hour',
                     'remaining': 42, 'checked_at': now,
                     'reset_at': now + 3600, 'source': 'Codex CLI'},
                ]}
        self.server.prism_api.controller.routes = routes
        self.server.prism_api.controller.health_probe = health
        rejected = str(uuid.uuid4())
        with self.server.prism_api.store.connect() as db:
            db.execute('''INSERT INTO external_commands
                (id,project_id,request_key,payload_hash,action,principal_id,generation,
                 expected_revision,target_id,state,handle_json,result_json,created_at,updated_at)
                VALUES(?,?,?,?,?,'operator',1,1,?,'rejected',NULL,?,?,?)''',
                (rejected, self.project, str(uuid.uuid4()), '0' * 64, 'conversation.send',
                 self.project, json.dumps({'status': 'rejected',
                 'safe_reason': 'active or unknown Claude session cannot resume'}), now, now))
            db.execute('''INSERT INTO prism_project_events
                (project_id,object_type,object_id,event_type,principal_id,generation,
                 revision,payload_json,at)
                VALUES(?,'external_command',?,'external_command.rejected','operator',1,1,'{}',?)''',
                (self.project, rejected, now))

        async def run():
            params = StdioServerParameters(command=sys.executable,
                args=[str(Path(__file__).parent / 'orchid_mcp.py'), '--state-dir', str(self.state),
                      '--product', 'prism'], env={'PYTHONDONTWRITEBYTECODE': '1'})
            async with stdio_client(params) as (reader, writer):
                async with ClientSession(reader, writer) as session:
                    await session.initialize()
                    response = await session.call_tool('prism_panel',
                                                       {'project_id': self.project})
                    self.assertFalse(response.isError)
                    value = response.structuredContent
                    codex = [row for row in value['providers'] if row['provider'] == 'codex']
                    self.assertEqual(len(codex), 3)
                    self.assertEqual({row['account_pool_id'] for row in codex},
                                     {'pool-a', 'pool-b'}, repr(codex))
                    self.assertEqual(len(codex[0]['windows']), 2)
                    self.assertNotIn('/profiles/codex-a', json.dumps(value))
                    self.assertEqual(value['incidents'][0]['operation_id'], rejected)
                    self.assertEqual(value['incidents'][0]['reason'],
                                     'active or unknown Claude session cannot resume')
        asyncio.run(run())


if __name__ == '__main__':
    unittest.main()
