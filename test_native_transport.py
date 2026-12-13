"""Exercise the real installed WebSocket transport over a private Unix socket."""
import importlib.util
import json
from pathlib import Path
import tempfile
import threading
import unittest

from native_runtime import NativeRuntime


@unittest.skipUnless(importlib.util.find_spec('websockets'), 'run with the service Python containing websockets')
class NativeTransportTests(unittest.TestCase):
    def test_unix_websocket_correlates_response_after_notification(self):
        from websockets.sync.server import unix_serve
        with tempfile.TemporaryDirectory() as temporary:
            socket_path = str(Path(temporary) / 'control.sock')
            seen = []

            def handler(connection):
                for raw in connection:
                    message = json.loads(raw)
                    seen.append(message['method'])
                    if 'id' in message:
                        connection.send(json.dumps({'method': 'thread/notification',
                                                    'params': {'threadId': 'unrelated-thread', 'turnId': 'unrelated-turn'}}))
                        result = {'codexHome': temporary} if message['method'] == 'initialize' else {'ok': True}
                        connection.send(json.dumps({'id': message['id'], 'result': result}))

            with unix_serve(handler, socket_path, compression=None) as server:
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                runtime = NativeRuntime({'id': 'local', 'provider': 'codex', 'executable': '/bin/false',
                                         'profile': temporary, 'model': 'example-codex-model-a', 'effort': 'medium',
                                         'daemon_socket': socket_path})
                events, malformed = runtime._codex_rpc([('account/read', {'refreshToken': False})])
                server.shutdown()
                thread.join(2)
            self.assertFalse(malformed)
            self.assertEqual(seen, ['initialize', 'initialized', 'account/read'])
            self.assertEqual(sum('result' in e for e in events), 2)
            self.assertTrue(all('id' in event and 'method' not in event for event in events))


if __name__ == '__main__':
    unittest.main()
