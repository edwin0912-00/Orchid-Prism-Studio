from pathlib import Path
import sqlite3
import tempfile
import unittest

from attempts import Attempts
from board import Store
from review import Reviews


class MigrationIntegration(unittest.TestCase):
    def test_backup_includes_committed_wal_pages(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory).resolve();database=root/'state.sqlite'
            Store(database)
            writer=sqlite3.connect(database)
            try:
                writer.execute('PRAGMA journal_mode=WAL')
                writer.execute('PRAGMA wal_autocheckpoint=0')
                writer.execute('PRAGMA user_version=0')
                writer.execute("INSERT INTO events(job_id,state,at) VALUES('wal-fixture','queued',1)")
                writer.commit()
                self.assertTrue(Path(str(database)+'-wal').stat().st_size>0)
                upgraded=Store(database)
                backup=sqlite3.connect(upgraded.schema['backup_path'])
                try:
                    self.assertEqual(backup.execute("SELECT count(*) FROM events WHERE job_id='wal-fixture'").fetchone()[0],1)
                    self.assertEqual(backup.execute('PRAGMA user_version').fetchone()[0],0)
                finally:backup.close()
            finally:writer.close()

    def test_legacy_ledger_preserves_native_attempt_and_review(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory).resolve()
            source=root/'source.txt';source.write_text('accepted source')
            database=root/'state.sqlite'
            store=Store(database)
            job=store.submit('fixture','migration fixture',str(root))
            token=store.claim(job,'fixture-owner')
            attempts=Attempts(store)
            attempt=attempts.prepare(job,token,'request','hash','antigravity','antigravity-configured')
            attempts.acknowledge(attempt['id'],token,'fixture-native-id')
            attempts.observe(attempt['id'],token,'awaiting_review')
            reviewer='separate-reviewer-token-for-fixture-123'
            checks=[{'name':'fixture-check','passed':True,'evidence':'fixture receipt'}]
            version=store.list()[0]['version']
            reviews=Reviews(store,reviewer)
            captured=reviews.capture(job,reviewer,version,['source.txt'],checks)
            reviews.decide(job,reviewer,version,['source.txt'],checks,captured['fingerprint'],'accepted')
            # v0 is the exact unversioned schema shipped before migrations.
            with store.connect() as db:db.execute('PRAGMA user_version=0')
            before_jobs=store.list();before_events=store.events()
            reopened=Store(database)
            self.assertTrue(reopened.schema['migrated'])
            backup=Path(reopened.schema['backup_path'])
            self.assertTrue(backup.is_file())
            self.assertEqual(backup.stat().st_mode & 0o777,0o600)
            self.assertEqual(reopened.list(),before_jobs)
            self.assertEqual(reopened.events(),before_events)
            self.assertEqual(Attempts(reopened).get(attempt['id'])['native_id'],'fixture-native-id')
            self.assertTrue(Reviews(reopened,reviewer).review_status(job)['valid'])
            restored=root/'restored.sqlite'
            old=sqlite3.connect(backup);copy=sqlite3.connect(restored)
            try:
                old.backup(copy)
                self.assertEqual(copy.execute('PRAGMA user_version').fetchone()[0],0)
                self.assertEqual(copy.execute('SELECT token FROM jobs WHERE id=?',(job,)).fetchone()[0],token)
            finally:old.close();copy.close()
            self.assertFalse(Store(database).schema['migrated'])


if __name__=='__main__':unittest.main()
