"""Comprehensive tests for Orchid versioned SQLite migration engine."""

import concurrent.futures
import multiprocessing
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import tempfile
import threading
import unittest

import migrations


def _create_legacy_db(path: Path) -> None:
    """Helper to create an unversioned legacy database with jobs, events, and native_runs."""
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path))
    try:
        con.executescript("""
            CREATE TABLE jobs (
                id TEXT PRIMARY KEY,
                request_key TEXT UNIQUE NOT NULL,
                fingerprint TEXT NOT NULL,
                task TEXT NOT NULL,
                workspace TEXT NOT NULL,
                state TEXT NOT NULL,
                owner TEXT,
                token TEXT,
                version INTEGER NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL,
                state TEXT NOT NULL,
                at REAL NOT NULL
            );
            CREATE TABLE native_runs (
                job_id TEXT PRIMARY KEY,
                runtime TEXT NOT NULL,
                native_id TEXT NOT NULL,
                UNIQUE(runtime, native_id)
            );
            INSERT INTO jobs VALUES (
                'job-1', 'req-k-1', 'fp-1', 'task-1', '/workspace/1',
                'running', 'owner-alice', 'secret-token-abc', 1, 1000.0, 1005.0
            );
            INSERT INTO jobs VALUES (
                'job-2', 'req-k-2', 'fp-2', 'task-2', '/workspace/2',
                'waiting_on_approval', NULL, NULL, 2, 2000.0, 2005.0
            );
            INSERT INTO events (job_id, state, at) VALUES ('job-1', 'leased', 1000.0);
            INSERT INTO events (job_id, state, at) VALUES ('job-1', 'running', 1001.0);
            INSERT INTO events (job_id, state, at) VALUES ('job-2', 'leased', 2000.0);
            INSERT INTO native_runs VALUES ('job-1', 'codex', 'thread-native-123');
        """)
        con.commit()
    finally:
        con.close()
    os.chmod(path, 0o600)


def _process_worker(path_str: str) -> dict:
    """Worker function for multiprocessing concurrent migration test."""
    return migrations.migrate(path_str)


