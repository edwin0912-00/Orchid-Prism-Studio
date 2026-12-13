from pathlib import Path
import sqlite3
import tempfile
import unittest
import migrations


class MigrationAcceptance(unittest.TestCase):
    def test_matching_columns_without_uniqueness_are_not_compatible(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'ledger.sqlite'
            db=sqlite3.connect(path)
            try:
                db.execute('CREATE TABLE native_runs(job_id TEXT, runtime TEXT NOT NULL, native_id TEXT NOT NULL)')
                db.commit()
            finally:db.close()
            with self.assertRaises(ValueError):migrations.migrate(path)

    def test_future_database_permissions_are_not_modified(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'future.sqlite'
            db=sqlite3.connect(path)
            try:db.execute('PRAGMA user_version=99')
            finally:db.close()
            path.chmod(0o640)
            before=path.read_bytes()
            with self.assertRaises(ValueError):migrations.migrate(path)
            self.assertEqual(path.stat().st_mode & 0o777,0o640)
            self.assertEqual(path.read_bytes(),before)


if __name__=='__main__':unittest.main()
