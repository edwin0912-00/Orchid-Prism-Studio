import unittest
from pathlib import Path
from unittest.mock import patch
from native_runtime import lifecycle_command


class NativeRuntimeTests(unittest.TestCase):
    @patch('native_runtime.CODEX_COMPANION', Path('/fixture/codex-companion.mjs'))
    @patch('pathlib.Path.is_file', return_value=True)
    @patch.dict('os.environ', {'PRISM_ANTIGRAVITY_EXECUTABLE': '/configured/provider-runtime'})
    def test_existing_runtimes_and_exact_ids(self, exists):
        agy = lifecycle_command('antigravity', 'status', 'run-1', '/tmp/project')
        self.assertEqual(agy, ['/configured/provider-runtime', 'status', 'run-1'])
        codex = lifecycle_command('codex-companion', 'result', 'job-2', '/tmp/project')
        self.assertIn('codex-companion.mjs', codex[1])
        self.assertEqual(codex[2:], ['result', 'job-2', '--json', '--cwd', '/tmp/project'])

    def test_implicit_ids_and_arbitrary_commands_rejected(self):
        for bad in ('', '--all', 'x\ny', None):
            with self.assertRaises(ValueError):
                lifecycle_command('antigravity', 'status', bad, '/tmp')
        with self.assertRaises(ValueError):
            lifecycle_command('antigravity', 'shell', 'run-1', '/tmp')
        with self.assertRaises(ValueError):
            lifecycle_command('new-bridge', 'status', 'run-1', '/tmp')
