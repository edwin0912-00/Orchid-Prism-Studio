"""Project action and authority checks for the peer decision loop."""

import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
import uuid

from board import Store
from handoff import ProjectHandoffs
from prism_controller import PrismController
from prism_state import PrincipalStore
from review import Reviews


class CommandCenterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.store = Store(self.root / 'state.sqlite', schema_version=5)
        self.project = ProjectHandoffs(self.store).register('command-center', str(self.root), 'astra-session')
        self.project_id = self.project['id']
        self.controller = PrismController(self.store, state_dir=self.root / 'controller')
        self.principals = PrincipalStore(self.store)
        self.owner = self.principals.issue('owner', project_id=self.project_id, generation=1,
            session_id='astra-session', allowed_actions=['peer.open', 'peer.propose', 'peer.reveal',
                                                       'peer.revise', 'peer.decide', 'peer.ask',
                                                       'peer.observe', 'project.read'])['token']
        self.peer = self.principals.issue('worker', project_id=self.project_id, generation=1,
            session_id='opus-session', allowed_actions=['peer.open', 'peer.propose',
                                                       'peer.challenge', 'peer.ask', 'project.read'])['token']
        self.worker = self.principals.issue('worker', project_id=self.project_id, generation=1,
            session_id='worker-session', allowed_actions=['*'])['token']
        self.operator = self.principals.issue('operator', allowed_actions=['*'])['token']
        self.sources = {}
        with self.store.connect() as db:
            for actor, model in [('astra-session', 'astra'), ('opus-session', 'opus')]:
                source_id = str(uuid.uuid4())
                self.sources[actor] = source_id
                handle = {'native_session_id': actor, 'route_id': model,
                          'requested_model': model, 'observed_model': model}
                db.execute('''INSERT INTO prism_context_sources
                    (id,project_id,kind,location,availability,observed_at,native_handle_json)
                    VALUES(?,?,'conversation',?,'available',1,?)''',
                    (source_id, self.project_id, f'{model}://session', json.dumps(handle)))

    def call(self, action, params, token, request_id=None, project_id=None, expected_revision=None):
        project_id = project_id or self.project_id
        with self.store.connect() as db:
            revision = db.execute('SELECT revision FROM prism_projects WHERE id=?', (project_id,)).fetchone()[0]
        return self.controller.submit_action({
            'request_id': request_id or str(uuid.uuid4()),
            'ref': {'product_id': 'prism', 'object_type': 'project', 'object_id': project_id},
            'action_id': action, 'params': params,
            'expected_revision': revision if expected_revision is None else expected_revision}, token)

    def receipt(self, actor):
        model = 'astra' if actor == 'astra-session' else 'opus'
        return {'route_id': model, 'requested_model': model, 'observed_model': model,
                'native_session_id': actor, 'source_ref': f'{model}://session'}

    def proposal(self, round_id, actor, token, text):
        return self.call('peer.propose', {'round_id': round_id, 'text': text,
                         'source_refs': [self.sources[actor]], 'route_receipt': self.receipt(actor)}, token)

    def test_two_way_peer_actions_and_owner_decision(self):
        opened = self.call('peer.open', {'question': 'Extend or isolate adapter?'}, self.owner)
        self.assertEqual(opened['status'], 'completed')
        snapshot = self.controller.project_snapshot(self.project_id, self.owner)
        round_id = snapshot['data']['peer_rounds'][0]['id']
        self.proposal(round_id, 'astra-session', self.owner, 'Extend adapter')
        self.proposal(round_id, 'opus-session', self.peer, 'Isolate adapter')
        hidden = self.controller.project_snapshot(self.project_id, self.peer)['data']['peer_rounds'][0]['entries']
        self.assertEqual([entry['actor'] for entry in hidden], ['opus-session'])
        self.call('peer.reveal', {'round_id': round_id}, self.owner)
        self.call('peer.challenge', {'round_id': round_id, 'text': 'Test contradicts extension',
                  'source_refs': [self.sources['opus-session']], 'route_receipt': self.receipt('opus-session')}, self.peer)
        self.call('peer.revise', {'round_id': round_id, 'text': 'Isolation is better after the test',
                  'source_refs': [self.sources['astra-session']], 'route_receipt': self.receipt('astra-session')}, self.owner)
        decision = self.call('peer.decide', {'round_id': round_id, 'choice': 'isolate',
                             'rationale': 'Reviewed test favors isolation',
                             'source_refs': [self.sources['opus-session']]}, self.owner)
        self.assertEqual(decision['status'], 'completed')
        final = self.controller.project_snapshot(self.project_id, self.owner)['data']['peer_rounds'][0]
        self.assertEqual(final['state'], 'decided')
        self.assertEqual(final['choice'], 'isolate')
        self.assertEqual(len(final['entries']), 4)

    def test_peer_initiates_but_cannot_record_owner_decision(self):
        opened = self.call('peer.open', {'question': 'Should we test isolation?'}, self.peer)
        self.assertEqual(opened['status'], 'completed')
        round_id = self.controller.project_snapshot(self.project_id, self.owner)['data']['peer_rounds'][0]['id']
        self.proposal(round_id, 'opus-session', self.peer, 'Test isolation')
        self.proposal(round_id, 'astra-session', self.owner, 'Extend adapter')
        with self.assertRaises(ValueError):
            self.call('peer.reveal', {'round_id': round_id}, self.peer)
        self.call('peer.reveal', {'round_id': round_id}, self.owner)
        with self.assertRaises(ValueError):
            self.call('peer.decide', {'round_id': round_id, 'choice': 'isolate',
                      'rationale': 'Evidence', 'source_refs': [self.sources['opus-session']]}, self.peer)

    def test_controller_reopen_preserves_decision_and_native_links(self):
        self.call('peer.open', {'question': 'Choose an adapter boundary?'}, self.owner)
        round_id = self.controller.project_snapshot(self.project_id, self.owner)['data']['peer_rounds'][0]['id']
        self.proposal(round_id, 'astra-session', self.owner, 'Extend adapter')
        self.proposal(round_id, 'opus-session', self.peer, 'Isolate adapter')
        self.call('peer.reveal', {'round_id': round_id}, self.owner)
        self.call('peer.decide', {'round_id': round_id, 'choice': 'isolate',
            'rationale': 'Peer comparison supports isolation',
            'source_refs': [self.sources['opus-session']]}, self.owner)
        reopened_store = Store(self.root / 'state.sqlite', schema_version=5)
        reopened = PrismController(reopened_store, state_dir=self.root / 'controller')
        restored = reopened.project_snapshot(self.project_id, self.owner)['data']['peer_rounds'][0]
        self.assertEqual(restored['id'], round_id)
        self.assertEqual(restored['choice'], 'isolate')
        self.assertEqual(len(restored['entries']), 2)
        self.assertEqual(restored['entries'][1]['route_receipt']['native_session_id'], 'opus-session')

    def test_unauthorized_and_unlinked_peer_evidence_rejected(self):
        self.call('peer.open', {'question': 'Extend or isolate adapter?'}, self.owner)
        round_id = self.controller.project_snapshot(self.project_id, self.owner)['data']['peer_rounds'][0]['id']
        with self.assertRaises(ValueError):
            self.call('peer.decide', {'round_id': round_id, 'choice': 'isolate',
                      'rationale': 'Evidence', 'source_refs': [self.sources['opus-session']]}, self.worker)
        with self.assertRaises(ValueError):
            self.call('peer.decide', {'round_id': round_id, 'choice': 'isolate',
                      'rationale': 'Evidence', 'source_refs': [self.sources['opus-session']]}, self.operator)
        with self.assertRaises(ValueError):
            self.call('peer.propose', {'round_id': round_id, 'text': 'Worker cannot impersonate peer',
                      'source_refs': [self.sources['opus-session']],
                      'route_receipt': self.receipt('opus-session')}, self.worker)
        with self.assertRaises(ValueError):
            self.call('peer.propose', {'round_id': round_id, 'text': 'Fabricated',
                      'source_refs': [str(uuid.uuid4())], 'route_receipt': self.receipt('opus-session')}, self.peer)
        with self.assertRaises(ValueError):
            self.call('peer.propose', {'round_id': round_id, 'text': 'Wrong native session',
                      'source_refs': [self.sources['opus-session']],
                      'route_receipt': {**self.receipt('opus-session'), 'native_session_id': 'other'}}, self.peer)

    def test_request_replay_and_stale_owner(self):
        request_id = str(uuid.uuid4())
        with self.store.connect() as db:
            revision = db.execute('SELECT revision FROM prism_projects WHERE id=?', (self.project_id,)).fetchone()[0]
        first = self.call('peer.open', {'question': 'Extend or isolate adapter?'}, self.owner,
                          request_id, expected_revision=revision)
        second = self.call('peer.open', {'question': 'Extend or isolate adapter?'}, self.owner,
                           request_id, expected_revision=revision)
        self.assertEqual(first['operation_id'], second['operation_id'])
        with self.store.connect() as db:
            db.execute('UPDATE prism_projects SET generation=2,owner_session_id=? WHERE id=?',
                       ('new-owner', self.project_id))
        with self.assertRaises(ValueError):
            self.call('peer.open', {'question': 'Another question?'}, self.owner)

    def test_exact_native_peer_ask_records_observed_proposal(self):
        route = {'id': 'opus-route', 'provider': 'codex', 'profile': str(self.root / 'profile'),
                 'model': 'opus', 'enabled': True, 'trusted': True, 'autostart_allowed': True,
                 'state': 'ready', 'checked_at': time.time()}
        native_id = str(uuid.uuid4())
        handle = {'runtime': 'codex', 'profile': route['profile'], 'workspace': str(self.root),
                  'route_id': route['id'], 'thread_id': native_id, 'native_session_id': native_id,
                  'requested_model': 'opus', 'observed_model': 'opus', 'read_only': True,
                  'source_uri': f'codex://threads/{native_id}'}
        calls = []

        class Runtime:
            def start(self, packet):
                calls.append(packet)
                return {'state': 'awaiting_review', 'observed': True, 'handle': handle,
                        'output': {'output': 'Isolate adapter'}, 'evidence_ref': 'evidence-1'}

        self.controller = PrismController(self.store, state_dir=self.root / 'controller',
            routes=[route], route_selector=lambda _project, _task: {'candidates': [route]},
            runtime_factory=lambda route_id: Runtime() if route_id == route['id'] else None)
        self.call('peer.open', {'question': 'Extend or isolate adapter?'}, self.owner)
        round_id = self.controller.project_snapshot(self.project_id, self.owner)['data']['peer_rounds'][0]['id']
        result = self.call('peer.ask', {'round_id': round_id, 'route_id': 'opus-route',
                                      'model': 'opus'}, self.owner)
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0]['read_only'])
        peer_round = self.controller.project_snapshot(self.project_id, self.owner)['data']['peer_rounds'][0]
        self.assertEqual(peer_round['entry_count'], 1)
        self.assertEqual(peer_round['entries'], [])
        own = self.controller.deliberations.get(self.project_id, round_id, viewer=native_id)['entries'][0]
        self.assertEqual(own['text'], 'Isolate adapter')
        self.assertEqual(own['route_receipt']['observed_model'], 'opus')
        with self.assertRaises(ValueError):
            self.call('peer.ask', {'round_id': round_id, 'route_id': 'opus-route',
                                  'model': 'opus'}, self.owner)
        self.assertEqual(len(calls), 1)

    def test_peer_ask_blocks_unavailable_and_mismatched_model(self):
        route = {'id': 'opus-route', 'provider': 'codex', 'profile': str(self.root / 'profile'),
                 'model': 'opus', 'enabled': True, 'trusted': True, 'state': 'ready'}
        workspace = str(self.root)
        class Runtime:
            def start(self, _packet):
                native_id = str(uuid.uuid4())
                return {'state': 'awaiting_review', 'observed': True,
                    'handle': {'runtime': 'codex', 'profile': route['profile'], 'workspace': workspace,
                               'route_id': route['id'], 'thread_id': native_id, 'native_session_id': native_id,
                               'requested_model': 'opus', 'observed_model': 'other', 'read_only': True},
                    'output': {'output': 'Recommendation'}, 'evidence_ref': 'evidence-2'}
        runtime = Runtime()
        self.controller = PrismController(self.store, state_dir=self.root / 'controller',
            routes=[route], route_selector=lambda _project, _task: {'candidates': [route]},
            runtime_factory=lambda _route: runtime)
        self.call('peer.open', {'question': 'Extend or isolate adapter?'}, self.owner)
        round_id = self.controller.project_snapshot(self.project_id, self.owner)['data']['peer_rounds'][0]['id']
        with self.assertRaises(ValueError):
            self.call('peer.ask', {'round_id': round_id, 'route_id': 'missing',
                                  'model': 'opus'}, self.owner)
        result = self.call('peer.ask', {'round_id': round_id, 'route_id': 'opus-route',
                                      'model': 'opus'}, self.owner)
        self.assertEqual(result['status'], 'unknown')
        self.assertEqual(self.controller.project_snapshot(self.project_id, self.owner)['data']['peer_rounds'][0]['entry_count'], 0)

    def test_running_peer_is_observed_once_before_it_becomes_advice(self):
        route = {'id': 'astra-route', 'provider': 'codex', 'profile': str(self.root / 'profile'),
                 'model': 'astra', 'enabled': True, 'trusted': True, 'state': 'ready'}
        native_id = str(uuid.uuid4())
        base_handle = {'runtime': 'codex', 'profile': route['profile'], 'workspace': str(self.root),
                       'route_id': route['id'], 'thread_id': native_id, 'native_session_id': native_id,
                       'requested_model': 'astra', 'read_only': True}
        calls = []
        class Runtime:
            def start(self, _packet):
                return {'state': 'running', 'observed': False, 'handle': base_handle}
            def observe(self, handle):
                calls.append(handle)
                return {'state': 'awaiting_review', 'observed': True,
                        'handle': {**base_handle, 'observed_model': 'astra'},
                        'output': {'output': 'Test isolation first'}, 'evidence_ref': 'evidence-3'}
        runtime = Runtime()
        self.controller = PrismController(self.store, state_dir=self.root / 'controller',
            routes=[route], route_selector=lambda _project, _task: {'candidates': [route]},
            runtime_factory=lambda _route: runtime)
        self.call('peer.open', {'question': 'Which direction?'}, self.owner)
        round_id = self.controller.project_snapshot(self.project_id, self.owner)['data']['peer_rounds'][0]['id']
        asked = self.call('peer.ask', {'round_id': round_id, 'route_id': route['id'],
                                     'model': route['model']}, self.owner)
        self.assertEqual(asked['status'], 'accepted')
        self.assertEqual(self.controller.project_snapshot(self.project_id, self.owner)['data']['peer_rounds'][0]['entry_count'], 0)
        request_id = str(uuid.uuid4())
        observed = self.call('peer.observe', {'ask_operation_id': asked['operation_id']},
                             self.owner, request_id)
        self.assertEqual(observed['status'], 'completed')
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.controller.project_snapshot(self.project_id, self.owner)['data']['peer_rounds'][0]['entry_count'], 1)
        with self.store.connect() as db:
            session = db.execute('SELECT active_attempt_id,handle_json FROM native_sessions WHERE native_session_id=?',
                                 (native_id,)).fetchone()
        self.assertIsNone(session['active_attempt_id'])
        self.assertEqual(json.loads(session['handle_json'])['observed_model'], 'astra')

    def test_collecting_round_starts_at_most_two_native_peers(self):
        self.call('peer.open', {'question': 'Which design?'}, self.owner)
        round_id = self.controller.project_snapshot(self.project_id, self.owner)['data']['peer_rounds'][0]['id']
        routes = [{'id': f'peer-{index}', 'provider': 'codex', 'profile': str(self.root / f'profile-{index}'),
                   'model': f'model-{index}', 'account_pool_id': f'pool-{index}',
                   'enabled': True, 'trusted': True, 'state': 'ready'}
                  for index in range(3)]
        route_map = {route['id']: route for route in routes}
        calls = []
        workspace = str(self.root)
        class Runtime:
            def __init__(self, route): self.route = route
            def start(self, _packet):
                calls.append(self.route['id'])
                native_id = str(uuid.uuid4())
                return {'state': 'running', 'observed': False, 'handle': {
                    'runtime': 'codex', 'profile': self.route['profile'], 'workspace': workspace,
                    'route_id': self.route['id'], 'thread_id': native_id, 'native_session_id': native_id,
                    'requested_model': self.route['model'], 'read_only': True}}
        self.controller = PrismController(self.store, state_dir=self.root / 'controller',
            routes=routes, route_selector=lambda _project, _task: {'candidates': routes},
            runtime_factory=lambda route_id: Runtime(route_map[route_id]))
        for route in routes[:2]:
            result = self.call('peer.ask', {'round_id': round_id, 'route_id': route['id'],
                                           'model': route['model']}, self.owner)
            self.assertEqual(result['status'], 'accepted')
        with self.assertRaisesRegex(ValueError, 'limit'):
            self.call('peer.ask', {'round_id': round_id, 'route_id': routes[2]['id'],
                                   'model': routes[2]['model']}, self.owner)
        self.assertEqual(calls, ['peer-0', 'peer-1'])

    def test_account_pool_is_reserved_before_native_peer_start_across_rounds(self):
        routes = [
            {'id': 'astra-route', 'provider': 'codex', 'profile': str(self.root / 'profile-a'),
             'model': 'astra', 'account_pool_id': 'shared-pool', 'enabled': True, 'trusted': True, 'state': 'ready'},
            {'id': 'opus-route', 'provider': 'codex', 'profile': str(self.root / 'profile-b'),
             'model': 'opus', 'account_pool_id': 'shared-pool', 'enabled': True, 'trusted': True, 'state': 'ready'},
        ]
        calls = []
        workspace = str(self.root)
        class Runtime:
            def __init__(self, route): self.route = route
            def start(self, _packet):
                calls.append(self.route['id'])
                native_id = str(uuid.uuid4())
                return {'state': 'running', 'observed': False, 'handle': {
                    'runtime': 'codex', 'profile': self.route['profile'], 'workspace': workspace,
                    'route_id': self.route['id'], 'thread_id': native_id,
                    'native_session_id': native_id, 'requested_model': self.route['model'],
                    'account_pool_id': 'shared-pool', 'read_only': True}}
        by_id = {route['id']: route for route in routes}
        self.controller = PrismController(self.store, state_dir=self.root / 'controller',
            routes=routes, route_selector=lambda _project, _task: {'candidates': routes},
            runtime_factory=lambda route_id: Runtime(by_id[route_id]))
        self.call('peer.open', {'question': 'First decision?'}, self.owner)
        first_round = self.controller.project_snapshot(self.project_id, self.owner)['data']['peer_rounds'][0]['id']
        self.call('peer.open', {'question': 'Second decision?'}, self.owner)
        second_round = self.controller.project_snapshot(self.project_id, self.owner)['data']['peer_rounds'][0]['id']
        first = self.call('peer.ask', {'round_id': first_round, 'route_id': 'astra-route',
            'model': 'astra'}, self.owner)
        self.assertEqual(first['status'], 'accepted')
        self.controller.ledger.mark_unknown(first['operation_id'], 'native acknowledgement needs reconciliation')
        self.assertIn('peer_pool_key', self.controller.ledger.get(first['operation_id'])['result'])
        with self.assertRaisesRegex(ValueError, 'account pool'):
            self.call('peer.ask', {'round_id': second_round, 'route_id': 'opus-route',
                                  'model': 'opus'}, self.owner)
        self.assertEqual(calls, ['astra-route'])

    def test_revealed_peer_challenge_resumes_exact_native_session(self):
        route = {'id': 'opus-route', 'provider': 'codex', 'profile': str(self.root / 'profile'),
                 'model': 'opus', 'enabled': True, 'trusted': True, 'state': 'ready'}
        native_id = str(uuid.uuid4())
        first_handle = {'runtime': 'codex', 'profile': route['profile'], 'workspace': str(self.root),
            'route_id': route['id'], 'thread_id': native_id, 'native_session_id': native_id,
            'turn_id': 'turn-one', 'requested_model': 'opus', 'observed_model': 'opus', 'read_only': True}
        resumed = []
        class Runtime:
            def start(self, _packet):
                return {'state': 'awaiting_review', 'observed': True, 'handle': first_handle,
                        'output': {'output': 'Opus proposal'}, 'evidence_ref': 'opus-one'}
            def resume(self, handle, packet):
                resumed.append((handle, packet))
                return {'state': 'awaiting_review', 'observed': True,
                        'handle': {**first_handle, 'turn_id': 'turn-two'},
                        'output': {'output': 'Opus challenge after Astra proposal'},
                        'evidence_ref': 'opus-two'}
        runtime = Runtime()
        self.controller = PrismController(self.store, state_dir=self.root / 'controller',
            routes=[route], route_selector=lambda _project, _task: {'candidates': [route]},
            runtime_factory=lambda _route: runtime)
        self.call('peer.open', {'question': 'Which design?'}, self.owner)
        round_id = self.controller.project_snapshot(self.project_id, self.owner)['data']['peer_rounds'][0]['id']
        first = self.call('peer.ask', {'round_id': round_id, 'route_id': route['id'],
                                      'model': route['model']}, self.owner)
        self.assertEqual(first['status'], 'completed')
        with self.store.connect() as db:
            lease = db.execute('SELECT active_attempt_id FROM native_sessions WHERE native_session_id=?',
                               (native_id,)).fetchone()
        self.assertIsNone(lease['active_attempt_id'])
        self.proposal(round_id, 'astra-session', self.owner, 'Astra proposal')
        self.call('peer.reveal', {'round_id': round_id}, self.owner)
        second = self.call('peer.ask', {'round_id': round_id, 'route_id': route['id'],
                                       'model': route['model']}, self.owner)
        self.assertEqual(second['status'], 'completed')
        self.assertEqual(len(resumed), 1)
        self.assertEqual(resumed[0][0]['native_session_id'], native_id)
        self.assertIn('Astra proposal', resumed[0][1]['prompt'])
        self.assertTrue(resumed[0][1]['read_only'])
        entries = self.controller.deliberations.get(self.project_id, round_id)['entries']
        self.assertEqual(entries[-1]['kind'], 'challenge')
        self.assertEqual(entries[-1]['route_receipt']['native_session_id'], native_id)
        with self.store.connect() as db:
            lease = db.execute('SELECT active_attempt_id,handle_json FROM native_sessions WHERE native_session_id=?',
                               (native_id,)).fetchone()
        self.assertIsNone(lease['active_attempt_id'])
        self.assertEqual(json.loads(lease['handle_json'])['turn_id'], 'turn-two')
        self.controller.native_sessions.bind({**first_handle, 'turn_id': 'turn-two'})
        with self.store.connect() as db:
            db.execute('UPDATE native_sessions SET active_attempt_id=? WHERE native_session_id=?',
                       ('another-owner', native_id))
        with self.assertRaisesRegex(ValueError, 'busy'):
            self.call('peer.ask', {'round_id': round_id, 'route_id': route['id'],
                                   'model': route['model']}, self.owner)
        self.assertEqual(len(resumed), 1)

    def test_peer_resume_without_new_turn_is_unknown_not_a_new_challenge(self):
        route = {'id': 'opus-route', 'provider': 'codex', 'profile': str(self.root / 'profile'),
                 'model': 'opus', 'enabled': True, 'trusted': True, 'state': 'ready'}
        native_id = str(uuid.uuid4())
        handle = {'runtime': 'codex', 'profile': route['profile'], 'workspace': str(self.root),
                  'route_id': route['id'], 'thread_id': native_id, 'native_session_id': native_id,
                  'turn_id': 'turn-one', 'requested_model': 'opus', 'observed_model': 'opus', 'read_only': True}
        class Runtime:
            def start(self, _packet):
                return {'state': 'awaiting_review', 'observed': True, 'handle': handle,
                        'output': {'output': 'First answer'}, 'evidence_ref': 'first'}
            def resume(self, _handle, _packet):
                return {'state': 'awaiting_review', 'observed': True, 'handle': handle,
                        'output': {'output': 'Old answer replayed'}, 'evidence_ref': 'old'}
            def observe(self, _handle):
                return {'state': 'awaiting_review', 'observed': True, 'handle': handle,
                        'output': {'output': 'Old answer replayed'}, 'evidence_ref': 'old-observe'}
        self.controller = PrismController(self.store, state_dir=self.root / 'controller',
            routes=[route], route_selector=lambda _project, _task: {'candidates': [route]},
            runtime_factory=lambda _route: Runtime())
        self.call('peer.open', {'question': 'Which design?'}, self.owner)
        round_id = self.controller.project_snapshot(self.project_id, self.owner)['data']['peer_rounds'][0]['id']
        self.call('peer.ask', {'round_id': round_id, 'route_id': route['id'], 'model': route['model']}, self.owner)
        self.proposal(round_id, 'astra-session', self.owner, 'Astra proposal')
        self.call('peer.reveal', {'round_id': round_id}, self.owner)
        second = self.call('peer.ask', {'round_id': round_id, 'route_id': route['id'],
                                       'model': route['model']}, self.owner)
        self.assertEqual(second['status'], 'unknown')
        self.assertEqual(self.controller.deliberations.get(self.project_id, round_id)['entry_count'], 2)
        with self.store.connect() as db:
            lease = db.execute('SELECT active_attempt_id FROM native_sessions WHERE native_session_id=?',
                               (native_id,)).fetchone()
        self.assertEqual(lease['active_attempt_id'], second['operation_id'])
        self.call('peer.observe', {'ask_operation_id': second['operation_id']}, self.owner)
        self.assertEqual(self.controller.ledger.get(second['operation_id'])['state'], 'unknown')
        self.assertEqual(self.controller.deliberations.get(self.project_id, round_id)['entry_count'], 2)

    def test_unknown_peer_resume_reconciles_only_new_observed_turn(self):
        route = {'id': 'opus-route', 'provider': 'codex', 'profile': str(self.root / 'profile'),
                 'model': 'opus', 'enabled': True, 'trusted': True, 'state': 'ready'}
        native_id = str(uuid.uuid4())
        handle = {'runtime': 'codex', 'profile': route['profile'], 'workspace': str(self.root),
                  'route_id': route['id'], 'thread_id': native_id, 'native_session_id': native_id,
                  'turn_id': 'turn-one', 'requested_model': 'opus', 'observed_model': 'opus', 'read_only': True}
        class Runtime:
            def start(self, _packet):
                return {'state': 'awaiting_review', 'observed': True, 'handle': handle,
                        'output': {'output': 'First answer'}, 'evidence_ref': 'first'}
            def resume(self, _handle, _packet):
                raise RuntimeError('acknowledgement lost after possible new turn')
            def observe(self, _handle):
                return {'state': 'awaiting_review', 'observed': True,
                        'handle': {**handle, 'turn_id': 'turn-two'},
                        'output': {'output': 'New challenge'}, 'evidence_ref': 'new-turn'}
        self.controller = PrismController(self.store, state_dir=self.root / 'controller',
            routes=[route], route_selector=lambda _project, _task: {'candidates': [route]},
            runtime_factory=lambda _route: Runtime())
        self.call('peer.open', {'question': 'Which design?'}, self.owner)
        round_id = self.controller.project_snapshot(self.project_id, self.owner)['data']['peer_rounds'][0]['id']
        self.call('peer.ask', {'round_id': round_id, 'route_id': route['id'], 'model': route['model']}, self.owner)
        self.proposal(round_id, 'astra-session', self.owner, 'Astra proposal')
        self.call('peer.reveal', {'round_id': round_id}, self.owner)
        resumed = self.call('peer.ask', {'round_id': round_id, 'route_id': route['id'],
                                        'model': route['model']}, self.owner)
        self.assertEqual(resumed['status'], 'unknown')
        self.call('peer.observe', {'ask_operation_id': resumed['operation_id']}, self.owner)
        self.assertEqual(self.controller.ledger.get(resumed['operation_id'])['state'], 'reconciled')
        entries = self.controller.deliberations.get(self.project_id, round_id)['entries']
        self.assertEqual(entries[-1]['text'], 'New challenge')
        with self.store.connect() as db:
            lease = db.execute('SELECT active_attempt_id FROM native_sessions WHERE native_session_id=?',
                               (native_id,)).fetchone()
        self.assertIsNone(lease['active_attempt_id'])

    def test_peer_can_ask_opposite_direction_and_unknown_start_blocks_relaunch(self):
        route = {'id': 'astra-route', 'provider': 'codex', 'profile': str(self.root / 'profile'),
                 'model': 'astra', 'enabled': True, 'trusted': True, 'state': 'ready'}
        calls = []
        class LostAck:
            def start(self, _packet):
                calls.append('start')
                raise RuntimeError('connection dropped after possible native start')
        self.controller = PrismController(self.store, state_dir=self.root / 'controller',
            routes=[route], route_selector=lambda _project, _task: {'candidates': [route]},
            runtime_factory=lambda _route: LostAck())
        self.call('peer.open', {'question': 'Could Astra challenge the Opus option?'}, self.peer)
        round_id = self.controller.project_snapshot(self.project_id, self.owner)['data']['peer_rounds'][0]['id']
        first = self.call('peer.ask', {'round_id': round_id, 'route_id': route['id'],
                                      'model': route['model']}, self.peer)
        self.assertEqual(first['status'], 'unknown')
        with self.assertRaises(ValueError):
            self.call('peer.ask', {'round_id': round_id, 'route_id': route['id'],
                                  'model': route['model']}, self.peer)
        self.assertEqual(calls, ['start'])

    def test_post_result_round_requires_current_independent_review(self):
        (self.root / 'result.txt').write_text('experiment result', encoding='utf-8')
        task = self.controller._create_task(self.project_id, {'title': 'Adapter experiment'}, 1, 'experiment')
        with self.store.connect() as db:
            db.execute("UPDATE jobs SET state='awaiting_review' WHERE id=?", (task['id'],))
        secret = 'prism-test-reviewer-secret-' * 2
        reviews = Reviews(self.store, secret)
        checks = [{'name': 'experiment', 'passed': True, 'evidence': 'result.txt'}]
        captured = reviews.capture(task['id'], secret, 0, ['result.txt'], checks)
        reviews.decide(task['id'], secret, 0, ['result.txt'], checks, captured['fingerprint'], 'accepted')
        reviewed = [{'task_id': task['id'], 'fingerprint': captured['fingerprint']}]
        opened = self.call('peer.open', {'question': 'What should the next wave do?',
                                        'reviewed_tasks': reviewed}, self.owner)
        self.assertEqual(opened['status'], 'completed')
        peer_round = self.controller.project_snapshot(self.project_id, self.owner)['data']['peer_rounds'][0]
        self.assertEqual(peer_round['reviewed_tasks'], reviewed)
        with self.assertRaises(ValueError):
            self.call('peer.open', {'question': 'Wrong review', 'reviewed_tasks':
                      [{'task_id': task['id'], 'fingerprint': 'wrong'}]}, self.owner)
        (self.root / 'result.txt').write_text('changed after review', encoding='utf-8')
        with self.assertRaises(ValueError):
            self.call('peer.open', {'question': 'Stale review', 'reviewed_tasks': reviewed}, self.owner)

    def test_manager_opens_one_round_for_new_accepted_review_across_restart(self):
        self.call('autonomy.configure', {'enabled': True, 'max_tasks_per_wave': 2,
            'max_waves': 3, 'allowed_paths': []}, self.operator)
        (self.root / 'result.txt').write_text('accepted experiment', encoding='utf-8')
        task = self.controller._create_task(self.project_id, {'title': 'Inspect adapter'}, 1, 'goal-manager-test')
        with self.store.connect() as db:
            db.execute("UPDATE jobs SET state='awaiting_review' WHERE id=?", (task['id'],))
            db.execute("UPDATE prism_projects SET goal='Finish adapter' WHERE id=?", (self.project_id,))
        secret = 'prism-test-reviewer-secret-' * 2
        checks = [{'name': 'experiment', 'passed': True, 'evidence': 'result.txt'}]
        reviews = Reviews(self.store, secret)
        captured = reviews.capture(task['id'], secret, 0, ['result.txt'], checks)
        reviews.decide(task['id'], secret, 0, ['result.txt'], checks, captured['fingerprint'], 'accepted')
        first = self.controller.poll_goal_reviews(limit=20)
        self.assertEqual(first['opened'], 1)
        rounds = self.controller.project_snapshot(self.project_id, self.owner)['data']['peer_rounds']
        self.assertEqual(rounds[0]['reviewed_tasks'],
            [{'task_id': task['id'], 'fingerprint': captured['fingerprint']}])
        self.assertEqual(self.controller.project_snapshot(self.project_id, self.owner)['data']['goal_manager']['state'],
                         'needs_peer_routes')
        self.assertEqual(self.controller.poll_goal_reviews(limit=20)['opened'], 0)
        reopened = PrismController(Store(self.root / 'state.sqlite', schema_version=5),
                                   state_dir=self.root / 'controller')
        self.assertEqual(reopened.poll_goal_reviews(limit=20)['opened'], 0)
        with self.store.connect() as db:
            db.execute("UPDATE prism_projects SET generation=2,owner_session_id='new-owner' WHERE id=?",
                       (self.project_id,))
        self.assertEqual(reopened.poll_goal_reviews(limit=20)['opened'], 1)
        with self.store.connect() as db:
            generations = [row[0] for row in db.execute('SELECT owner_generation FROM prism_peer_rounds '
                'WHERE project_id=? ORDER BY owner_generation', (self.project_id,))]
        self.assertEqual(generations, [1, 2])

    def test_manager_asks_two_distinct_peers_without_revealing_first_answer(self):
        routes = [
            {'id': 'astra-route', 'provider': 'codex', 'profile': str(self.root / 'profile-a'),
             'model': 'astra', 'account_pool_id': 'pool-a', 'enabled': True, 'trusted': True, 'state': 'ready'},
            {'id': 'opus-route', 'provider': 'codex', 'profile': str(self.root / 'profile-b'),
             'model': 'opus', 'account_pool_id': 'pool-b', 'enabled': True, 'trusted': True, 'state': 'ready'},
        ]
        prompts = []
        workspace = str(self.root)
        class Runtime:
            def __init__(self, route): self.route = route
            def start(self, packet):
                prompts.append((self.route['model'], json.loads(packet['prompt'])))
                native_id = str(uuid.uuid4())
                return {'state': 'awaiting_review', 'observed': True,
                    'handle': {'runtime': 'codex', 'profile': self.route['profile'],
                               'workspace': workspace, 'route_id': self.route['id'],
                               'thread_id': native_id, 'native_session_id': native_id,
                               'turn_id': 'turn-one', 'requested_model': self.route['model'],
                               'observed_model': self.route['model'], 'read_only': True,
                               'account_pool_id': self.route['account_pool_id']},
                    'output': {'output': self.route['model'] + ' proposal'}, 'evidence_ref': 'fixture'}
            def resume(self, handle, packet):
                prompts.append((self.route['model'], json.loads(packet['prompt'])))
                return {'state': 'awaiting_review', 'observed': True,
                    'handle': {**handle, 'turn_id': 'turn-two'},
                    'output': {'output': self.route['model'] + ' challenge'}, 'evidence_ref': 'fixture-challenge'}
        by_id = {route['id']: route for route in routes}
        self.controller = PrismController(self.store, state_dir=self.root / 'controller',
            routes=routes, route_selector=lambda _project, _task: {'candidates': routes},
            runtime_factory=lambda route_id: Runtime(by_id[route_id]))
        self.call('autonomy.configure', {'enabled': True, 'max_tasks_per_wave': 2,
            'max_waves': 3, 'allowed_paths': [],
            'peer_route_ids': ['astra-route', 'opus-route']}, self.operator)
        (self.root / 'result.txt').write_text('accepted experiment', encoding='utf-8')
        task = self.controller._create_task(self.project_id, {'title': 'Review result'}, 1, 'manager-two-peers')
        with self.store.connect() as db:
            db.execute("UPDATE jobs SET state='awaiting_review' WHERE id=?", (task['id'],))
            db.execute("UPDATE prism_projects SET goal='Finish adapter' WHERE id=?", (self.project_id,))
        secret = 'prism-test-reviewer-secret-' * 2
        checks = [{'name': 'experiment', 'passed': True, 'evidence': 'result.txt'}]
        reviews = Reviews(self.store, secret)
        captured = reviews.capture(task['id'], secret, 0, ['result.txt'], checks)
        reviews.decide(task['id'], secret, 0, ['result.txt'], checks, captured['fingerprint'], 'accepted')
        first = self.controller.poll_goal_reviews(limit=20)
        second = self.controller.poll_goal_reviews(limit=20)
        collecting = self.controller.project_snapshot(self.project_id, self.owner)['data']['peer_rounds'][0]
        third = self.controller.poll_goal_reviews(limit=20)
        fourth = self.controller.poll_goal_reviews(limit=20)
        fifth = self.controller.poll_goal_reviews(limit=20)
        sixth = self.controller.poll_goal_reviews(limit=20)
        self.assertEqual((first['opened'], first['asked'], second['asked'], third['revealed'],
                          fourth['asked'], fifth['asked']), (1, 1, 1, 1, 1, 1))
        self.assertEqual([model for model, _prompt in prompts], ['astra', 'opus', 'astra', 'opus'])
        self.assertEqual(prompts[1][1]['visible_peer_discussion'], [])
        self.assertEqual(collecting['entries'], [], 'independent positions remain hidden until reveal')
        self.assertEqual(len(prompts[2][1]['visible_peer_discussion']), 2)
        self.assertEqual(sixth['continued'], 0)
        self.assertGreaterEqual(sixth['waiting'], 1, 'missing exact owner binding must not start a substitute')
        peer_round = self.controller.project_snapshot(self.project_id, self.owner)['data']['peer_rounds'][0]
        self.assertEqual(peer_round['entry_count'], 4)
        self.assertEqual(peer_round['state'], 'revealed')
        self.assertEqual(self.controller.project_snapshot(self.project_id, self.owner)['data']['goal_manager']['state'],
                         'needs_owner_binding')

    def test_manager_never_opens_from_stale_review(self):
        self.call('autonomy.configure', {'enabled': True, 'max_tasks_per_wave': 2,
            'max_waves': 3, 'allowed_paths': []}, self.operator)
        (self.root / 'result.txt').write_text('accepted experiment', encoding='utf-8')
        task = self.controller._create_task(self.project_id, {'title': 'Inspect adapter'}, 1, 'stale-manager-review')
        with self.store.connect() as db:
            db.execute("UPDATE jobs SET state='awaiting_review' WHERE id=?", (task['id'],))
            db.execute("UPDATE prism_projects SET goal='Finish adapter' WHERE id=?", (self.project_id,))
        secret = 'prism-test-reviewer-secret-' * 2
        checks = [{'name': 'experiment', 'passed': True, 'evidence': 'result.txt'}]
        reviews = Reviews(self.store, secret)
        captured = reviews.capture(task['id'], secret, 0, ['result.txt'], checks)
        reviews.decide(task['id'], secret, 0, ['result.txt'], checks, captured['fingerprint'], 'accepted')
        (self.root / 'result.txt').write_text('changed after review', encoding='utf-8')
        self.assertEqual(self.controller.poll_goal_reviews(limit=20)['opened'], 0)
        self.assertEqual(self.controller.project_snapshot(self.project_id, self.owner)['data']['peer_rounds'], [])

    def test_manager_waits_for_whole_wave_and_compares_both_reviews(self):
        self.call('autonomy.configure', {'enabled': True, 'max_tasks_per_wave': 2,
            'max_waves': 3, 'allowed_paths': []}, self.operator)
        with self.store.connect() as db:
            db.execute("UPDATE prism_projects SET goal='Finish adapter' WHERE id=?", (self.project_id,))
        wave_id = str(uuid.uuid4())
        tasks = [self.controller._create_task(self.project_id, {'title': f'Experiment {index}'}, 1,
                 f'wave:{wave_id}:{index}') for index in range(2)]
        secret = 'prism-test-reviewer-secret-' * 2
        reviews = Reviews(self.store, secret)
        fingerprints = []
        for index, task in enumerate(tasks):
            path = self.root / f'result-{index}.txt'
            path.write_text(f'accepted result {index}', encoding='utf-8')
            if index == 1:
                self.assertEqual(self.controller.poll_goal_reviews(limit=20)['opened'], 0)
            with self.store.connect() as db:
                db.execute("UPDATE jobs SET state='awaiting_review' WHERE id=?", (task['id'],))
            checks = [{'name': 'experiment', 'passed': True, 'evidence': path.name}]
            captured = reviews.capture(task['id'], secret, 0, [path.name], checks)
            reviews.decide(task['id'], secret, 0, [path.name], checks, captured['fingerprint'], 'accepted')
            fingerprints.append(captured['fingerprint'])
        self.assertEqual(self.controller.poll_goal_reviews(limit=20)['opened'], 1)
        peer_round = self.controller.project_snapshot(self.project_id, self.owner)['data']['peer_rounds'][0]
        self.assertEqual({item['task_id'] for item in peer_round['reviewed_tasks']},
                         {task['id'] for task in tasks})
        self.assertEqual({item['fingerprint'] for item in peer_round['reviewed_tasks']}, set(fingerprints))

    def test_goal_continuation_uses_exact_selected_owner_and_scoped_principal(self):
        route = {'id': 'astra-owner', 'provider': 'codex', 'profile': str(self.root / 'profile-a'),
                 'model': 'astra', 'account_pool_id': 'pool-a', 'enabled': True,
                 'trusted': True, 'state': 'ready'}
        owner_handle = {'runtime': 'codex', 'profile': route['profile'], 'workspace': str(self.root),
            'route_id': route['id'], 'thread_id': 'astra-session', 'native_session_id': 'astra-session',
            'turn_id': 'turn-one', 'requested_model': 'astra', 'observed_model': 'astra', 'read_only': True}
        seen = []
        principals = self.principals
        launch_lock = threading.Lock()
        class Runtime:
            def resume(self, handle, packet):
                assert not launch_lock.locked()
                token = Path(packet['principal_file']).read_text()
                seen.append({'handle': handle, 'packet': packet,
                             'principal': principals.authenticate(token)})
                return {'state': 'running', 'observed': False,
                    'handle': {**owner_handle, 'turn_id': 'turn-two'}}
            def observe(self, _handle):
                return {'state': 'awaiting_review', 'observed': True,
                    'handle': {**owner_handle, 'turn_id': 'turn-two'}}
            def result(self, _handle):
                return {'state': 'awaiting_review', 'output': 'I recommend a bounded experiment'}
        self.controller = PrismController(self.store, state_dir=self.root / 'controller',
            routes=[route], route_selector=lambda _project, _task: {'candidates': [route]},
            runtime_factory=lambda _route: Runtime())
        self.call('autonomy.configure', {'enabled': True, 'max_tasks_per_wave': 2,
            'max_waves': 3, 'allowed_paths': []}, self.operator)
        with self.store.connect() as db:
            db.execute("UPDATE prism_projects SET goal='Finish adapter' WHERE id=?", (self.project_id,))
        self.controller.native_sessions.bind(owner_handle)
        self.controller.conversations.bind_session(self.project_id, {
            'runtime': 'codex', 'route_id': route['id'], 'profile_scope': route['profile'],
            'native_session_id': 'astra-session', 'workspace': str(self.root)},
            self.sources['astra-session'])
        round_row = self.controller.deliberations.open(self.project_id, 'Which bounded experiment?', 1, 'owner-goal')
        self.controller.deliberations.record(round_row['id'], 'astra', 'proposal', 'Option A',
            ['source:a'], self.receipt('astra-session'), 'a')
        self.controller.deliberations.record(round_row['id'], 'opus', 'proposal', 'Option B',
            ['source:b'], self.receipt('opus-session'), 'b')
        self.controller.deliberations.reveal(round_row['id'], 1)
        self.controller.deliberations.record(round_row['id'], 'astra', 'challenge', 'A challenges B',
            ['source:a'], self.receipt('astra-session'), 'c')
        self.controller.deliberations.record(round_row['id'], 'opus', 'challenge', 'B challenges A',
            ['source:b'], self.receipt('opus-session'), 'd')
        with self.store.connect() as db:
            db.execute('UPDATE native_sessions SET active_attempt_id=? WHERE native_session_id=?',
                       ('unrelated-active-turn', 'astra-session'))
        self.assertEqual(self.controller.poll_goal_reviews(limit=20)['continued'], 0)
        self.assertEqual(len(seen), 0)
        with self.store.connect() as db:
            db.execute('UPDATE native_sessions SET active_attempt_id=NULL WHERE native_session_id=?',
                       ('astra-session',))
        continued = self.controller.poll_goal_reviews(limit=20, launch_lock=launch_lock)
        self.assertEqual(continued['continued'], 1)
        with self.store.connect() as db:
            operation = db.execute("SELECT id FROM external_commands WHERE project_id=? AND action='goal.continue'",
                                   (self.project_id,)).fetchone()
        result = self.controller.ledger.get(operation['id'])
        self.assertEqual(result['state'], 'submitted')
        with self.store.connect() as db:
            db.execute('UPDATE external_commands SET updated_at=? WHERE id=?',
                       (time.time() - 30, operation['id']))
        self.assertEqual(self.controller.poll_goal_reviews(limit=20)['observed'], 1)
        self.assertEqual(self.controller.ledger.get(operation['id'])['state'], 'observed')
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]['handle']['native_session_id'], 'astra-session')
        self.assertIn('Option B', seen[0]['packet']['prompt'])
        self.assertTrue(seen[0]['packet']['read_only'])
        self.assertEqual(seen[0]['principal']['role'], 'owner')
        self.assertEqual(seen[0]['principal']['session_id'], 'astra-session')
        self.assertIn('wave.next', seen[0]['principal']['allowed_actions'])
        self.assertNotIn('github.merge', seen[0]['principal']['allowed_actions'])
        with self.store.connect() as db:
            message = db.execute('SELECT kind,author_kind FROM prism_messages WHERE command_id=?',
                                 (operation['id'],)).fetchone()
        self.assertEqual((message['kind'], message['author_kind']), ('system', 'system'))
        self.assertFalse(Path(seen[0]['packet']['principal_file']).exists())
        self.assertEqual(self.controller.deliberations.get(self.project_id, round_row['id'])['state'], 'revealed')
        self.assertEqual(self.controller.poll_goal_reviews(limit=20)['continued'], 0)
        self.assertEqual(len(seen), 1)
        with self.store.connect() as db:
            db.execute("UPDATE prism_projects SET generation=2,owner_session_id='new-owner' WHERE id=?",
                       (self.project_id,))
        with self.assertRaisesRegex(ValueError, 'previous integration owner'):
            self.call('goal.continue', {'round_id': round_row['id']}, self.operator)

    def test_unknown_owner_continuation_never_launches_another_turn(self):
        route = {'id': 'astra-owner', 'provider': 'codex', 'profile': str(self.root / 'profile-a'),
                 'model': 'astra', 'account_pool_id': 'pool-a', 'enabled': True,
                 'trusted': True, 'state': 'ready'}
        handle = {'runtime': 'codex', 'profile': route['profile'], 'workspace': str(self.root),
            'route_id': route['id'], 'thread_id': 'astra-session', 'native_session_id': 'astra-session',
            'turn_id': 'turn-one', 'requested_model': 'astra', 'observed_model': 'astra', 'read_only': True}
        calls = []
        class Runtime:
            def resume(self, _handle, _packet):
                calls.append('resume')
                raise RuntimeError('native acknowledgement lost')
        self.controller = PrismController(self.store, state_dir=self.root / 'controller',
            routes=[route], route_selector=lambda _project, _task: {'candidates': [route]},
            runtime_factory=lambda _route: Runtime())
        self.call('autonomy.configure', {'enabled': True, 'max_tasks_per_wave': 2,
            'max_waves': 3, 'allowed_paths': []}, self.operator)
        with self.store.connect() as db:
            db.execute("UPDATE prism_projects SET goal='Finish adapter' WHERE id=?", (self.project_id,))
        self.controller.native_sessions.bind(handle)
        self.controller.conversations.bind_session(self.project_id, {
            'runtime': 'codex', 'route_id': route['id'], 'profile_scope': route['profile'],
            'native_session_id': 'astra-session', 'workspace': str(self.root)},
            self.sources['astra-session'])
        round_row = self.controller.deliberations.open(self.project_id, 'Which choice?', 1, 'unknown-owner')
        for actor, kind, body, key in [('astra', 'proposal', 'Option A', 'a'),
                                        ('opus', 'proposal', 'Option B', 'b')]:
            self.controller.deliberations.record(round_row['id'], actor, kind, body, ['source:' + key],
                self.receipt('astra-session' if actor == 'astra' else 'opus-session'), key)
        self.controller.deliberations.reveal(round_row['id'], 1)
        for actor, body, key in [('astra', 'A challenges B', 'c'), ('opus', 'B challenges A', 'd')]:
            self.controller.deliberations.record(round_row['id'], actor, 'challenge', body,
                ['source:' + key], self.receipt('astra-session' if actor == 'astra' else 'opus-session'), key)
        self.assertEqual(self.controller.poll_goal_reviews(limit=20)['continued'], 1)
        self.assertEqual(self.controller.poll_goal_reviews(limit=20)['continued'], 0)
        self.assertEqual(calls, ['resume'])
        self.assertEqual(self.controller.project_snapshot(self.project_id, self.owner)['data']['goal_manager']['state'],
                         'needs_reconcile')

    def test_review_to_owner_decision_to_worker_start_is_one_goal_cycle(self):
        (self.root / 'result.txt').write_text('verified first result', encoding='utf-8')
        first = self.controller._create_task(self.project_id, {'title': 'First experiment'}, 1, 'goal-cycle-first')
        with self.store.connect() as db:
            db.execute("UPDATE jobs SET state='awaiting_review' WHERE id=?", (first['id'],))
            db.execute("UPDATE prism_projects SET goal='Finish adapter' WHERE id=?", (self.project_id,))
        route = {'id': 'astra-owner', 'provider': 'codex', 'profile': str(self.root / 'profile-a'),
                 'model': 'astra', 'account_pool_id': 'pool-a', 'enabled': True,
                 'trusted': True, 'state': 'ready'}
        owner_handle = {'runtime': 'codex', 'profile': route['profile'], 'workspace': str(self.root),
            'route_id': route['id'], 'thread_id': 'astra-session', 'native_session_id': 'astra-session',
            'turn_id': 'turn-one', 'requested_model': 'astra', 'observed_model': 'astra', 'read_only': True}
        starts = []
        store, workspace = self.store, str(self.root)
        class Dispatcher:
            def start(self, task_id, *, route_id, command_id):
                starts.append(task_id)
                with store.connect() as db:
                    db.execute("UPDATE jobs SET state='running',version=version+1 WHERE id=?", (task_id,))
                native_id = str(uuid.uuid4())
                return {'state': 'running', 'observed': True, 'handle': {
                    'runtime': 'codex', 'profile': route['profile'], 'workspace': workspace,
                    'route_id': route_id, 'thread_id': native_id, 'native_session_id': native_id,
                    'requested_model': 'astra', 'observed_model': 'astra', 'read_only': True}}
        class OwnerRuntime:
            def resume(runtime_self, _handle, packet):
                token = Path(packet['principal_file']).read_text()
                current = self.controller.deliberations.get(self.project_id, round_id)
                self.call('peer.decide', {'round_id': round_id, 'choice': 'read tests',
                    'rationale': 'The accepted result and peer challenges support a read-only test pass',
                    'source_refs': [first['id']]}, token)
                self.call('wave.next', {'round_id': round_id, 'tasks': [
                    {'title': 'Read adapter tests', 'paths': [], 'depends_on': [first['id']]}]}, token)
                self.assertEqual(current['state'], 'revealed')
                return {'state': 'awaiting_review', 'observed': True,
                    'handle': {**owner_handle, 'turn_id': 'turn-two'},
                    'output': {'output': 'Next wave created'}, 'evidence_ref': 'owner-cycle'}
        self.controller = PrismController(self.store, state_dir=self.root / 'controller',
            dispatcher=Dispatcher(), routes=[route],
            route_selector=lambda _project, _task: {'candidates': [route], 'route_id': route['id']},
            runtime_factory=lambda _route: OwnerRuntime())
        self.call('autonomy.configure', {'enabled': True, 'max_tasks_per_wave': 2,
            'max_waves': 3, 'allowed_paths': []}, self.operator)
        secret = 'prism-test-reviewer-secret-' * 2
        checks = [{'name': 'experiment', 'passed': True, 'evidence': 'result.txt'}]
        reviews = Reviews(self.store, secret)
        captured = reviews.capture(first['id'], secret, 0, ['result.txt'], checks)
        reviews.decide(first['id'], secret, 0, ['result.txt'], checks, captured['fingerprint'], 'accepted')
        self.controller.native_sessions.bind(owner_handle)
        self.controller.conversations.bind_session(self.project_id, {
            'runtime': 'codex', 'route_id': route['id'], 'profile_scope': route['profile'],
            'native_session_id': 'astra-session', 'workspace': workspace}, self.sources['astra-session'])
        round_row = self.controller.deliberations.open(self.project_id, 'What should follow?', 1, 'goal-cycle-round',
            [{'task_id': first['id'], 'fingerprint': captured['fingerprint']}])
        round_id = round_row['id']
        self.controller.deliberations.record(round_id, 'astra', 'proposal', 'Read tests', [first['id']],
            self.receipt('astra-session'), 'a')
        self.controller.deliberations.record(round_id, 'opus', 'proposal', 'Inspect API', [first['id']],
            self.receipt('opus-session'), 'b')
        self.controller.deliberations.reveal(round_id, 1)
        self.controller.deliberations.record(round_id, 'astra', 'challenge', 'Tests first', [first['id']],
            self.receipt('astra-session'), 'c')
        self.controller.deliberations.record(round_id, 'opus', 'challenge', 'API can follow', [first['id']],
            self.receipt('opus-session'), 'd')
        self.assertEqual(self.controller.poll_goal_reviews(limit=20)['continued'], 1)
        self.assertEqual(self.controller.deliberations.get(self.project_id, round_id)['choice'], 'read tests')
        self.assertEqual(self.controller.poll_goal_reviews(limit=20)['dispatched'], 1)
        self.assertEqual(len(starts), 1)
        self.assertEqual(self.controller.poll_goal_reviews(limit=20)['dispatched'], 0)
        self.assertEqual(len(starts), 1)

    def test_reviewed_decision_creates_one_bounded_next_wave(self):
        (self.root / 'result.txt').write_text('experiment result', encoding='utf-8')
        task = self.controller._create_task(self.project_id, {'title': 'First wave experiment'}, 1, 'experiment')
        with self.store.connect() as db:
            db.execute("UPDATE jobs SET state='awaiting_review' WHERE id=?", (task['id'],))
            db.execute("UPDATE prism_projects SET goal='Ship adapter',policy_json=? WHERE id=?",
                       (json.dumps({'autonomy': {'enabled': True, 'max_tasks_per_wave': 2,
                        'max_waves': 3, 'allowed_paths': ['adapters']}}), self.project_id))
        secret = 'prism-test-reviewer-secret-' * 2
        checks = [{'name': 'experiment', 'passed': True, 'evidence': 'result.txt'}]
        reviews = Reviews(self.store, secret)
        captured = reviews.capture(task['id'], secret, 0, ['result.txt'], checks)
        reviews.decide(task['id'], secret, 0, ['result.txt'], checks, captured['fingerprint'], 'accepted')
        reviewed = [{'task_id': task['id'], 'fingerprint': captured['fingerprint']}]
        self.call('peer.open', {'question': 'What is the second wave?',
                                'reviewed_tasks': reviewed}, self.owner)
        round_id = self.controller.project_snapshot(self.project_id, self.owner)['data']['peer_rounds'][0]['id']
        self.proposal(round_id, 'astra-session', self.owner, 'Add a focused adapter')
        self.proposal(round_id, 'opus-session', self.peer, 'First test a boundary')
        self.call('peer.reveal', {'round_id': round_id}, self.owner)
        self.call('peer.decide', {'round_id': round_id, 'choice': 'focused adapter',
            'rationale': 'Reviewed experiment supports this direction',
            'source_refs': [task['id']]}, self.owner)
        params = {'round_id': round_id, 'tasks': [{'title': 'Implement adapter boundary',
                  'description': 'Apply the reviewed direction', 'criteria': ['Boundary is tested'],
                  'paths': ['adapters/example.py'], 'depends_on': [task['id']]}]}
        issued = self.principals.issue('owner', project_id=self.project_id, generation=1,
            session_id='astra-session', allowed_actions=['wave.next', 'project.read'])['token']
        with self.store.connect() as db:
            revision = db.execute('SELECT revision FROM prism_projects WHERE id=?', (self.project_id,)).fetchone()[0]
        request_id = str(uuid.uuid4())
        created = self.call('wave.next', params, issued, request_id, expected_revision=revision)
        self.assertEqual(created['status'], 'completed')
        replay = self.call('wave.next', params, issued, request_id, expected_revision=revision)
        self.assertEqual(replay['operation_id'], created['operation_id'])
        tasks = self.controller.project_snapshot(self.project_id, self.owner)['data']['tasks']
        self.assertEqual(len(tasks), 2)
        self.assertEqual(tasks[-1]['depends_on'], [task['id']])
        self.assertEqual(tasks[-1]['state'], 'queued')
        with self.assertRaises(ValueError):
            self.call('wave.next', params, issued)
        class NeverStart:
            def start(self, *_args, **_kwargs):
                raise AssertionError('no route was eligible')
        self.controller = PrismController(self.store, state_dir=self.root / 'controller',
            dispatcher=NeverStart(), route_selector=lambda _project, _task: {'route_id': None})
        dispatch_token = self.principals.issue('owner', project_id=self.project_id, generation=1,
            session_id='astra-session', allowed_actions=['wave.dispatch', 'task.start'])['token']
        dispatched = self.call('wave.dispatch', {'wave_operation_id': created['operation_id']}, dispatch_token)
        self.assertEqual(dispatched['status'], 'completed')
        receipt = self.controller.ledger.get(dispatched['operation_id'])['result']
        self.assertEqual(receipt['started'], [])
        self.assertEqual(receipt['blocked'][0]['reason'], 'no eligible fresh worker route')
        self.assertEqual(self.controller.project_snapshot(self.project_id, self.owner)['data']['goal_manager']['state'],
                         'workers_blocked')
        self.call('autonomy.configure', {'enabled': True, 'max_tasks_per_wave': 2,
            'max_waves': 3, 'allowed_paths': []}, self.operator)
        with self.assertRaisesRegex(ValueError, 'scope'):
            self.call('wave.dispatch', {'wave_operation_id': created['operation_id']}, dispatch_token)
        self.call('autonomy.configure', {'enabled': True, 'max_tasks_per_wave': 2,
            'max_waves': 3, 'allowed_paths': ['adapters']}, self.operator)
        (self.root / 'result.txt').write_text('changed after accepted review', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'reviewed worker evidence'):
            self.call('wave.dispatch', {'wave_operation_id': created['operation_id']}, dispatch_token)

    def test_next_wave_cannot_use_stale_review_or_expand_write_scope(self):
        (self.root / 'result.txt').write_text('experiment result', encoding='utf-8')
        task = self.controller._create_task(self.project_id, {'title': 'First wave experiment'}, 1, 'experiment')
        with self.store.connect() as db:
            db.execute("UPDATE jobs SET state='awaiting_review' WHERE id=?", (task['id'],))
            db.execute("UPDATE prism_projects SET goal='Ship adapter',policy_json=? WHERE id=?",
                       (json.dumps({'autonomy': {'enabled': True, 'max_tasks_per_wave': 1,
                        'allowed_paths': ['adapters']}}), self.project_id))
        secret = 'prism-test-reviewer-secret-' * 2
        checks = [{'name': 'experiment', 'passed': True, 'evidence': 'result.txt'}]
        reviews = Reviews(self.store, secret)
        captured = reviews.capture(task['id'], secret, 0, ['result.txt'], checks)
        reviews.decide(task['id'], secret, 0, ['result.txt'], checks, captured['fingerprint'], 'accepted')
        reviewed = [{'task_id': task['id'], 'fingerprint': captured['fingerprint']}]
        round_row = self.controller.deliberations.open(self.project_id, 'Next direction?', 1, 'round', reviewed)
        self.controller.deliberations.record(round_row['id'], 'astra', 'proposal', 'Adapter', [task['id']],
            self.receipt('astra-session'), 'a')
        self.controller.deliberations.record(round_row['id'], 'opus', 'proposal', 'Boundary', [task['id']],
            self.receipt('opus-session'), 'b')
        self.controller.deliberations.reveal(round_row['id'], 1)
        self.controller.deliberations.decide(round_row['id'], 'astra-session', 1, 'adapter',
            'Reviewed result', [task['id']])
        issued = self.principals.issue('owner', project_id=self.project_id, generation=1,
            session_id='astra-session', allowed_actions=['wave.next'])['token']
        outside = {'round_id': round_row['id'], 'tasks': [{'title': 'Outside scope',
                   'paths': ['other/file.py'], 'depends_on': [task['id']]}]}
        with self.assertRaises(ValueError):
            self.call('wave.next', outside, issued)
        with self.assertRaisesRegex(ValueError, 'dependency'):
            self.call('wave.next', {'round_id': round_row['id'], 'tasks': [
                {'title': 'Missing review dependency', 'paths': ['adapters/file.py']}]}, issued)
        (self.root / 'result.txt').write_text('changed', encoding='utf-8')
        inside = {'round_id': round_row['id'], 'tasks': [{'title': 'Inside scope',
                  'paths': ['adapters/file.py'], 'depends_on': [task['id']]}]}
        with self.assertRaises(ValueError):
            self.call('wave.next', inside, issued)

    def test_only_operator_can_set_bounded_autonomy(self):
        params = {'enabled': True, 'max_tasks_per_wave': 2, 'max_waves': 3,
                  'allowed_paths': ['adapters']}
        with self.assertRaises(ValueError):
            self.call('autonomy.configure', params, self.owner)
        with self.assertRaises(ValueError):
            self.call('autonomy.configure', params, self.worker)
        set_result = self.call('autonomy.configure', params, self.operator)
        self.assertEqual(set_result['status'], 'completed')
        project = self.controller.project_snapshot(self.project_id, self.owner)['data']['project']
        self.assertEqual(project['autonomy'], params)
        with self.assertRaises(ValueError):
            self.call('autonomy.configure', {**params, 'allowed_paths': ['../other']}, self.operator)
        routes = [
            {'id': 'astra-route', 'provider': 'codex', 'model': 'astra', 'enabled': True, 'trusted': True},
            {'id': 'opus-route', 'provider': 'claude', 'model': 'opus', 'enabled': True, 'trusted': True},
        ]
        self.controller = PrismController(self.store, state_dir=self.root / 'controller', routes=routes)
        configured = {**params, 'peer_route_ids': ['astra-route', 'opus-route']}
        self.assertEqual(self.call('autonomy.configure', configured, self.operator)['status'], 'completed')
        with self.assertRaises(ValueError):
            self.call('autonomy.configure', {**params, 'peer_route_ids': ['astra-route']}, self.operator)
        with self.assertRaises(ValueError):
            self.call('autonomy.configure', {**params, 'peer_route_ids': ['astra-route', 'astra-route']}, self.operator)

    def test_wave_dispatch_uses_existing_task_start_once(self):
        (self.root / 'result.txt').write_text('accepted result', encoding='utf-8')
        first = self.controller._create_task(self.project_id, {'title': 'First experiment'}, 1, 'first')
        with self.store.connect() as db:
            db.execute("UPDATE jobs SET state='awaiting_review' WHERE id=?", (first['id'],))
            db.execute("UPDATE prism_projects SET goal='Finish project',policy_json=? WHERE id=?",
                       (json.dumps({'autonomy': {'enabled': True, 'max_tasks_per_wave': 2,
                        'max_waves': 3, 'allowed_paths': []}}), self.project_id))
        secret = 'prism-test-reviewer-secret-' * 2
        checks = [{'name': 'experiment', 'passed': True, 'evidence': 'result.txt'}]
        reviews = Reviews(self.store, secret)
        captured = reviews.capture(first['id'], secret, 0, ['result.txt'], checks)
        reviews.decide(first['id'], secret, 0, ['result.txt'], checks, captured['fingerprint'], 'accepted')
        round_row = self.controller.deliberations.open(self.project_id, 'Next wave?', 1, 'next-round',
            [{'task_id': first['id'], 'fingerprint': captured['fingerprint']}])
        self.controller.deliberations.record(round_row['id'], 'astra', 'proposal', 'Read docs', [first['id']],
            self.receipt('astra-session'), 'a')
        self.controller.deliberations.record(round_row['id'], 'opus', 'proposal', 'Read tests', [first['id']],
            self.receipt('opus-session'), 'b')
        self.controller.deliberations.reveal(round_row['id'], 1)
        self.controller.deliberations.decide(round_row['id'], 'astra-session', 1, 'read docs',
            'Both proposals agree on read-only analysis', [first['id']])
        owner = self.principals.issue('owner', project_id=self.project_id, generation=1,
            session_id='astra-session', allowed_actions=['wave.next', 'wave.dispatch', 'task.start'])['token']
        wave = self.call('wave.next', {'round_id': round_row['id'], 'tasks': [
            {'title': 'Read documentation', 'paths': [], 'depends_on': [first['id']]}]}, owner)
        route = {'id': 'codex-read', 'provider': 'codex', 'profile': str(self.root / 'profile'),
                 'model': 'astra', 'enabled': True, 'trusted': True, 'state': 'ready'}
        calls = []
        store, workspace = self.store, str(self.root)
        class Dispatcher:
            def start(self, task_id, *, route_id, command_id):
                calls.append((task_id, route_id, command_id))
                with store.connect() as db:
                    db.execute("UPDATE jobs SET state='running',version=version+1 WHERE id=?", (task_id,))
                native_id = str(uuid.uuid4())
                return {'state': 'running', 'observed': True, 'handle': {
                    'runtime': 'codex', 'profile': route['profile'], 'workspace': workspace,
                    'route_id': route_id, 'thread_id': native_id, 'native_session_id': native_id,
                    'requested_model': 'astra', 'observed_model': 'astra', 'read_only': True}}
        self.controller = PrismController(self.store, state_dir=self.root / 'controller',
            dispatcher=Dispatcher(), routes=[route],
            route_selector=lambda _project, _task: {'route_id': route['id']})
        dispatch_token = self.principals.issue('operator',
            allowed_actions=['wave.dispatch', 'task.start'])['token']
        with self.store.connect() as db:
            revision = db.execute('SELECT revision FROM prism_projects WHERE id=?', (self.project_id,)).fetchone()[0]
        request_id = str(uuid.uuid4())
        dispatched = self.call('wave.dispatch', {'wave_operation_id': wave['operation_id']},
                               dispatch_token, request_id, expected_revision=revision)
        self.assertEqual(dispatched['status'], 'completed')
        receipt = self.controller.ledger.get(dispatched['operation_id'])['result']
        self.assertEqual(receipt['started'][0]['status'], 'accepted')
        self.assertEqual(len(calls), 1)
        replay = self.call('wave.dispatch', {'wave_operation_id': wave['operation_id']},
                           dispatch_token, request_id, expected_revision=revision)
        self.assertEqual(replay['operation_id'], dispatched['operation_id'])
        self.assertEqual(len(calls), 1)
        operator_id = self.principals.authenticate(self.operator)['principal_id']
        with self.store.connect() as db:
            db.execute('UPDATE external_commands SET principal_id=? WHERE id=?',
                       (operator_id, wave['operation_id']))
        with self.assertRaisesRegex(ValueError, 'selected-owner wave'):
            self.call('wave.dispatch', {'wave_operation_id': wave['operation_id']}, dispatch_token)

    def test_manager_dispatches_owner_approved_wave_once(self):
        (self.root / 'result.txt').write_text('accepted result', encoding='utf-8')
        first = self.controller._create_task(self.project_id, {'title': 'First experiment'}, 1, 'auto-first')
        with self.store.connect() as db:
            db.execute("UPDATE jobs SET state='awaiting_review' WHERE id=?", (first['id'],))
            db.execute("UPDATE prism_projects SET goal='Finish project',policy_json=? WHERE id=?",
                (json.dumps({'autonomy_enabled_at': time.time() - 1,
                    'autonomy': {'enabled': True, 'max_tasks_per_wave': 2,
                                 'max_waves': 3, 'allowed_paths': []}}), self.project_id))
        secret = 'prism-test-reviewer-secret-' * 2
        reviews = Reviews(self.store, secret)
        checks = [{'name': 'experiment', 'passed': True, 'evidence': 'result.txt'}]
        captured = reviews.capture(first['id'], secret, 0, ['result.txt'], checks)
        reviews.decide(first['id'], secret, 0, ['result.txt'], checks, captured['fingerprint'], 'accepted')
        round_row = self.controller.deliberations.open(self.project_id, 'Next wave?', 1, 'auto-next',
            [{'task_id': first['id'], 'fingerprint': captured['fingerprint']}])
        self.controller.deliberations.record(round_row['id'], 'astra', 'proposal', 'Read docs',
            [first['id']], self.receipt('astra-session'), 'a')
        self.controller.deliberations.record(round_row['id'], 'opus', 'proposal', 'Read tests',
            [first['id']], self.receipt('opus-session'), 'b')
        self.controller.deliberations.reveal(round_row['id'], 1)
        self.controller.deliberations.decide(round_row['id'], 'astra-session', 1, 'read docs',
            'Both results support analysis', [first['id']])
        owner = self.principals.issue('owner', project_id=self.project_id, generation=1,
            session_id='astra-session', allowed_actions=['wave.next'])['token']
        wave = self.call('wave.next', {'round_id': round_row['id'], 'tasks': [
            {'title': 'Read documentation', 'paths': [], 'depends_on': [first['id']]}]}, owner)
        route = {'id': 'codex-read', 'provider': 'codex', 'profile': str(self.root / 'profile'),
                 'model': 'astra', 'enabled': True, 'trusted': True, 'state': 'ready'}
        calls = []
        store, workspace = self.store, str(self.root)
        launch_lock = threading.Lock()
        class Dispatcher:
            def start(self, task_id, *, route_id, command_id):
                assert launch_lock.locked()
                calls.append(task_id)
                with store.connect() as db:
                    db.execute("UPDATE jobs SET state='running',version=version+1 WHERE id=?", (task_id,))
                native_id = str(uuid.uuid4())
                return {'state': 'running', 'observed': True, 'handle': {
                    'runtime': 'codex', 'profile': route['profile'], 'workspace': workspace,
                    'route_id': route_id, 'thread_id': native_id, 'native_session_id': native_id,
                    'requested_model': 'astra', 'observed_model': 'astra', 'read_only': True}}
        self.controller = PrismController(self.store, state_dir=self.root / 'controller',
            dispatcher=Dispatcher(), routes=[route],
            route_selector=lambda _project, _task: {'route_id': route['id']})
        self.assertEqual(self.controller.poll_goal_reviews(limit=20, launch_lock=launch_lock)['dispatched'], 1)
        self.assertEqual(self.controller.poll_goal_reviews(limit=20)['dispatched'], 0)
        self.assertEqual(len(calls), 1)
        with self.store.connect() as db:
            dispatch = db.execute("SELECT result_json FROM external_commands WHERE action='wave.dispatch' "
                "AND target_id=?", (wave['operation_id'],)).fetchone()
        self.assertEqual(json.loads(dispatch['result_json'])['started'][0]['status'], 'accepted')


if __name__ == '__main__':
    unittest.main()
