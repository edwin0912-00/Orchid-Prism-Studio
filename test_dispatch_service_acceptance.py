"""Real local HTTP transport, simulated provider replies; no model calls."""
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest

from health import normalize_quota
from service import Connection, make_server


class DispatchServiceAcceptance(unittest.TestCase):
    def test_exact_native_lifecycle_and_no_client_policy_override(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            now = time.time()
            calls = []
            def runner(argv, **kwargs):
                calls.append(argv)
                action = argv[1]
                payload = {'run_id': 'native-fixture', 'status': 'running'}
                if action == 'status': payload['status'] = 'completed'
                if action == 'result': payload.update(status='completed', result='verified fixture response', error=None)
                return subprocess.CompletedProcess(argv, 0, json.dumps(payload), '')
            policy = {'enabled': True, 'monitor_enabled': False, 'executable': '/bin/echo', 'model': 'example-antigravity-model',
                      'health': {'identity_verified': True, 'availability': 'available', 'checked_at': now,
                                 'quota': normalize_quota(10, 10080, now+3600, now, 'fixture')}}
            server = make_server(root, policy, runner)
            thread = threading.Thread(target=server.serve_forever); thread.start()
            token = (root/'access-token').read_text()
            def post(path, data):
                connection = Connection(root/'orchid.sock')
                try:
                    connection.request('POST', path, json.dumps(data), {'Authorization': 'Bearer '+token})
                    response = connection.getresponse()
                    return response.status, json.loads(response.read())
                finally:
                    connection.close()
            try:
                _, job = post('/jobs', {'key': 'fixture', 'task': 'read only fixture', 'workspace': str(root)})
                path = '/jobs/'+job['job_id']+'/start'
                self.assertEqual(post(path, {'model': 'other'})[0], 400)
                self.assertEqual(calls, [])
                status, started = post(path, {})
                self.assertEqual(status, 200)
                attempt = started['attempt']
                self.assertEqual(attempt['native_id'], 'native-fixture')
                self.assertEqual(post(path, {})[0], 200)
                self.assertEqual(len(calls), 1)
                status, finished = post('/attempts/'+attempt['id']+'/observe', {})
                self.assertEqual(status, 200)
                self.assertEqual(finished['attempt']['state'], 'awaiting_review')
                self.assertEqual([argv[1] for argv in calls], ['start', 'status', 'result'])
                self.assertNotIn('owner_token', finished['attempt'])
            finally:
                server.shutdown(); thread.join(); server.server_close()


if __name__ == '__main__':
    unittest.main()
