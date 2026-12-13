from pathlib import Path
import tempfile
import unittest
import uuid

from prism_contract import descriptor, native_handle, parse_project_uri, project_uri, readiness_receipt


class PrismContractTests(unittest.TestCase):
    def test_project_links_only_select_exact_identity(self):
        pid = str(uuid.uuid4())
        self.assertEqual(parse_project_uri(project_uri(pid)), pid)
        for uri in ('prism://project/../other', project_uri(pid) + '?execute=true', project_uri(pid) + '#secret',
                    'https://example.com/' + pid, project_uri(pid).upper()):
            with self.subTest(uri=uri), self.assertRaises(ValueError):
                parse_project_uri(uri)

    def test_native_session_is_not_a_cancel_target_without_execution_identity(self):
        codex = {'runtime': 'codex', 'profile': '/profile', 'workspace': '/workspace',
                 'native_session_id': 'thread-1', 'thread_id': 'thread-1'}
        self.assertEqual(native_handle(codex)['thread_id'], 'thread-1')
        for digest in (None, 'a' * 64):
            self.assertEqual(native_handle({**codex, 'executable_sha256': digest})['executable_sha256'], digest)
        with self.assertRaises(ValueError):
            native_handle({**codex, 'executable_sha256': 'not-a-hash'})
        with self.assertRaises(ValueError):
            native_handle(codex, action='cancel')
        self.assertEqual(native_handle({**codex, 'turn_id': 'turn-2'}, action='cancel')['turn_id'], 'turn-2')
        with self.assertRaises(ValueError):
            native_handle({**codex, 'native_session_id': 'another'})
        with self.assertRaises(ValueError):
            native_handle({'runtime': 'unknown-cli', 'profile': '/profile', 'workspace': '/workspace'})

    def test_successor_receipt_binds_route_workspace_source_and_packet(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = str(Path(temporary).resolve())
            receipt = {'handoff_id': 'handoff-1', 'project_id': str(uuid.uuid4()), 'source_generation': 1,
                       'target_route_id': 'codex-configured', 'native_handle': {'runtime': 'codex', 'profile': '/profile',
                       'workspace': root, 'native_session_id': 'thread-1', 'thread_id': 'thread-1', 'route_id': 'codex-configured'},
                       'canonical_workspace': root, 'workspace_revision': 'revision-1', 'packet_hash': 'a' * 64,
                       'source_commit': 'b' * 40, 'read_only_probe_id': 'turn-1', 'read_only_probe_hash': 'c' * 64,
                       'observed_at': 100, 'candidate_principal': 'candidate-1'}
            self.assertEqual(readiness_receipt(receipt), receipt)
            for field, value in (('source_generation', True), ('target_route_id', 'claude'), ('packet_hash', 'wrong')):
                with self.subTest(field=field), self.assertRaises(ValueError):
                    readiness_receipt({**receipt, field: value})

    def test_prism_descriptor_has_five_views_and_versioned_actions(self):
        value = descriptor()
        self.assertEqual(value['product_version'], '0.0.1')
        self.assertEqual([x['screen_id'] for x in value['screens']], ['project', 'execution', 'providers', 'workers', 'github'])
        self.assertIn('handoff.activate', {a['action_id'] for a in value['actions']})


if __name__ == '__main__':
    unittest.main()
