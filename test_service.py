import json
from pathlib import Path
import tempfile
import threading
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from service import Connection, make_server
from board import Store
from attempts import Attempts


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.server = make_server(self.root)
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.start()
        self.token = (self.root / 'access-token').read_text()

    def tearDown(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()
        self.temp.cleanup()

    def request(self, method, path, data=None, authorized=True, origin=None):
        headers = {'Authorization': 'Bearer ' + self.token} if authorized else {}
        if origin:
            headers['Origin'] = origin
        connection = Connection(self.root / 'orchid.sock')
        try:
            connection.request(method, path, json.dumps(data) if data else None, headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def test_auth_and_no_browser_origin(self):
        self.assertEqual(self.request('GET', '/health', authorized=False)[0], 403)
        self.assertEqual(self.request('GET', '/health', origin='https://untrusted.example')[0], 403)
        self.assertFalse(self.request('GET', '/health')[1]['dispatch_enabled'])

    def test_provider_inventory_requires_auth_and_isolates_unknown_route(self):
        with patch('provider_health.HealthCache.get', side_effect=lambda p:{'provider':p,'state':'unknown' if p=='antigravity' else 'ready'}) as probe:
            self.assertEqual(self.request('GET','/providers',authorized=False)[0],403)
            probe.assert_not_called()
            status, data=self.request('GET','/providers')
            self.assertEqual(status,200)
            self.assertEqual([p['state'] for p in data['providers']],['ready','ready','unknown'])

    def test_submit_survives_client_disconnect_without_duplicate(self):
        packet = {'key': 'one', 'task': 'fixture only', 'workspace': str(self.root)}
        status, first = self.request('POST', '/jobs', packet)
        self.assertEqual(status, 200)
        self.assertFalse(first['execution_started'])
        self.assertEqual(self.request('POST', '/jobs', packet)[1]['job_id'], first['job_id'])
        self.assertEqual(len(self.request('GET', '/jobs')[1]['jobs']), 1)
        self.assertEqual(self.request('POST', '/jobs', {**packet, 'task': 'changed'})[0], 400)
        self.assertEqual(len(self.request('GET', '/events?after=0')[1]['events']), 1)
        store=Store(self.root/'state.sqlite')
        token=store.claim(first['job_id'],'fixture')
        store.mark_running(first['job_id'],token,'antigravity','fixture-native')
        self.assertEqual(self.request('POST','/jobs',packet)[1]['state'],'running')

    def test_second_server_cannot_replace_socket(self):
        with self.assertRaises(ValueError):
            make_server(self.root)
        self.assertEqual(self.request('GET', '/health')[0], 200)

    def test_disabled_policy_needs_no_provider_dispatch_fields(self):
        self.server.shutdown(); self.thread.join(); self.server.server_close()
        self.server = make_server(self.root, {'enabled': False, 'monitor_enabled': False})
        self.thread = threading.Thread(target=self.server.serve_forever); self.thread.start()
        self.assertFalse(self.request('GET', '/health')[1]['dispatch_enabled'])

    def test_prism_keeps_explicit_routes_and_wires_observational_discovery(self):
        self.server.shutdown(); self.thread.join(); self.server.server_close()
        route = {
            'id': 'explicit-route', 'provider': 'codex', 'executable': '/bin/echo',
            'profile': '/tmp/explicit-profile', 'model': 'example-codex-model-a',
            'effort': 'medium', 'enabled': False, 'capabilities': ['read'],
        }
        self.server = make_server(
            self.root, {'enabled': False, 'routes': [route], 'runtime_discovery_interval': 3600},
            prism=True, runtime_factory=lambda _route: None,
        )
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.start()
        self.assertEqual(list(self.server.prism_api.routes), ['explicit-route'])
        self.assertIsNotNone(self.server.runtime_discovery)
        self.assertEqual(self.server.runtime_discovery.interval, 3600.0)


class ProcessRecoveryTests(unittest.TestCase):
    def test_killed_service_recovers_socket_and_keeps_dispatch_intent(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            store = Store(root / 'state.sqlite')
            job = store.submit('recovery', 'fixture no provider calls', str(root))
            token = store.claim(job, 'fixture-owner')
            attempt = Attempts(store).prepare(job, token, 'intent-1', 'hash-1', 'antigravity', 'flash-high')
            argv = [sys.executable, str(Path(__file__).with_name('service.py')), '--state-dir', str(root)]

            def start():
                child = subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                deadline = time.monotonic() + 8
                while time.monotonic() < deadline:
                    if child.poll() is not None:
                        output = child.communicate()[1]
                        self.fail(output.decode()[:500])
                    try:
                        access = (root / 'access-token').read_text()
                        connection = Connection(root / 'orchid.sock')
                        try:
                            connection.request('GET', '/health', headers={'Authorization': 'Bearer ' + access})
                            response = connection.getresponse()
                            response.read()
                            if response.status == 200:
                                return child
                        finally:
                            connection.close()
                    except (OSError, ValueError):
                        pass
                    time.sleep(0.05)
                child.kill(); child.communicate()
                self.fail('service did not become ready')

            first = start()
            first.kill(); first.communicate(timeout=5)
            second = start()
            try:
                connection = Connection(root / 'orchid.sock')
                try:
                    connection.request('GET', '/attempts', headers={'Authorization': 'Bearer ' + (root / 'access-token').read_text()})
                    response = connection.getresponse()
                    data = json.loads(response.read())
                    self.assertEqual(response.status, 200)
                    self.assertEqual(len(data['attempts']), 1)
                    self.assertEqual(data['attempts'][0]['id'], attempt['id'])
                    self.assertEqual(data['attempts'][0]['state'], 'dispatching')
                finally:
                    connection.close()
            finally:
                second.terminate(); second.communicate(timeout=5)


if __name__ == '__main__':
    unittest.main()
