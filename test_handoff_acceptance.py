"""Independent acceptance for project continuity, ownership and checkpoint integrity."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import copy
import json
from pathlib import Path
import re
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from board import Store
from attempts import Attempts
from handoff import ProjectHandoffs
from migrations import HANDOFF_SCHEMA_DDL, migrate


class RootHandoffAcceptance(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.workspace = self.root / 'project'
        self.workspace.mkdir()
        self.store = Store(self.root / 'state.sqlite')
        self.handoffs = ProjectHandoffs(self.store)
        self.project = self.handoffs.register('alpha', str(self.workspace), 'owner-a')
        self.context = dict(goal='Continue the approved work', decisions=[], plan=[],
                            code_refs=[], sources=[], blockers=[])

    def prepare(self, key='handoff-1', owner='owner-a', generation=1, route='route-b'):
        return self.handoffs.prepare(self.project['id'], key, owner, generation, route, self.context)

    def ready(self, key='handoff-1', owner='owner-a', generation=1, native='native-b', route='route-b'):
        h = self.prepare(key, owner, generation, route)
        self.handoffs.record_candidate(h['id'], native, route, h['packet_hash'])
        return h

    def bound_running_job(self):
        job = self.store.submit('bound', 'fixture task only', str(self.workspace))
        token = self.store.claim(job, 'fixture-worker')
        attempts = Attempts(self.store)
        attempt = attempts.prepare(job, token, 'attempt-1', 'hash-1', 'antigravity', 'fixture-route')
        attempts.acknowledge(attempt['id'], token, 'native-worker-1')
        self.handoffs.bind_job(self.project['id'], job)
        return job, token, attempt, attempts

    def worker_rows(self):
        with self.store.connect() as db:
            return {name: [tuple(r) for r in db.execute(f'SELECT * FROM {name} ORDER BY 1')]
                    for name in ('jobs', 'attempts', 'native_runs', 'events')}

    def test_repeated_registration_preserves_successor(self):
        h = self.ready()
        self.handoffs.activate(h['id'], 'owner-a', 1)
        again = self.handoffs.register('alpha', str(self.workspace), 'owner-a')
        self.assertEqual(again['id'], self.project['id'])
        self.assertEqual((again['owner_session_id'], again['generation']), ('native-b', 2))

    def test_preparation_is_immutable_when_workers_advance(self):
        job, token, attempt, attempts = self.bound_running_job()
        h = self.prepare()
        attempts.observe(attempt['id'], token, 'awaiting_review')
        replay = self.prepare()
        self.assertEqual(replay['id'], h['id'])
        self.assertEqual(replay['packet_hash'], h['packet_hash'])
        self.assertEqual(replay['packet'], h['packet'])
        h['packet']['goal'] = 'client mutation'
        self.assertEqual(self.prepare()['packet']['goal'], self.context['goal'])

    def test_boolean_and_number_are_different_replay_inputs(self):
        self.context['plan'] = [{'approved': True}]
        self.prepare()
        self.context['plan'] = [{'approved': 1}]
        with self.assertRaises(ValueError):
            self.prepare()

    def test_classified_auth_failure_can_be_recorded(self):
        h = self.prepare()
        failed = self.handoffs.fail(h['id'], 'authentication required')
        self.assertEqual(failed['failure_reason'], 'authentication required')
        self.assertTrue(self.handoffs.can_control(self.project['id'], 'owner-a', 1))

    def test_source_metadata_is_not_mistaken_for_credentials(self):
        self.context['sources'] = [{'id': 'source-1', 'author': 'user', 'token_usage': 12}]
        self.assertEqual(self.prepare()['packet']['sources'], self.context['sources'])
        for key in ('auth', 'Authorization', 'access_token', 'client_secret', 'api-key'):
            self.context['sources'] = [{key: 'fixture-private-value'}]
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.handoffs.prepare(self.project['id'], 'bad-' + key, 'owner-a', 1,
                                      'route-b', self.context)

    def test_packet_never_contains_execution_credentials(self):
        job, token, attempt, attempts = self.bound_running_job()
        packet = self.prepare()['packet']
        serialized = json.dumps(packet)
        self.assertNotIn(token, serialized)
        self.assertNotIn('owner_token', serialized)
        self.assertNotIn('"token"', serialized)
        self.assertIn('native-worker-1', serialized)
        self.assertEqual({x['id'] for x in packet['jobs']}, {job})
        self.assertEqual({x['id'] for x in packet['attempts']}, {attempt['id']})

    def test_takeover_never_mutates_worker_rows(self):
        self.bound_running_job()
        before = self.worker_rows()
        h = self.ready()
        self.handoffs.activate(h['id'], 'owner-a', 1)
        self.assertEqual(self.worker_rows(), before)

    def test_historical_activation_replay_cannot_report_later_owner(self):
        first = self.ready()
        original = self.handoffs.activate(first['id'], 'owner-a', 1)
        second = self.ready('handoff-2', 'native-b', 2, 'native-c', 'route-c')
        self.handoffs.activate(second['id'], 'native-b', 2)
        replay = self.handoffs.activate(first['id'], 'owner-a', 1)
        self.assertEqual(replay['owner_session_id'], original['owner_session_id'])
        self.assertEqual(replay['generation'], 2)
        self.assertEqual(self.handoffs.get(self.project['id'])['generation'], 3)

    def test_two_ready_successors_have_one_winner(self):
        a = self.ready()
        b = self.ready('other', native='native-c', route='route-c')
        barrier = threading.Barrier(2)
        def activate(h):
            barrier.wait(timeout=5)
            try:
                return self.handoffs.activate(h['id'], 'owner-a', 1)
            except ValueError:
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(activate, (a, b)))
        self.assertEqual(sum(r is not None for r in results), 1)
        self.assertEqual(self.handoffs.get(self.project['id'])['generation'], 2)

    def test_failed_candidate_keeps_incumbent_on_reopen(self):
        h = self.prepare()
        self.handoffs.fail(h['id'], 'candidate unavailable')
        reopened = ProjectHandoffs(Store(self.store.path))
        self.assertTrue(reopened.can_control(self.project['id'], 'owner-a', 1))
        with self.assertRaises(ValueError):
            reopened.record_candidate(h['id'], 'native-b', 'route-b', h['packet_hash'])
        with self.assertRaises(ValueError):
            reopened.activate(h['id'], 'owner-a', 1)

    def test_matching_candidate_receipt_replays_conflicting_one_fails(self):
        h = self.ready()
        replay = self.handoffs.record_candidate(h['id'], 'native-b', 'route-b', h['packet_hash'])
        self.assertEqual(replay['candidate_session_id'], 'native-b')
        with self.assertRaises(ValueError):
            self.handoffs.record_candidate(h['id'], 'native-c', 'route-b', h['packet_hash'])

    def test_wrong_actor_route_hash_and_boolean_generation_rejected(self):
        with self.assertRaises(ValueError):
            self.prepare(owner='impostor')
        with self.assertRaises(ValueError):
            self.prepare(generation=True)
        h = self.prepare()
        for route, digest in [('wrong-route', h['packet_hash']), ('route-b', '0' * 64)]:
            with self.assertRaises(ValueError):
                self.handoffs.record_candidate(h['id'], 'native-b', route, digest)
        try:
            accepted = self.handoffs.can_control(self.project['id'], 'owner-a', True)
        except ValueError:
            accepted = False
        self.assertFalse(accepted)

    def test_bindings_do_not_cross_workspaces_or_projects(self):
        job, _, _, _ = self.bound_running_job()
        other = self.handoffs.register('beta', str(self.workspace), 'owner-other')
        with self.assertRaises(ValueError):
            self.handoffs.bind_job(other['id'], job)
        foreign = self.root / 'foreign'
        foreign.mkdir()
        foreign_job = self.store.submit('foreign', 'fixture only', str(foreign))
        with self.assertRaises(ValueError):
            self.handoffs.bind_job(self.project['id'], foreign_job)

    def test_invalid_context_does_not_prepare_partial_record(self):
        cases = [dict(self.context, extra='unrecognized'),
                 dict(self.context, goal='x' * (1024 * 1024)),
                 dict(self.context, plan=[float('nan')]),
                 dict(self.context, sources=[{'Authorization': 'Bearer fixture-secret'}]),
                 dict(self.context, decisions={1, 2})]
        for context in cases:
            with self.subTest(context_type=type(context.get('decisions')).__name__):
                with self.assertRaises(ValueError):
                    self.handoffs.prepare(self.project['id'], 'bad', 'owner-a', 1, 'route-b', context)
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM prism_handoffs').fetchone()[0], 0)

    def test_update_failure_rolls_back_owner_and_handoff(self):
        h = self.ready()
        original_connect = self.store.connect
        @contextmanager
        def failing_connect():
            with original_connect() as db:
                db.set_authorizer(lambda action, table, column, *_:
                                  sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_UPDATE and table == 'prism_handoffs'
                                  else sqlite3.SQLITE_OK)
                yield db
        with patch.object(self.store, 'connect', failing_connect):
            with self.assertRaises((sqlite3.DatabaseError, ValueError)):
                self.handoffs.activate(h['id'], 'owner-a', 1)
        reopened = ProjectHandoffs(Store(self.store.path))
        self.assertTrue(reopened.can_control(self.project['id'], 'owner-a', 1))
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT state FROM prism_handoffs WHERE id=?', (h['id'],)).fetchone()[0], 'ready')

    def test_schema_missing_check_or_foreign_keys_is_rejected(self):
        variants = {
            'no-check': re.sub(r'CHECK\s*\(\s*generation\s*>\s*0\s*\)', '', HANDOFF_SCHEMA_DDL, flags=re.I),
            'no-fk': re.sub(r',\s*FOREIGN\s+KEY\s*\([^)]+\)\s*REFERENCES\s+\w+\s*\([^)]+\)', '', HANDOFF_SCHEMA_DDL, flags=re.I),
            'literal-case': HANDOFF_SCHEMA_DDL.replace("'ready'", "'READY'"),
        }
        for name, ddl in variants.items():
            with self.subTest(schema=name):
                self.assertNotEqual(ddl, HANDOFF_SCHEMA_DDL)
                path = self.root / (name + '.sqlite')
                store = Store(path)
                with store.connect() as db:
                    db.executescript(ddl)
                with self.assertRaises(ValueError):
                    migrate(path)

    def test_schema_creation_failure_leaves_no_partial_extension(self):
        store = Store(self.root / 'atomic-schema.sqlite')
        original_connect = store.connect
        @contextmanager
        def failing_connect():
            with original_connect() as db:
                db.set_authorizer(lambda action, table, *_:
                                  sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_CREATE_TABLE and table == 'prism_handoffs'
                                  else sqlite3.SQLITE_OK)
                yield db
        with patch.object(store, 'connect', failing_connect):
            with self.assertRaises((sqlite3.DatabaseError, ValueError)):
                ProjectHandoffs(store)
        with store.connect() as db:
            names = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'prism_%'")]
        self.assertEqual(names, [])

    def test_corrupt_saved_packet_cannot_transfer_ownership(self):
        h = self.prepare()
        changed = copy.deepcopy(h['packet'])
        changed['goal'] = 'tampered after checkpoint'
        with self.store.connect() as db:
            db.execute('UPDATE prism_handoffs SET packet_json=? WHERE id=?',
                       (json.dumps(changed), h['id']))
        with self.assertRaises(ValueError):
            self.handoffs.record_candidate(h['id'], 'native-b', 'route-b', h['packet_hash'])
            self.handoffs.activate(h['id'], 'owner-a', 1)
        self.assertTrue(self.handoffs.can_control(self.project['id'], 'owner-a', 1))


if __name__ == '__main__':
    unittest.main()
