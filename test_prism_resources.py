"""Exact process attribution for Prism's local worker monitor."""

import json
from pathlib import Path
import tempfile
import time
import unittest
import uuid
from unittest.mock import patch

from board import Store
from prism_conversation import ConversationStore
from prism_controller import PrismController
from prism_resources import parse_ps, sample_resources
from prism_state import PrincipalStore


class ResourceTests(unittest.TestCase):
    def test_exact_process_tree_and_pid_reuse(self):
        handles = [
            {'runtime': 'claude', 'native_session_id': 'claude-a',
             'process_start_identity': {'pid': 100, 'started_at': 1790000000000}},
            {'runtime': 'claude', 'native_session_id': 'claude-reused',
             'process_start_identity': {'pid': 200, 'started_at': 1790000000000}},
            {'runtime': 'codex', 'native_session_id': 'codex-shared'},
            {'runtime': 'antigravity', 'native_session_id': 'agy-no-pid'},
        ]
        rows = [
            {'pid': 100, 'ppid': 1, 'started_at': 1790000000,
             'cpu_percent': 25.0, 'rss_kib': 1024},
            {'pid': 101, 'ppid': 100, 'started_at': 1790000010,
             'cpu_percent': 5.0, 'rss_kib': 512},
            {'pid': 200, 'ppid': 1, 'started_at': 1790000099,
             'cpu_percent': 90.0, 'rss_kib': 9999},
        ]
        values = sample_resources(handles, rows, 1790000020)
        exact = values['claude-a']
        self.assertEqual(exact['scope'], 'exact_process')
        self.assertEqual(exact['cpu_percent'], 30.0)
        self.assertEqual(exact['rss_bytes'], 1536 * 1024)
        self.assertEqual(exact['observed_at'], 1790000020)
        self.assertEqual(values['claude-reused']['scope'], 'unknown')
        self.assertIsNone(values['claude-reused']['cpu_percent'])
        self.assertEqual(values['codex-shared']['scope'], 'shared_process')
        self.assertIsNone(values['codex-shared']['rss_bytes'])
        self.assertEqual(values['agy-no-pid']['scope'], 'unknown')

    def test_ps_parser_is_bounded_and_rejects_invalid_rows(self):
        rows = parse_ps('100 1 Mon Sep 28 17:07:02 2026 2.5 1024\n'
                        'bad row\n', max_rows=2)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['pid'], 100)
        self.assertEqual(rows[0]['rss_kib'], 1024)
        with self.assertRaises(ValueError):
            parse_ps('100 1 Mon Sep 28 17:07:02 2026 2.5 1024\n' * 3,
                     max_rows=2)

    def test_project_runtime_attaches_only_its_exact_process(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            workspace = root / 'workspace'
            workspace.mkdir()
            store = Store(root / 'state.sqlite', schema_version=6)
            project, source, session_row = (str(uuid.uuid4()) for _ in range(3))
            handle = {'runtime': 'claude', 'profile': 'profile-a',
                      'native_session_id': 'claude-a', 'workspace': str(workspace),
                      'process_start_identity': {'pid': 100, 'started_at': 1790000000000}}
            with store.connect() as db:
                db.execute('''INSERT INTO prism_projects
                    (id,key,workspace,owner_session_id,generation,created_at)
                    VALUES(?,?,?,?,1,1)''',
                    (project, 'project-a', str(workspace), 'owner'))
                db.execute('''INSERT INTO prism_context_sources
                    (id,project_id,kind,location,availability,observed_at)
                    VALUES(?,?,'conversation','claude://sessions/claude-a','available',1)''',
                    (source, project))
                db.execute('''INSERT INTO native_sessions
                    (id,runtime,profile,native_session_id,workspace,handle_json,
                     created_at,updated_at) VALUES(?,'claude','profile-a','claude-a',?,?,1,1)''',
                    (session_row, str(workspace), json.dumps(handle)))
            conversations = ConversationStore(store)
            conversations.bind_session(project, {'runtime': 'claude',
                'route_id': 'claude-route', 'profile_scope': 'profile-a',
                'native_session_id': 'claude-a', 'workspace': str(workspace)}, source)
            conversations.append(project, {'kind': 'assistant', 'author_kind': 'worker',
                'author_display': 'Child', 'text': 'Working', 'observed_state': 'running',
                'native_source_id': source, 'native_item_id': 'item-1',
                'native_session_id': 'claude-a', 'native_child_id': 'claude-a',
                'created_at': time.time()})
            controller = PrismController(store, state_dir=root / 'private', routes=[])
            token = PrincipalStore(store).issue(
                'operator', allowed_actions=['project.read'])['token']
            rows = [{'pid': 100, 'ppid': 1, 'started_at': 1790000000,
                     'cpu_percent': 25.0, 'rss_kib': 1024}]
            with patch('prism_controller.read_ps', return_value=rows):
                overview = controller.read_runtime(project, token)
                lane_id = next(lane['id'] for lane in overview['lane_overview']
                               if lane['kind'] == 'worker')
                focused = controller.read_runtime(project, token,
                                                  selected_lane_id=lane_id)
            self.assertEqual(focused['selected_lane']['resources']['scope'],
                             'exact_process')
            self.assertEqual(focused['selected_lane']['resources']['cpu_percent'], 25.0)
            self.assertEqual(focused['selected_lane']['resources']['rss_bytes'], 1024 * 1024)
            self.assertNotIn('process_start_identity', json.dumps(focused))


if __name__ == '__main__':
    unittest.main()
