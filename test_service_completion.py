import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
import uuid
from unittest.mock import patch

from orchid_mcp import BackendClient, BackendError
from prism_conversation import ConversationStore
from service import Connection, make_server


class PrismServiceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name).resolve()
        self.state = self.root / 'state'
        self.state.mkdir(mode=0o700)
        self.workspace = self.root / 'workspace'
        self.workspace.mkdir()
        self.server = make_server(self.state, prism=True,
                                  dispatch_policy={'enabled': False, 'routes': []},
                                  runtime_factory=lambda _route: None)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.client = BackendClient(self.state)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.temporary.cleanup()

    def test_goal_manager_reuses_monitor_extra_poll(self):
        state = self.root / 'manager-state'
        state.mkdir(mode=0o700)
        route = {'id': 'disabled-fixture', 'provider': 'codex', 'executable': '/bin/echo',
                 'profile': str(self.root / 'profile'), 'model': 'fixture-model',
                 'effort': 'medium', 'enabled': False, 'capabilities': ['read']}
        server = make_server(state, prism=True,
            dispatch_policy={'enabled': True, 'routes': [route], 'monitor_enabled': True},
            runtime_factory=lambda _route: None)
        try:
            self.assertIsNotNone(server.monitor)
            self.assertIs(server.monitor.extra_poll.__self__, server.prism_api)
            result = server.monitor.extra_poll()
            self.assertEqual(result['state'], 'completed')
            self.assertEqual(result['goal']['opened'], 0)
        finally:
            server.server_close()

    def create(self, name='Project', workspace=None):
        catalog = self.client.request('GET', '/prism/snapshot')
        request = {'request_id': str(uuid.uuid4()), 'ref': catalog['ref'], 'action_id': 'project.create',
                   'params': {'name': name, 'workspace': str(workspace or self.workspace)},
                   'expected_revision': catalog['revision']}
        result = self.client.request('POST', '/prism/actions', request)
        operation = self.client.request('GET', '/prism/result?operation_id=' + result['operation_id'])
        return operation['result']['project_id'], request, result

    def raw(self, path, body, token, **headers):
        connection = Connection(self.state / 'orchid.sock')
        try:
            payload = json.dumps(body).encode()
            connection.request('POST', path, payload, {'Authorization': 'Bearer ' + token,
                               'Content-Type': 'application/json', **headers})
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def raw_get(self, path, token=None):
        connection = Connection(self.state / 'orchid.sock')
        try:
            headers = {'Authorization': 'Bearer ' + token} if token else {}
            connection.request('GET', path, headers=headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def test_real_catalog_creation_replay_and_second_project(self):
        first, request, result = self.create()
        self.assertEqual(self.client.request('POST', '/prism/actions', request), result)
        second_workspace = self.root / 'second'
        second_workspace.mkdir()
        second, _, _ = self.create('Second', second_workspace)
        self.assertNotEqual(first, second)
        self.assertEqual(len(self.client.request('GET', '/prism/snapshot')['data']['projects']), 2)
        snapshot = self.client.request('GET', '/prism/snapshot?project_id=' + first)
        self.assertEqual(snapshot['data']['project']['uri'], 'prism://project/' + first)
        status = self.client.request('GET', '/prism/status')
        self.assertEqual(status['products'], {'orchid': '0.0.1', 'prism': '0.0.1'})
        self.assertEqual(status['schema_version'], 6)

    def test_authenticated_timeline_pages_and_reports_latest_message(self):
        project, _, _ = self.create()
        conversation = ConversationStore(self.server.prism_api.store)
        conversation.append(project, {'kind': 'user', 'author_kind': 'user', 'author_display': 'User',
                                      'text': 'First message', 'observed_state': 'completed'})
        conversation.append(project, {'kind': 'assistant', 'author_kind': 'owner', 'author_display': 'Project owner',
                                      'text': 'Actual latest reply', 'observed_state': 'completed'})
        path = f'/prism/timeline?project_id={project}&after=0&limit=1'
        status, _ = self.raw_get(path)
        self.assertEqual(status, 403)
        page = self.client.request('GET', path)
        self.assertFalse(page['has_more'])
        self.assertTrue(page['has_older'])
        self.assertEqual(page['messages'][0]['text'], 'Actual latest reply')
        self.assertEqual(page['latest_message']['text'], 'Actual latest reply')
        older = self.client.request('GET', path + '&before=' + str(page['previous_cursor']))
        self.assertEqual(older['messages'][0]['text'], 'First message')
        with self.assertRaises(BackendError):
            self.client.request('GET', f'/prism/timeline?project_id={project}&after=0&limit=101')

    def test_task_mutation_uses_revision_and_retains_replay(self):
        project, _, _ = self.create()
        snapshot = self.client.request('GET', '/prism/snapshot?project_id=' + project)
        request = {'request_id': str(uuid.uuid4()), 'ref': snapshot['ref'], 'action_id': 'task.create',
                   'params': {'title': '<script>literal source</script>'}, 'expected_revision': snapshot['revision']}
        result = self.client.request('POST', '/prism/actions', request)
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(self.client.request('POST', '/prism/actions', request), result)
        value = self.client.request('GET', '/prism/snapshot?project_id=' + project)
        self.assertEqual(len(value['data']['tasks']), 1)
        self.assertEqual(value['data']['tasks'][0]['title'], request['params']['title'])
        stale = {**request, 'request_id': str(uuid.uuid4())}
        with self.assertRaises(BackendError):
            self.client.request('POST', '/prism/actions', stale)

    def test_worker_credential_cannot_open_operator_panel_or_use_legacy_mutators(self):
        project, _, _ = self.create()
        issued = self.server.prism_api.principals.issue('worker', project_id=project, generation=1,
                                                       allowed_actions=['project.read'])
        token_file = self.state / 'worker-principal'
        token_file.write_text(issued['token'])
        token_file.chmod(0o600)
        worker = BackendClient(self.state, principal_file=token_file)
        self.assertEqual(worker.request('GET', '/prism/snapshot?project_id=' + project)['ref']['object_id'], project)
        status, _ = self.raw('/prism/open', {'project_id': project}, issued['token'])
        self.assertEqual(status, 403)
        status, _ = self.raw('/jobs', {'key': 'bad', 'task': 'bad', 'workspace': str(self.workspace)}, issued['token'])
        self.assertEqual(status, 403)
        token_file.unlink()
        with self.assertRaisesRegex(BackendError, 'invalid auth'):
            worker.request('GET', '/prism/snapshot?project_id=' + project)

    def test_private_api_rejects_browser_origins_and_legacy_write_bypass(self):
        token = (self.state / 'access-token').read_text()
        status, _ = self.raw('/prism/open', {}, token, Origin='http://foreign.example')
        self.assertEqual(status, 403)
        status, _ = self.raw('/jobs', {'key': 'bypass', 'task': 'no', 'workspace': str(self.workspace)}, token)
        self.assertEqual(status, 409)
        self.assertEqual(self.client.request('GET', '/jobs')['jobs'], [])

    def test_existing_service_lock_prevents_schema_upgrade(self):
        state = self.root / 'legacy'
        state.mkdir(mode=0o700)
        legacy = make_server(state)
        try:
            with self.assertRaisesRegex(ValueError, 'another Orchid service'):
                make_server(state, prism=True, dispatch_policy={'enabled': False, 'routes': []},
                            runtime_factory=lambda _route: None)
            db = sqlite3.connect(state / 'state.sqlite')
            try:
                self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 1)
            finally:
                db.close()
        finally:
            legacy.server_close()

    def test_discovery_reaches_api_and_runtime_registry_without_running_unknown_cli(self):
        server = make_server(self.root / 'discovery', prism=True,
                             dispatch_policy={'enabled': False, 'routes': [], 'allow_auto_discovery': True})
        try:
            api = server.prism_api
            known = {'id': 'new-codex', 'provider': 'codex', 'executable': '/bin/false',
                     'profile': str(self.workspace), 'model': 'example-codex-model-a', 'effort': 'medium',
                     'enabled': True, 'trusted': True, 'autostart_allowed': True}
            unknown = {'id': 'unknown:agent', 'provider': 'unknown', 'executable': '/bin/false'}
            with patch.object(server.runtime_discovery, 'snapshot', return_value={'records': [known, unknown]}):
                records = {r['id']: r for r in api.route_records()}
            self.assertIn('new-codex', api.routes)
            self.assertEqual(api.runtime_factory('new-codex').route['profile'], str(self.workspace))
            self.assertFalse(records['unknown:agent']['enabled'])
            self.assertNotIn('unknown:agent', api.routes)
            self.assertIn('new-codex', api.controller.native_sources.routes)
        finally:
            server.server_close()


if __name__ == '__main__':
    unittest.main()