class TestMigrations(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.dir_path = Path(self.temp_dir.name)

    def tearDown(self):
        self.temp_dir.cleanup()

    # -------------------------------------------------------------------------
    # 1. New DB: brand new path or 0-byte file
    # -------------------------------------------------------------------------
    def test_new_db_brand_new_path(self):
        """Brand new path returns {version: 1, migrated: True, backup_path: None}, all tables/indexes, 0600."""
        db_path = self.dir_path / "new_brand_new.db"
        self.assertFalse(db_path.exists())

        res = migrations.migrate(db_path)
        self.assertEqual(res, {"version": 1, "migrated": True, "backup_path": None})
        self.assertTrue(db_path.exists())

        # Check permissions 0600
        mode = stat.S_IMODE(os.stat(db_path).st_mode)
        self.assertEqual(mode, 0o600)

        # Check tables and user_version
        con = sqlite3.connect(str(db_path))
        try:
            cur = con.cursor()
            version = cur.execute("PRAGMA user_version").fetchone()[0]
            self.assertEqual(version, 1)

            tables = {
                row[0]
                for row in cur.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            }
            expected_tables = {"jobs", "events", "native_runs", "attempts", "reviews"}
            self.assertEqual(tables, expected_tables)

            indexes = {
                row[0]
                for row in cur.execute(
                    "SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            }
            expected_indexes = {"idx_attempts_runtime_native", "idx_reviews_job_id"}
            self.assertEqual(indexes, expected_indexes)
        finally:
            con.close()

        # Verify no backup files were created in the directory
        backups = [f for f in self.dir_path.iterdir() if ".backup." in f.name]
        self.assertEqual(backups, [])

    def test_new_db_zero_byte_file(self):
        """0-byte file returns {version: 1, migrated: True, backup_path: None}, all tables/indexes, 0600."""
        db_path = self.dir_path / "zero_byte.db"
        with open(db_path, "wb") as f:
            pass
        self.assertEqual(db_path.stat().st_size, 0)

        res = migrations.migrate(db_path)
        self.assertEqual(res, {"version": 1, "migrated": True, "backup_path": None})

        # Check permissions 0600
        mode = stat.S_IMODE(os.stat(db_path).st_mode)
        self.assertEqual(mode, 0o600)

        con = sqlite3.connect(str(db_path))
        try:
            cur = con.cursor()
            version = cur.execute("PRAGMA user_version").fetchone()[0]
            self.assertEqual(version, 1)

            tables = {
                row[0]
                for row in cur.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            }
            expected_tables = {"jobs", "events", "native_runs", "attempts", "reviews"}
            self.assertEqual(tables, expected_tables)
        finally:
            con.close()

        backups = [f for f in self.dir_path.iterdir() if ".backup." in f.name]
        self.assertEqual(backups, [])

    # -------------------------------------------------------------------------
    # 2. Legacy jobs preserving token/state/event/native ID after upgrade
    # -------------------------------------------------------------------------
    def test_legacy_jobs_preserves_all_data(self):
        """Unversioned DB with jobs, events, native_runs upgrades and preserves all rows and columns."""
        db_path = self.dir_path / "legacy.db"
        _create_legacy_db(db_path)

        res = migrations.migrate(db_path)
        self.assertEqual(res["version"], 1)
        self.assertTrue(res["migrated"])
        self.assertIsInstance(res["backup_path"], str)
        self.assertTrue(os.path.exists(res["backup_path"]))

        # Verify backup permissions 0600
        backup_mode = stat.S_IMODE(os.stat(res["backup_path"]).st_mode)
        self.assertEqual(backup_mode, 0o600)

        # Verify data preservation in upgraded DB
        con = sqlite3.connect(str(db_path))
        try:
            con.row_factory = sqlite3.Row
            cur = con.cursor()

            version = cur.execute("PRAGMA user_version").fetchone()[0]
            self.assertEqual(version, 1)

            # Check jobs
            jobs = cur.execute("SELECT * FROM jobs ORDER BY id").fetchall()
            self.assertEqual(len(jobs), 2)
            j1 = dict(jobs[0])
            self.assertEqual(j1["id"], "job-1")
            self.assertEqual(j1["token"], "secret-token-abc")
            self.assertEqual(j1["state"], "running")
            self.assertEqual(j1["owner"], "owner-alice")
            self.assertEqual(j1["task"], "task-1")
            self.assertEqual(j1["workspace"], "/workspace/1")
            self.assertEqual(j1["version"], 1)

            j2 = dict(jobs[1])
            self.assertEqual(j2["id"], "job-2")
            self.assertIsNone(j2["token"])
            self.assertEqual(j2["state"], "waiting_on_approval")

            # Check events
            events = cur.execute("SELECT seq, job_id, state, at FROM events ORDER BY seq").fetchall()
            self.assertEqual(len(events), 3)
            self.assertEqual(tuple(events[0]), (1, "job-1", "leased", 1000.0))
            self.assertEqual(tuple(events[1]), (2, "job-1", "running", 1001.0))
            self.assertEqual(tuple(events[2]), (3, "job-2", "leased", 2000.0))

            # Check native_runs
            runs = cur.execute("SELECT job_id, runtime, native_id FROM native_runs").fetchall()
            self.assertEqual(len(runs), 1)
            self.assertEqual(tuple(runs[0]), ("job-1", "codex", "thread-native-123"))

            # Check attempts and reviews tables exist
            att_count = cur.execute("SELECT COUNT(*) FROM attempts").fetchone()[0]
            self.assertEqual(att_count, 0)
            rev_count = cur.execute("SELECT COUNT(*) FROM reviews").fetchone()[0]
            self.assertEqual(rev_count, 0)
        finally:
            con.close()

    # -------------------------------------------------------------------------
    # 3. Existing attempts/reviews preserved
    # -------------------------------------------------------------------------
    def test_existing_attempts_and_reviews_preserved(self):
        """Unversioned DB with existing attempts and reviews rows preserves all rows."""
        db_path = self.dir_path / "attempts_reviews.db"
        con = sqlite3.connect(str(db_path))
        try:
            con.executescript("""
                CREATE TABLE jobs (
                    id TEXT PRIMARY KEY, request_key TEXT UNIQUE NOT NULL,
                    fingerprint TEXT NOT NULL, task TEXT NOT NULL, workspace TEXT NOT NULL,
                    state TEXT NOT NULL, owner TEXT, token TEXT, version INTEGER NOT NULL,
                    created_at REAL NOT NULL, updated_at REAL NOT NULL
                );
                CREATE TABLE events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT NOT NULL, state TEXT NOT NULL, at REAL NOT NULL
                );
                CREATE TABLE native_runs (
                    job_id TEXT PRIMARY KEY, runtime TEXT NOT NULL, native_id TEXT NOT NULL,
                    UNIQUE(runtime, native_id)
                );
                CREATE TABLE attempts (
                    id TEXT PRIMARY KEY, job_id TEXT NOT NULL, request_key TEXT UNIQUE NOT NULL,
                    request_hash TEXT NOT NULL, runtime TEXT NOT NULL, route_id TEXT NOT NULL,
                    owner_token TEXT NOT NULL, native_id TEXT, state TEXT NOT NULL,
                    created_at REAL NOT NULL, updated_at REAL NOT NULL
                );
                CREATE UNIQUE INDEX idx_attempts_runtime_native
                    ON attempts(runtime, native_id) WHERE native_id IS NOT NULL;
                CREATE TABLE reviews (
                    id TEXT PRIMARY KEY, job_id TEXT NOT NULL, job_version INTEGER NOT NULL,
                    fingerprint TEXT NOT NULL, manifest TEXT NOT NULL, checks TEXT NOT NULL,
                    decision TEXT NOT NULL, created_at REAL NOT NULL
                );
                CREATE INDEX idx_reviews_job_id ON reviews(job_id, created_at DESC);

                INSERT INTO attempts VALUES (
                    'att-1', 'job-1', 'rk-1', 'hash-1', 'codex', 'route-fast',
                    'tok-worker-99', 'native-proc-42', 'running', 100.0, 105.0
                );
                INSERT INTO attempts VALUES (
                    'att-2', 'job-1', 'rk-2', 'hash-2', 'claude', 'route-slow',
                    'tok-worker-88', NULL, 'awaiting_review', 110.0, 115.0
                );
                INSERT INTO reviews VALUES (
                    'rev-1', 'job-1', 1, 'fp-rev-1', '{"files":["a.py"]}',
                    '[{"name":"unit","passed":true,"evidence":""}]', 'approved', 120.0
                );
            """)
            con.commit()
        finally:
            con.close()
        os.chmod(db_path, 0o600)

        res = migrations.migrate(db_path)
        self.assertEqual(res["version"], 1)
        self.assertTrue(res["migrated"])
        self.assertIsNotNone(res["backup_path"])

        con = sqlite3.connect(str(db_path))
        try:
            con.row_factory = sqlite3.Row
            cur = con.cursor()

            # Verify attempts rows
            attempts = cur.execute("SELECT * FROM attempts ORDER BY id").fetchall()
            self.assertEqual(len(attempts), 2)
            a1 = dict(attempts[0])
            self.assertEqual(a1["id"], "att-1")
            self.assertEqual(a1["job_id"], "job-1")
            self.assertEqual(a1["request_key"], "rk-1")
            self.assertEqual(a1["owner_token"], "tok-worker-99")
            self.assertEqual(a1["native_id"], "native-proc-42")
            self.assertEqual(a1["state"], "running")

            a2 = dict(attempts[1])
            self.assertEqual(a2["id"], "att-2")
            self.assertIsNone(a2["native_id"])
            self.assertEqual(a2["state"], "awaiting_review")

            # Verify reviews row
            reviews = cur.execute("SELECT * FROM reviews").fetchall()
            self.assertEqual(len(reviews), 1)
            r1 = dict(reviews[0])
            self.assertEqual(r1["id"], "rev-1")
            self.assertEqual(r1["decision"], "approved")
            self.assertEqual(r1["fingerprint"], "fp-rev-1")
            self.assertEqual(r1["manifest"], '{"files":["a.py"]}')
        finally:
            con.close()

    # -------------------------------------------------------------------------
    # 4. Current reopen no backup
    # -------------------------------------------------------------------------
    def test_reopen_current_version_no_backup(self):
        """Calling migrate(path) on an already-migrated DB returns migrated=False and creates no backup."""
        db_path = self.dir_path / "reopen.db"
        _create_legacy_db(db_path)

        # First migration
        res1 = migrations.migrate(db_path)
        self.assertTrue(res1["migrated"])
        self.assertIsNotNone(res1["backup_path"])
        backups_count_1 = len([f for f in self.dir_path.iterdir() if ".backup." in f.name])
        self.assertEqual(backups_count_1, 1)

        # Second call
        res2 = migrations.migrate(db_path)
        self.assertEqual(res2, {"version": 1, "migrated": False, "backup_path": None})
        backups_count_2 = len([f for f in self.dir_path.iterdir() if ".backup." in f.name])
        self.assertEqual(backups_count_2, 1)

        # Third call
        res3 = migrations.migrate(db_path)
        self.assertEqual(res3, {"version": 1, "migrated": False, "backup_path": None})
        backups_count_3 = len([f for f in self.dir_path.iterdir() if ".backup." in f.name])
        self.assertEqual(backups_count_3, 1)

    # -------------------------------------------------------------------------
    # 5. Future version unchanged
    # -------------------------------------------------------------------------
    def test_future_version_unchanged(self):
        """A version beyond the supported v6 remains untouched and is rejected."""
        db_path = self.dir_path / "future.db"
        con = sqlite3.connect(str(db_path))
        try:
            con.executescript("""
                CREATE TABLE jobs (
                    id TEXT PRIMARY KEY, request_key TEXT UNIQUE NOT NULL,
                    fingerprint TEXT NOT NULL, task TEXT NOT NULL, workspace TEXT NOT NULL,
                    state TEXT NOT NULL, owner TEXT, token TEXT, version INTEGER NOT NULL,
                    created_at REAL NOT NULL, updated_at REAL NOT NULL
                );
                INSERT INTO jobs VALUES ('j1', 'rk1', 'fp1', 'task1', '/ws', 'running', 'o1', 'tok1', 1, 1.0, 1.0);
                PRAGMA user_version = 7;
            """)
            con.commit()
        finally:
            con.close()
        os.chmod(db_path, 0o600)

        with self.assertRaises(ValueError) as ctx:
            migrations.migrate(db_path)
        self.assertIn("user_version", str(ctx.exception).lower())

        # Verify DB untouched
        con = sqlite3.connect(str(db_path))
        try:
            cur = con.cursor()
            version = cur.execute("PRAGMA user_version").fetchone()[0]
            self.assertEqual(version, 7)
            row_count = cur.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
            self.assertEqual(row_count, 1)
        finally:
            con.close()

        # No backup created
        backups = [f for f in self.dir_path.iterdir() if ".backup." in f.name]
        self.assertEqual(backups, [])

    # -------------------------------------------------------------------------
    # 6. Incompatible schema rejects
    # -------------------------------------------------------------------------
    def test_incompatible_schema_foreign_table(self):
        """Foreign table (e.g. 'users') raises ValueError and leaves DB unmodified."""
        db_path = self.dir_path / "foreign_table.db"
        con = sqlite3.connect(str(db_path))
        try:
            con.executescript("""
                CREATE TABLE users (
                    id INTEGER PRIMARY KEY,
                    name TEXT NOT NULL
                );
                INSERT INTO users VALUES (1, 'Eve');
            """)
            con.commit()
        finally:
            con.close()
        os.chmod(db_path, 0o600)

        with self.assertRaises(ValueError) as ctx:
            migrations.migrate(db_path)
        self.assertIn("foreign", str(ctx.exception).lower())

        con = sqlite3.connect(str(db_path))
        try:
            cur = con.cursor()
            self.assertEqual(cur.execute("PRAGMA user_version").fetchone()[0], 0)
            tables = [r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
            self.assertEqual(tables, ["users"])
        finally:
            con.close()

        self.assertEqual([f for f in self.dir_path.iterdir() if ".backup." in f.name], [])

    def test_incompatible_schema_wrong_column_type(self):
        """Known table with wrong column type (e.g. jobs with version TEXT) raises ValueError."""
        db_path = self.dir_path / "wrong_type.db"
        con = sqlite3.connect(str(db_path))
        try:
            con.executescript("""
                CREATE TABLE jobs (
                    id TEXT PRIMARY KEY,
                    request_key TEXT UNIQUE NOT NULL,
                    fingerprint TEXT NOT NULL,
                    task TEXT NOT NULL,
                    workspace TEXT NOT NULL,
                    state TEXT NOT NULL,
                    owner TEXT,
                    token TEXT,
                    version TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
            """)
            con.commit()
        finally:
            con.close()
        os.chmod(db_path, 0o600)

        with self.assertRaises(ValueError) as ctx:
            migrations.migrate(db_path)
        self.assertIn("incompatible schema", str(ctx.exception).lower())

        con = sqlite3.connect(str(db_path))
        try:
            cur = con.cursor()
            self.assertEqual(cur.execute("PRAGMA user_version").fetchone()[0], 0)
        finally:
            con.close()

        self.assertEqual([f for f in self.dir_path.iterdir() if ".backup." in f.name], [])

    def test_incompatible_schema_missing_column(self):
        """Known table with missing column (e.g. jobs missing task) raises ValueError."""
        db_path = self.dir_path / "missing_column.db"
        con = sqlite3.connect(str(db_path))
        try:
            con.executescript("""
                CREATE TABLE jobs (
                    id TEXT PRIMARY KEY,
                    request_key TEXT UNIQUE NOT NULL,
                    fingerprint TEXT NOT NULL,
                    workspace TEXT NOT NULL,
                    state TEXT NOT NULL,
                    owner TEXT,
                    token TEXT,
                    version INTEGER NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
            """)
            con.commit()
        finally:
            con.close()
        os.chmod(db_path, 0o600)

        with self.assertRaises(ValueError) as ctx:
            migrations.migrate(db_path)
        self.assertIn("incompatible schema", str(ctx.exception).lower())

        con = sqlite3.connect(str(db_path))
        try:
            cur = con.cursor()
            self.assertEqual(cur.execute("PRAGMA user_version").fetchone()[0], 0)
        finally:
            con.close()

        self.assertEqual([f for f in self.dir_path.iterdir() if ".backup." in f.name], [])

    def test_incompatible_schema_foreign_index_and_views(self):
        """Foreign indexes or views raise ValueError and prevent migration."""
        db_path = self.dir_path / "foreign_index.db"
        _create_legacy_db(db_path)
        con = sqlite3.connect(str(db_path))
        try:
            con.execute("CREATE INDEX idx_jobs_custom ON jobs(task)")
            con.commit()
        finally:
            con.close()

        with self.assertRaises(ValueError) as ctx:
            migrations.migrate(db_path)
        self.assertIn("foreign index", str(ctx.exception).lower())

        # Test view rejection
        db_path_view = self.dir_path / "foreign_view.db"
        _create_legacy_db(db_path_view)
        con = sqlite3.connect(str(db_path_view))
        try:
            con.execute("CREATE VIEW jobs_view AS SELECT id, task FROM jobs")
            con.commit()
        finally:
            con.close()

        with self.assertRaises(ValueError) as ctx:
            migrations.migrate(db_path_view)
        self.assertIn("views are not permitted", str(ctx.exception).lower())

    # -------------------------------------------------------------------------
    # 7. Symlink/hardlink/directory rejects
    # -------------------------------------------------------------------------
    def test_reject_symlink(self):
        """Symlink to database file raises ValueError."""
        real_db = self.dir_path / "real.db"
        _create_legacy_db(real_db)

        symlink_db = self.dir_path / "symlink.db"
        os.symlink(real_db, symlink_db)

        with self.assertRaises(ValueError) as ctx:
            migrations.migrate(symlink_db)
        self.assertIn("symlink", str(ctx.exception).lower())

    def test_reject_hardlink(self):
        """Hardlinked database target (st_nlink > 1) raises ValueError."""
        real_db = self.dir_path / "hardlink_real.db"
        _create_legacy_db(real_db)

        hardlink_db = self.dir_path / "hardlink_alias.db"
        os.link(real_db, hardlink_db)

        with self.assertRaises(ValueError) as ctx:
            migrations.migrate(hardlink_db)
        self.assertIn("hard link", str(ctx.exception).lower())

        with self.assertRaises(ValueError) as ctx:
            migrations.migrate(real_db)
        self.assertIn("hard link", str(ctx.exception).lower())

    def test_reject_directory_target(self):
        """Directory passed as database path raises ValueError."""
        dir_target = self.dir_path / "a_directory"
        dir_target.mkdir()

        with self.assertRaises(ValueError) as ctx:
            migrations.migrate(dir_target)
        self.assertIn("regular file", str(ctx.exception).lower())

    # -------------------------------------------------------------------------
    # 8. Backup restoration to a DIFFERENT path reproduces original version/rows
    # -------------------------------------------------------------------------
    def test_backup_restoration_to_different_path(self):
        """Backup file restored to a different path reproduces version=0, original rows, no new tables."""
        db_path = self.dir_path / "source.db"
        _create_legacy_db(db_path)

        res = migrations.migrate(db_path)
        backup_path = res["backup_path"]
        self.assertIsNotNone(backup_path)

        # Restore to a completely different location
        with tempfile.TemporaryDirectory() as restore_dir:
            restored_db = Path(restore_dir) / "restored.db"
            shutil.copyfile(backup_path, restored_db)

            con = sqlite3.connect(str(restored_db))
            try:
                cur = con.cursor()
                # user_version must be 0
                version = cur.execute("PRAGMA user_version").fetchone()[0]
                self.assertEqual(version, 0)

                # Original jobs rows must match
                jobs = cur.execute("SELECT id, request_key, token, state FROM jobs ORDER BY id").fetchall()
                self.assertEqual(len(jobs), 2)
                self.assertEqual(jobs[0], ("job-1", "req-k-1", "secret-token-abc", "running"))
                self.assertEqual(jobs[1], ("job-2", "req-k-2", None, "waiting_on_approval"))

                # Original events rows must match
                events = cur.execute("SELECT seq, job_id, state FROM events ORDER BY seq").fetchall()
                self.assertEqual(len(events), 3)
                self.assertEqual(events[0], (1, "job-1", "leased"))

                # Original native_runs must match
                runs = cur.execute("SELECT job_id, runtime, native_id FROM native_runs").fetchall()
                self.assertEqual(runs, [("job-1", "codex", "thread-native-123")])

                # Newly added tables must NOT exist in the backup
                tables = [
                    row[0]
                    for row in cur.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                    ).fetchall()
                ]
                self.assertNotIn("attempts", tables)
                self.assertNotIn("reviews", tables)

                # Newly added indexes must NOT exist in the backup
                indexes = [
                    row[0]
                    for row in cur.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
                ]
                self.assertNotIn("idx_attempts_runtime_native", indexes)
                self.assertNotIn("idx_reviews_job_id", indexes)
            finally:
                con.close()

    # -------------------------------------------------------------------------
    # 9. Injected SQL error rolls back all schema changes while retaining backup
    # -------------------------------------------------------------------------
    def test_injected_sql_error_rolls_back_and_retains_backup(self):
        """Injected SQL error rolls back schema changes, retains backup file on disk, user_version remains 0."""
        db_path = self.dir_path / "rollback.db"
        _create_legacy_db(db_path)

        orig_load = migrations._load_statements
        migrations._load_statements = lambda: orig_load() + ["INVALID SQL STATEMENT FOR ERROR INJECTION;"]
        try:
            with self.assertRaises(Exception):
                migrations.migrate(db_path)
        finally:
            migrations._load_statements = orig_load

        # Verify main DB rolled back
        con = sqlite3.connect(str(db_path))
        try:
            cur = con.cursor()
            version = cur.execute("PRAGMA user_version").fetchone()[0]
            self.assertEqual(version, 0)

            tables = {
                row[0]
                for row in cur.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            }
            # Original tables remain, new tables not created
            self.assertEqual(tables, {"jobs", "events", "native_runs"})
            self.assertNotIn("attempts", tables)
            self.assertNotIn("reviews", tables)

            # Original data intact
            jobs_count = cur.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
            self.assertEqual(jobs_count, 2)
        finally:
            con.close()

        # Verify backup file still exists on disk
        backups = [f for f in self.dir_path.iterdir() if ".backup." in f.name]
        self.assertEqual(len(backups), 1)
        self.assertTrue(backups[0].exists())
        self.assertGreater(backups[0].stat().st_size, 0)

    # -------------------------------------------------------------------------
    # 10. Two concurrent calls do not lose rows or create duplicate upgrade backups
    # -------------------------------------------------------------------------
    def test_concurrent_threads_no_lost_rows_or_duplicate_backups(self):
        """Two concurrent threads migrating unversioned DB do not lose rows or create duplicate backups."""
        db_path = self.dir_path / "concurrent_threads.db"
        _create_legacy_db(db_path)

        barrier = threading.Barrier(2)
        results = []
        errors = []

        def worker():
            try:
                barrier.wait()
                res = migrations.migrate(db_path)
                results.append(res)
            except Exception as e:
                errors.append(e)

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)

        # One must have migrated=True with backup_path, the other migrated=False with backup_path=None
        migrated_flags = sorted([r["migrated"] for r in results])
        self.assertEqual(migrated_flags, [False, True])

        for r in results:
            self.assertEqual(r["version"], 1)

        # Verify exactly one backup file exists in directory
        backups = [f for f in self.dir_path.iterdir() if ".backup." in f.name]
        self.assertEqual(len(backups), 1)

        # Verify all rows intact
        con = sqlite3.connect(str(db_path))
        try:
            cur = con.cursor()
            self.assertEqual(cur.execute("PRAGMA user_version").fetchone()[0], 1)
            self.assertEqual(cur.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 2)
            self.assertEqual(cur.execute("SELECT COUNT(*) FROM events").fetchone()[0], 3)
            self.assertEqual(cur.execute("SELECT COUNT(*) FROM native_runs").fetchone()[0], 1)
        finally:
            con.close()

    def test_concurrent_processes_no_lost_rows_or_duplicate_backups(self):
        """Two concurrent processes migrating unversioned DB do not lose rows or create duplicate backups."""
        db_path = self.dir_path / "concurrent_proc.db"
        _create_legacy_db(db_path)

        with concurrent.futures.ProcessPoolExecutor(max_workers=2) as executor:
            f1 = executor.submit(_process_worker, str(db_path))
            f2 = executor.submit(_process_worker, str(db_path))
            results = [f1.result(), f2.result()]

        migrated_flags = sorted([r["migrated"] for r in results])
        self.assertEqual(migrated_flags, [False, True])

        for r in results:
            self.assertEqual(r["version"], 1)

        backups = [f for f in self.dir_path.iterdir() if ".backup." in f.name]
        self.assertEqual(len(backups), 1)

        con = sqlite3.connect(str(db_path))
        try:
            cur = con.cursor()
            self.assertEqual(cur.execute("PRAGMA user_version").fetchone()[0], 1)
            self.assertEqual(cur.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 2)
        finally:
            con.close()

    # -------------------------------------------------------------------------
    # 11. Nonempty corrupt DB rejects
    # -------------------------------------------------------------------------
    def test_corrupt_db_random_bytes(self):
        """Non-empty file with random bytes raises ValueError or DatabaseError."""
        db_path = self.dir_path / "random_bytes.db"
        with open(db_path, "wb") as f:
            f.write(os.urandom(256))
        os.chmod(db_path, 0o600)

        with self.assertRaises((ValueError, sqlite3.DatabaseError)):
            migrations.migrate(db_path)

    def test_corrupt_db_invalid_header(self):
        """File with invalid SQLite header string raises ValueError or DatabaseError."""
        db_path = self.dir_path / "invalid_header.db"
        with open(db_path, "wb") as f:
            f.write(b"Not an SQLite 3 database file at all!")
        os.chmod(db_path, 0o600)

        with self.assertRaises((ValueError, sqlite3.DatabaseError)):
            migrations.migrate(db_path)

    def test_corrupt_db_truncated_header(self):
        """File with fewer than 16 bytes raises ValueError or DatabaseError."""
        db_path = self.dir_path / "truncated_header.db"
        with open(db_path, "wb") as f:
            f.write(b"SQLite format")
        os.chmod(db_path, 0o600)

        with self.assertRaises((ValueError, sqlite3.DatabaseError)):
            migrations.migrate(db_path)

    def test_corrupt_db_broken_pages(self):
        """Valid header but corrupted database interior pages fails quick_check."""
        db_path = self.dir_path / "broken_page.db"
        _create_legacy_db(db_path)

        # Corrupt bytes in the file after header
        with open(db_path, "r+b") as f:
            f.seek(100)
            f.write(b"\xff" * 200)

        with self.assertRaises((ValueError, sqlite3.DatabaseError)):
            migrations.migrate(db_path)

    # -------------------------------------------------------------------------
    # 12. WAL mode preservation during backup
    # -------------------------------------------------------------------------
    def test_wal_mode_database_backup_preserves_wal_data(self):
        """Unversioned database in WAL mode with uncommitted-to-main WAL frames backs up cleanly."""
        db_path = self.dir_path / "wal_mode.db"
        con = sqlite3.connect(str(db_path))
        try:
            con.execute("PRAGMA journal_mode=WAL")
            con.executescript("""
                CREATE TABLE jobs (
                    id TEXT PRIMARY KEY, request_key TEXT UNIQUE NOT NULL,
                    fingerprint TEXT NOT NULL, task TEXT NOT NULL, workspace TEXT NOT NULL,
                    state TEXT NOT NULL, owner TEXT, token TEXT, version INTEGER NOT NULL,
                    created_at REAL NOT NULL, updated_at REAL NOT NULL
                );
                INSERT INTO jobs VALUES ('j1', 'rk1', 'fp1', 'task1', '/ws', 'running', 'o1', 'tok-wal', 1, 1.0, 1.0);
            """)
            con.commit()
        finally:
            con.close()
        os.chmod(db_path, 0o600)

        res = migrations.migrate(db_path)
        self.assertTrue(res["migrated"])
        backup_path = res["backup_path"]
        self.assertIsNotNone(backup_path)

        # Verify backup contains the WAL-written rows
        con = sqlite3.connect(backup_path)
        try:
            cur = con.cursor()
            self.assertEqual(cur.execute("PRAGMA user_version").fetchone()[0], 0)
            row = cur.execute("SELECT id, token FROM jobs").fetchone()
            self.assertEqual(row, ("j1", "tok-wal"))
        finally:
            con.close()


if __name__ == "__main__":
    unittest.main()
