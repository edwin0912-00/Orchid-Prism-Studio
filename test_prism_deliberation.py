"""Durable peer decision round acceptance checks."""

from pathlib import Path
import sqlite3
import json
import tempfile
import unittest
from unittest.mock import patch
import uuid

from board import Store
import migrations
from prism_deliberation import DeliberationStore


class DeliberationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'state.sqlite'
        self.store = Store(self.path, schema_version=3)
        self.projects = [str(uuid.uuid4()), str(uuid.uuid4())]
        with self.store.connect() as db:
            for index, project_id in enumerate(self.projects):
                db.execute('''INSERT INTO prism_projects
                    (id,key,workspace,owner_session_id,generation,created_at)
                    VALUES(?,?,?,?,1,1)''',
                    (project_id, f'project-{index}', str(Path(self.tmp.name).resolve()), 'astra'))
        self.upgrade4 = migrations.migrate(self.path, version=4)
        self.upgrade = migrations.migrate(self.path, version=5)
        self.store = Store(self.path, schema_version=5)
        self.ledger = DeliberationStore(self.store)

    def open_round(self):
        return self.ledger.open(self.projects[0], 'Extend or isolate adapter?', 1, 'decision-1')

    def proposal(self, round_id, actor, text, key):
        return self.ledger.record(round_id, actor, 'proposal', text, ['source:adapter'],
                                  {'route_id': actor, 'requested_model': actor,
                                   'observed_model': actor, 'native_session_id': f'{actor}-session',
                                   'source_ref': f'{actor}://session'}, key)

    def test_independent_proposals_reveal_and_reopen(self):
        self.assertTrue(Path(self.upgrade['backup_path']).exists())
        with sqlite3.connect(self.upgrade['backup_path']) as backup:
            self.assertEqual(backup.execute('PRAGMA user_version').fetchone()[0], 4)
            self.assertEqual(backup.execute('SELECT count(*) FROM prism_projects').fetchone()[0], 2)
        with sqlite3.connect(self.upgrade4['backup_path']) as backup:
            self.assertEqual(backup.execute('PRAGMA user_version').fetchone()[0], 3)
        opened = self.open_round()
        first = self.proposal(opened['id'], 'astra', 'Extend adapter', 'proposal-a')
        replay = self.proposal(opened['id'], 'astra', 'Extend adapter', 'proposal-a')
        self.assertEqual(first['id'], replay['id'])
        self.assertEqual(self.ledger.get(self.projects[0], opened['id'], viewer='opus')['entries'], [])
        self.assertEqual(len(self.ledger.get(self.projects[0], opened['id'], viewer='astra')['entries']), 1)
        with self.assertRaises(ValueError):
            self.ledger.record(opened['id'], 'astra', 'proposal', 'Different', ['source:adapter'],
                               {'route_id': 'astra', 'requested_model': 'astra',
                                'observed_model': 'astra', 'native_session_id': 'astra-session',
                                'source_ref': 'astra://session'}, 'proposal-a')
        with self.assertRaises(ValueError):
            self.ledger.reveal(opened['id'], 1)
        self.proposal(opened['id'], 'opus', 'Isolate adapter', 'proposal-b')
        self.assertEqual(self.ledger.get(self.projects[0], opened['id'], viewer='astra')['entries'][0]['actor'], 'astra')
        revealed = self.ledger.reveal(opened['id'], 1)
        self.assertEqual(revealed['state'], 'revealed')
        self.assertEqual(len(self.ledger.get(self.projects[0], opened['id'], viewer='opus')['entries']), 2)
        reopened = DeliberationStore(Store(self.path, schema_version=5))
        self.assertEqual(len(reopened.get(self.projects[0], opened['id'])['entries']), 2)

    def test_owner_and_project_fences(self):
        opened = self.open_round()
        self.proposal(opened['id'], 'astra', 'Extend adapter', 'proposal-a')
        self.proposal(opened['id'], 'opus', 'Isolate adapter', 'proposal-b')
        with self.assertRaises(ValueError):
            self.ledger.get(self.projects[1], opened['id'])
        with self.assertRaises(ValueError):
            self.ledger.decide(opened['id'], 'astra', 1, 'isolate', 'Evidence', ['source:adapter'])
        with self.assertRaises(ValueError):
            self.ledger.reveal(opened['id'], 2)
        self.ledger.reveal(opened['id'], 1)
        with self.assertRaises(ValueError):
            self.ledger.decide(opened['id'], 'opus', 1, 'isolate', 'Evidence', ['source:adapter'])
        with self.store.connect() as db:
            db.execute('UPDATE prism_projects SET generation=2,owner_session_id=? WHERE id=?',
                       ('opus', self.projects[0]))
        with self.assertRaises(ValueError):
            self.ledger.decide(opened['id'], 'astra', 1, 'isolate', 'Evidence', ['source:adapter'])
        with self.assertRaises(ValueError):
            self.ledger.open(self.projects[0], 'Another question?', 1, 'decision-2')

    def test_second_session_of_same_model_is_not_an_independent_peer(self):
        opened = self.open_round()
        self.proposal(opened['id'], 'astra', 'Extend adapter', 'proposal-a')
        with self.assertRaises(ValueError):
            self.ledger.record(opened['id'], 'astra-other-session', 'proposal', 'Extend again',
                ['source:adapter'], {'route_id': 'astra-other-route', 'requested_model': 'astra',
                'observed_model': 'astra', 'native_session_id': 'astra-other-session',
                'source_ref': 'astra://other'}, 'proposal-a2')

    def test_revised_decision_preserves_sources_and_blocks_excess_exchange(self):
        opened = self.open_round()
        self.proposal(opened['id'], 'astra', 'Extend adapter', 'proposal-a')
        self.proposal(opened['id'], 'opus', 'Isolate adapter', 'proposal-b')
        self.ledger.reveal(opened['id'], 1)
        self.ledger.record(opened['id'], 'opus', 'challenge', 'Adapter test failed',
                           ['source:test'], {'route_id': 'opus', 'requested_model': 'opus',
                           'observed_model': 'opus', 'native_session_id': 'opus-session',
                           'source_ref': 'opus://session'}, 'challenge-1')
        decision = self.ledger.decide(opened['id'], 'astra', 1, 'isolate',
                                      'The reviewed test contradicts extension', ['source:test'])
        self.assertEqual(decision['state'], 'decided')
        self.assertEqual(decision['decision_sources'], ['source:test'])
        with self.assertRaises(ValueError):
            self.proposal(opened['id'], 'new-peer', 'New proposal', 'late')

    def test_failed_v4_ddl_keeps_v3_backup_reopenable(self):
        failed = Path(self.tmp.name) / 'failed.sqlite'
        with sqlite3.connect(self.upgrade4['backup_path']) as source, sqlite3.connect(failed) as target:
            source.backup(target)
        real = migrations._v4_statements
        with patch.object(migrations, '_v4_statements', side_effect=lambda: real() + ['CREATE TABLE broken (']):
            with self.assertRaises(sqlite3.OperationalError):
                migrations.migrate(failed, version=4)
        with sqlite3.connect(failed) as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 3)
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='prism_peer_rounds'").fetchone())
        self.assertEqual(Store(failed, schema_version=3).schema['version'], 3)

    def test_failed_v5_ddl_keeps_v4_backup_reopenable(self):
        failed = Path(self.tmp.name) / 'failed-v5.sqlite'
        with sqlite3.connect(self.upgrade['backup_path']) as source, sqlite3.connect(failed) as target:
            source.backup(target)
        real = migrations._v5_statements
        with patch.object(migrations, '_v5_statements', side_effect=lambda: real() + ['CREATE TABLE broken (']):
            with self.assertRaises(sqlite3.OperationalError):
                migrations.migrate(failed, version=5)
        with sqlite3.connect(failed) as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 4)
            columns = {row[1] for row in db.execute('PRAGMA table_info(prism_peer_rounds)')}
            self.assertNotIn('reviewed_tasks_json', columns)
        self.assertEqual(Store(failed, schema_version=4).schema['version'], 4)

    def test_v5_upgrade_preserves_existing_v4_peer_evidence(self):
        previous = Path(self.tmp.name) / 'existing-v4.sqlite'
        with sqlite3.connect(self.upgrade['backup_path']) as source, sqlite3.connect(previous) as target:
            source.backup(target)
        round_id = str(uuid.uuid4())
        with sqlite3.connect(previous) as db:
            db.execute('''INSERT INTO prism_peer_rounds
                (id,project_id,request_key,question,owner_generation,owner_session_id,state,created_at)
                VALUES(?,?,?,?,1,'astra','collecting',1)''',
                (round_id, self.projects[0], 'prior-question', 'Prior v4 question'))
            db.execute('''INSERT INTO prism_peer_entries
                (id,round_id,request_key,actor,kind,text,source_refs_json,route_receipt_json,created_at)
                VALUES(?,?,?,?,?,?,?,?,1)''', (str(uuid.uuid4()), round_id, 'prior-answer', 'astra',
                'proposal', 'Preserved proposal', json.dumps(['source:prior']), json.dumps({
                    'route_id': 'astra', 'requested_model': 'astra', 'observed_model': 'astra',
                    'native_session_id': 'astra-session', 'source_ref': 'astra://session'})))
        migrated = migrations.migrate(previous, version=5)
        self.assertEqual(migrated['version'], 5)
        restored = DeliberationStore(Store(previous, schema_version=5)).get(self.projects[0], round_id,
                                                                              viewer='astra')
        self.assertEqual(restored['reviewed_tasks'], [])
        self.assertEqual(restored['entries'][0]['text'], 'Preserved proposal')


if __name__ == '__main__':
    unittest.main()
