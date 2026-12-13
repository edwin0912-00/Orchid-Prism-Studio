import concurrent.futures
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from board import Store
from handoff import ProjectHandoffs
import migrations


class PrismMigrationTests(unittest.TestCase):
    def test_upgrade_preserves_identity_native_history_and_private_backup(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            store = Store(root / 'state.sqlite')
            job = store.submit('request', 'Read sources', root)
            token = store.claim(job, 'original-owner')
            store.mark_running(job, token, 'codex', 'real-thread-id')
            project = ProjectHandoffs(store).register('project', str(root), 'original-owner')
            ProjectHandoffs(store).bind_job(project['id'], job)
            result = migrations.migrate_v2(store.path)
            self.assertEqual(result['version'], 2)
            self.assertEqual(Path(result['backup_path']).stat().st_mode & 0o777, 0o600)
            old = sqlite3.connect(result['backup_path'])
            try:
                self.assertEqual(old.execute('PRAGMA user_version').fetchone()[0], 1)
                self.assertEqual(old.execute('SELECT native_id FROM native_runs').fetchone()[0], 'real-thread-id')
            finally:
                old.close()
            reopened = Store(store.path)
            with reopened.connect() as db:
                self.assertEqual(db.execute('PRAGMA foreign_keys').fetchone()[0], 1)
                self.assertEqual(db.execute('SELECT id FROM prism_projects').fetchone()[0], project['id'])
                self.assertEqual(db.execute('SELECT native_id FROM native_runs').fetchone()[0], 'real-thread-id')
                self.assertIsNone(db.execute('SELECT active_attempt_id FROM native_sessions').fetchone())
            self.assertFalse(reopened.schema['migrated'])

    def test_failed_upgrade_rolls_back_v1_exactly(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'state.sqlite'
            store = Store(path)
            job = store.submit('request', 'keep me', temporary)
            statements = migrations._v2_statements()
            with patch.object(migrations, '_v2_statements', return_value=statements[:2] + ['INVALID SQL']):
                with self.assertRaises(sqlite3.OperationalError):
                    migrations.migrate_v2(path)
            with store.connect() as db:
                self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 1)
                self.assertEqual(db.execute('SELECT id FROM jobs').fetchone()[0], job)
                self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='prism_projects'").fetchone())

    def test_concurrent_upgrade_and_foreign_schema_rejection(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'state.sqlite'
            Store(path)
            with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
                results = list(pool.map(lambda _: migrations.migrate_v2(path), range(3)))
            self.assertEqual(sum(r['migrated'] for r in results), 1)
            db = sqlite3.connect(path)
            try:
                db.execute('CREATE TABLE injected(x)')
                db.commit()
            finally:
                db.close()
            with self.assertRaisesRegex(ValueError, 'incompatible'):
                Store(path)

    def test_v2_has_transactional_commands_and_active_only_native_uniqueness(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / 'state.sqlite', schema_version=2)
            with store.connect() as db:
                columns = {r['name'] for r in db.execute('PRAGMA table_info(attempts)')}
                self.assertTrue({'session_ref', 'native_handle_json', 'command_id', 'principal_id', 'generation'} <= columns)
                index = db.execute("SELECT sql FROM sqlite_master WHERE name='idx_attempts_runtime_native'").fetchone()[0]
                self.assertIn("state IN ('dispatching','running','waiting_on_approval','needs_reconcile')", index)
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute("INSERT INTO prism_repositories(id,project_id,workspace) VALUES('r','missing','/tmp')")


if __name__ == '__main__':
    unittest.main()
