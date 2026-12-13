from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import subprocess
from runtime_registry import (RuntimeDiscovery, companion_path, checked_command,
                              default_routes, discover_unknown_cli, latest_file)


class RegistryTests(unittest.TestCase):
    def test_numeric_versions_and_missing_payload(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for version in ('2.1.9', '2.1.275', '2.1.300', 'latest'):
                (root / version).mkdir()
                if version != '2.1.300':
                    (root / version / 'cli').touch()
            self.assertEqual(latest_file(root, 'cli'), root / '2.1.275/cli')
            (root / '2.1.275/cli').unlink()
            self.assertEqual(latest_file(root, 'cli'), root / '2.1.9/cli')

    def test_missing_companion_is_explicit(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertIsNone(companion_path(directory))

    def test_timeout_and_missing_binary_are_distinct(self):
        with patch('subprocess.run', side_effect=subprocess.TimeoutExpired('test', 10)):
            self.assertEqual(checked_command(['test'])['state'], 'timeout')
        with patch('subprocess.run', side_effect=FileNotFoundError):
            self.assertEqual(checked_command(['test'])['state'], 'missing')

    def test_packaged_codex_route_preserves_authenticated_profile_and_policy_defaults(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            binary = home / '.local/share/prism/codex-bin/codex'
            binary.parent.mkdir(parents=True)
            binary.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
            binary.chmod(0o755)
            profile = home / '.config/orchid/provider-profiles/codex'
            profile.mkdir(parents=True)
            with patch.dict('os.environ', {'PRISM_CODEX_MODEL': 'example-codex-model-a', 'PRISM_CODEX_EFFORT': 'high'}, clear=False):
                route = next(item for item in default_routes(home) if item['provider'] == 'codex')
            self.assertEqual(route['executable'], str(binary))
            self.assertEqual(route['profile'], str(profile))
            self.assertEqual(route['model'], 'example-codex-model-a')
            self.assertEqual(route['effort'], 'high')

    def test_default_routes_require_explicit_model_configuration(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            with patch.dict('os.environ', {
                'PRISM_CODEX_MODEL': '', 'PRISM_CLAUDE_MODEL': '', 'PRISM_ANTIGRAVITY_MODEL': '',
            }, clear=False):
                routes = default_routes(home)
            self.assertTrue(all(not route['model'] for route in routes))
            self.assertTrue(all(not route['enabled'] for route in routes))
            self.assertTrue(all(not route['autostart_allowed'] for route in routes))
            self.assertTrue(all('model_catalog' not in route for route in routes))

    def test_unknown_cli_listing_never_executes_it(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            binary = home / 'bin' / 'codex-lookalike'
            binary.parent.mkdir()
            binary.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
            binary.chmod(0o755)
            with patch('runtime_registry.checked_command', side_effect=AssertionError('unknown binary executed')):
                records = discover_unknown_cli(home)
            self.assertEqual(records[0]['id'], 'unknown:codex-lookalike')
            self.assertFalse(records[0]['enabled'])
            self.assertFalse(records[0]['autostart_allowed'])

    def test_periodic_reconciliation_is_observational_and_bounded(self):
        calls = []

        def discover(home, manifest=None):
            calls.append((home, manifest))
            return [{'id': 'unknown:fixture', 'provider': 'unknown', 'enabled': False,
                     'autostart_allowed': False}]

        now = [100.0]
        registry = RuntimeDiscovery('/tmp', interval=10, discover=discover, clock=lambda: now[0])
        self.assertEqual(registry.reconcile(force=True)[0]['provider'], 'unknown')
        self.assertEqual(len(calls), 1)
        registry.reconcile()
        self.assertEqual(len(calls), 1)
        now[0] = 111.0
        registry.reconcile()
        self.assertEqual(len(calls), 2)
        self.assertFalse(registry.snapshot()['records'][0]['autostart_allowed'])
