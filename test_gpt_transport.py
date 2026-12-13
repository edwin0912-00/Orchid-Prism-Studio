import io
from pathlib import Path
from unittest.mock import Mock, patch
import unittest
from test_gpt_quota import gpt_cli


class GptTransportTests(unittest.TestCase):
    def test_timeout_stops_owned_process_and_closes_pipes(self):
        process=Mock(stdin=io.BytesIO(),stdout=io.BytesIO())
        with patch.object(gpt_cli,'require_login'), patch.object(gpt_cli,'bridge_env',return_value={}), \
             patch.object(gpt_cli.subprocess,'Popen',return_value=process), \
             patch.object(gpt_cli.select,'select',return_value=([],[],[])):
            with self.assertRaises(gpt_cli.BridgeError):gpt_cli.read_status(Path('/fixture'))
        process.terminate.assert_called_once()
        process.wait.assert_called_once()
        self.assertTrue(process.stdin.closed and process.stdout.closed)

    def test_api_environment_cannot_override_subscription_profile(self):
        overrides={'OPENAI_API_KEY':'private-value','CODEX_API_KEY':'another-value','OPENAI_BASE_URL':'https://fixture.invalid'}
        with patch.dict(gpt_cli.os.environ,overrides):
            child=gpt_cli.bridge_env(Path('/fixture'))
            self.assertTrue(all(name not in child for name in overrides))
            self.assertEqual(child['CODEX_HOME'],'/fixture')
            self.assertTrue(all(gpt_cli.os.environ[name]==value for name,value in overrides.items()))


if __name__ == '__main__':unittest.main()
