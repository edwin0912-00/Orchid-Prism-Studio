"""Orchid versioned SQLite migration engine."""

import os
import stat
import time
import uuid
from pathlib import Path
import sqlite3

REQUIRED_TABLES = ("jobs", "events", "native_runs", "attempts", "reviews")
OPTIONAL_TABLES = (
    "project_plans",
    "boards",
    "advice",
    "prism_projects",
    "prism_project_jobs",
    "prism_handoffs",
)

PROJECT_PLANS_DDL = """
CREATE TABLE IF NOT EXISTS project_plans (
    key TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL,
    plan_json TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
)
"""

BOARD_SCHEMA_DDL = """
CREATE TABLE IF NOT EXISTS boards (
    id TEXT PRIMARY KEY,
    key TEXT UNIQUE NOT NULL,
    task_hash TEXT NOT NULL,
    chair_id TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    version INTEGER NOT NULL DEFAULT 1,
    state TEXT NOT NULL DEFAULT 'open',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS advice (
    id TEXT PRIMARY KEY,
    board_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    advisor_id TEXT NOT NULL,
    advisor_kind TEXT NOT NULL,
    evidence TEXT NOT NULL,
    recommendation TEXT NOT NULL,
    confidence REAL NOT NULL,
    created_at REAL NOT NULL,
    FOREIGN KEY(board_id) REFERENCES boards(id)
);
CREATE INDEX IF NOT EXISTS idx_advice_board_revision
    ON advice(board_id, revision, created_at ASC);
"""

HANDOFF_TABLES = ("prism_projects", "prism_project_jobs", "prism_handoffs")

HANDOFF_TABLE_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS prism_projects (
    id TEXT PRIMARY KEY,
    key TEXT UNIQUE NOT NULL,
    workspace TEXT NOT NULL,
    owner_session_id TEXT NOT NULL,
    generation INTEGER NOT NULL CHECK(generation > 0),
    created_at REAL NOT NULL
)""",
    """CREATE TABLE IF NOT EXISTS prism_project_jobs (
    project_id TEXT NOT NULL,
    job_id TEXT NOT NULL UNIQUE,
    PRIMARY KEY(project_id, job_id),
    FOREIGN KEY(project_id) REFERENCES prism_projects(id),
    FOREIGN KEY(job_id) REFERENCES jobs(id)
)""",
    """CREATE TABLE IF NOT EXISTS prism_handoffs (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    from_owner TEXT NOT NULL,
    from_generation INTEGER NOT NULL,
    target_route_id TEXT NOT NULL,
    packet_hash TEXT NOT NULL,
    packet_json TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('prepared','ready','committed','failed')),
    candidate_session_id TEXT,
    failure_reason TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(project_id, request_id),
    FOREIGN KEY(project_id) REFERENCES prism_projects(id)
)""",
)

HANDOFF_SCHEMA_DDL = ";\n".join(HANDOFF_TABLE_STATEMENTS) + ";"

ALLOWED_INDEXES = {
    "idx_attempts_runtime_native",
    "idx_reviews_job_id",
    "idx_advice_board_revision",
}

REQUIRED_INDEXES_BY_TABLE = {
    "attempts": {"idx_attempts_runtime_native"},
    "reviews": {"idx_reviews_job_id"},
    "advice": {"idx_advice_board_revision"},
}


def _load_statements() -> list[str]:
    sql_path = Path(__file__).parent / "migrations" / "001_initial.sql"
    content = sql_path.read_text(encoding="utf-8")
    statements = []
    for stmt in content.split(";"):
        stmt = stmt.strip()
        if stmt:
            statements.append(stmt)
    return statements


def _validate_constraints(connection, tables):
    reference = sqlite3.connect(':memory:')
    try:
        reference.executescript((Path(__file__).parent/'migrations/001_initial.sql').read_text())
        if "project_plans" in tables:
            reference.execute(PROJECT_PLANS_DDL)
        if "boards" in tables or "advice" in tables:
            reference.executescript(BOARD_SCHEMA_DDL)
        if any(t in tables for t in HANDOFF_TABLES):
            reference.executescript(HANDOFF_SCHEMA_DDL)
        for table in tables:
            if connection.execute(f'PRAGMA table_info({table})').fetchall() != reference.execute(f'PRAGMA table_info({table})').fetchall():
                raise ValueError(f'incompatible schema column constraints: {table}')
            if table in HANDOFF_TABLES:
                actual_sql = connection.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
                expected_sql = reference.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
                # ponytail: require our managed DDL; alternate definitions need an explicit migration.
                if not actual_sql or not expected_sql or actual_sql[0] != expected_sql[0]:
                    raise ValueError(f'incompatible table definition or check constraints: {table}')
                if connection.execute(f'PRAGMA foreign_key_list("{table}")').fetchall() != reference.execute(f'PRAGMA foreign_key_list("{table}")').fetchall():
                    raise ValueError(f'incompatible foreign key constraints: {table}')
            def indexes(db):
                return {r[1]: (r[2], r[3], r[4], db.execute(f'PRAGMA index_xinfo("{r[1]}")').fetchall())
                        for r in db.execute(f'PRAGMA index_list({table})')}
            actual, expected = indexes(connection), indexes(reference)
            # Unversioned partial schemas may lack additive explicit indexes, never UNIQUE/PK constraints.
            if any(name not in actual for name, spec in expected.items() if spec[1] != 'c'):
                raise ValueError(f'missing uniqueness constraint: {table}')
            for name, spec in actual.items():
                if expected.get(name) != spec:
                    raise ValueError(f'incompatible index: {name}')
                if spec[2]:
                    sql = connection.execute('SELECT sql FROM sqlite_master WHERE name=?',(name,)).fetchone()[0]
                    canonical = reference.execute('SELECT sql FROM sqlite_master WHERE name=?',(name,)).fetchone()[0]
                    if ''.join(sql.lower().split()) != ''.join(canonical.lower().split()):
                        raise ValueError(f'incompatible partial index: {name}')
    finally:
        reference.close()


def _validate_path_security(path: Path) -> None:
    if not isinstance(path, (str, Path)):
        raise TypeError("path must be a string or Path")
    path_str = str(path)
    if "\0" in path_str or not path_str.strip():
        raise ValueError("invalid path: empty or contains null byte")

    path = Path(path)
    parent = path.parent

    # Check parent directory
    try:
        st_parent = os.lstat(parent)
        if stat.S_ISLNK(st_parent.st_mode):
            raise ValueError(f"parent directory is a symlink: {parent}")
        if not stat.S_ISDIR(st_parent.st_mode):
            raise ValueError(f"parent is not a directory: {parent}")
    except FileNotFoundError:
        parent.mkdir(parents=True, exist_ok=True)
        st_parent = os.lstat(parent)
        if stat.S_ISLNK(st_parent.st_mode):
            raise ValueError(f"parent directory is a symlink: {parent}")

    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return

    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f"database target cannot be a symlink: {path}")
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"database target must be a regular file: {path}")
    if st.st_nlink > 1:
        raise ValueError(f"database target cannot have hard links: {path}")


def migrate_v1(path: str | Path) -> dict:
    """Migrate SQLite database to version 1 Orchid schema."""
    path = Path(path)
    _validate_path_security(path)

    try:
        st = os.lstat(path)
        exists = True
    except FileNotFoundError:
        exists = False

    if not exists:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
            os.close(fd)
        except FileExistsError:
            pass
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode):
            raise ValueError(f"database target cannot be a symlink: {path}")
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"database target must be a regular file: {path}")
        if st.st_nlink > 1:
            raise ValueError(f"database target cannot have hard links: {path}")
    else:
        # If file is non-empty, check header before opening
        if st.st_size > 0:
            with open(path, "rb") as f:
                header = f.read(16)
            if header != b"SQLite format 3\000":
                raise ValueError("corrupt database: invalid SQLite header")

    write_con = sqlite3.connect(str(path), timeout=30, isolation_level=None)
    try:
        write_con.execute("BEGIN IMMEDIATE")

        # Quick check for corruption
        res = write_con.execute("PRAGMA quick_check").fetchall()
        if not res or res[0][0] != "ok":
            raise ValueError("corrupt database: quick_check failed")

        user_version = write_con.execute("PRAGMA user_version").fetchone()[0]
        if user_version not in (0, 1):
            raise ValueError(f"unsupported future user_version: {user_version}")

        # Introspect tables
        existing_tables = [
            row[0] for row in write_con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        ]

        # Validate existing tables against required schema
        for t in existing_tables:
            if t not in (*REQUIRED_TABLES, *OPTIONAL_TABLES):
                raise ValueError(f"foreign or incompatible table found: {t}")

        # Incomplete handoff extension schema must be rejected, never silently completed
        prism_present = [t for t in HANDOFF_TABLES if t in existing_tables]
        if prism_present and len(prism_present) != len(HANDOFF_TABLES):
            raise ValueError(
                f"incomplete handoff extension schema found: present={prism_present}, expected={HANDOFF_TABLES}"
            )

        # Introspect views and triggers
        views = write_con.execute("SELECT name FROM sqlite_master WHERE type='view'").fetchall()
        if views:
            raise ValueError("views are not permitted in schema")
        triggers = write_con.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall()
        if triggers:
            raise ValueError("triggers are not permitted in schema")

        # Introspect user indexes
        existing_indexes = [
            row[0] for row in write_con.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        ]
        for idx in existing_indexes:
            if idx not in ALLOWED_INDEXES:
                raise ValueError(f"foreign index found: {idx}")

        _validate_constraints(write_con, existing_tables)

        if user_version == 1:
            for req_table in REQUIRED_TABLES:
                if req_table not in existing_tables:
                    raise ValueError(f"missing required table in version 1 schema: {req_table}")
            for table, indexes in REQUIRED_INDEXES_BY_TABLE.items():
                if table in existing_tables:
                    for index in indexes:
                        if index not in existing_indexes:
                            raise ValueError(f"missing required index in version 1 schema: {index}")
            write_con.execute("COMMIT")
            return {"version": 1, "migrated": False, "backup_path": None}

        # user_version == 0
        backup_path_str = None
        if len(existing_tables) > 0:
            # Create exclusive 0600 backup in same directory
            backup_name = f"{path.name}.backup.{int(time.time() * 1000)}_{uuid.uuid4().hex}.db"
            backup_path = path.parent / backup_name
            if backup_path.parent.resolve() != path.parent.resolve():
                raise ValueError("unsafe backup path")

            fd = os.open(backup_path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
            os.close(fd)
            os.chmod(backup_path, 0o600)

            # Perform backup from a separate read connection while reserved lock prevents writes
            read_con = sqlite3.connect(str(path), timeout=30)
            try:
                backup_con = sqlite3.connect(str(backup_path), timeout=30)
                try:
                    read_con.backup(backup_con)
                finally:
                    backup_con.close()
            finally:
                read_con.close()

            backup_path_str = str(backup_path)

        # Apply schema migration statements individually
        if st.st_size == 0:
            os.chmod(path, 0o600)
        statements = _load_statements()
        for stmt in statements:
            write_con.execute(stmt)

        write_con.execute("PRAGMA user_version = 1")
        write_con.execute("COMMIT")
        return {"version": 1, "migrated": True, "backup_path": backup_path_str}

    except Exception:
        try:
            write_con.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        write_con.close()


def _version(path):
    path = Path(path)
    _validate_path_security(path)
    if not path.exists() or path.stat().st_size == 0:
        return 0
    with path.open('rb') as source:
        if source.read(16) != b'SQLite format 3\0':
            raise ValueError('corrupt database: invalid SQLite header')
    db = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)
    try:
        return db.execute('PRAGMA user_version').fetchone()[0]
    finally:
        db.close()


def _v2_statements():
    text = (Path(__file__).parent / 'migrations/002_prism.sql').read_text()
    return [part.strip() for part in text.split(';') if part.strip()]


def _extend_v2(db):
    db.execute(PROJECT_PLANS_DDL)
    for statement in BOARD_SCHEMA_DDL.split(';'):
        if statement.strip():
            db.execute(statement)
    for statement in HANDOFF_TABLE_STATEMENTS:
        db.execute(statement)
    for statement in _v2_statements():
        db.execute(statement)
    db.execute("UPDATE prism_projects SET name=key WHERE name=''")


def _validate_v2(db):
    reference = sqlite3.connect(':memory:')
    try:
        for statement in _load_statements():
            reference.execute(statement)
        _extend_v2(reference)

        def definitions(connection):
            return connection.execute("""SELECT type,name,tbl_name,sql FROM sqlite_master
                WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name""").fetchall()

        # Managed DDL is deliberately exact, including CHECK literals and partial indexes.
        if definitions(db) != definitions(reference):
            raise ValueError('incompatible Prism v2 schema')
        if db.execute('PRAGMA foreign_key_check').fetchall():
            raise ValueError('invalid Prism foreign key references')
        if db.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
            raise ValueError('corrupt Prism database')
    finally:
        reference.close()


def _backup_database(path, backup_path=None):
    destination = Path(backup_path) if backup_path is not None else path.with_name(
        f'{path.name}.backup.v1.{uuid.uuid4().hex}.db')
    _validate_path_security(destination)
    fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    os.close(fd)
    reader = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)
    target = sqlite3.connect(destination)
    try:
        reader.backup(target)
    finally:
        target.close()
        reader.close()
    return str(destination)


def migrate_v2(path: str | Path, backup_path=None) -> dict:
    """Upgrade a validated v1 store; retain the exact pre-upgrade database privately."""
    path = Path(path)
    initial_version = _version(path)
    first = None
    if initial_version < 2:
        try:
            first = migrate_v1(path)
        except ValueError:
            # Another v2 migrator may finish while this connection waits for v1's lock.
            if _version(path) != 2:
                raise
    elif initial_version != 2:
        raise ValueError(f'unsupported future user_version: {initial_version}')
    db = sqlite3.connect(path, timeout=30, isolation_level=None)
    backup = None
    try:
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('BEGIN IMMEDIATE')
        current = db.execute('PRAGMA user_version').fetchone()[0]
        if current == 2:
            _validate_v2(db)
            db.execute('COMMIT')
            return {'version': 2, 'migrated': False, 'backup_path': None}
        if current != 1:
            raise ValueError(f'unsupported user_version: {current}')
        tables = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        if set(tables) - set((*REQUIRED_TABLES, *OPTIONAL_TABLES)) or not set(REQUIRED_TABLES) <= set(tables):
            raise ValueError('incompatible v1 schema before upgrade')
        if db.execute("SELECT 1 FROM sqlite_master WHERE type IN ('view','trigger')").fetchone():
            raise ValueError('views and triggers are not permitted')
        present = set(tables) & set(HANDOFF_TABLES)
        if present and present != set(HANDOFF_TABLES):
            raise ValueError('incomplete handoff extension schema')
        _validate_constraints(db, tables)
        indexes = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%'")}
        if indexes - ALLOWED_INDEXES or any(
                not required <= indexes for table, required in REQUIRED_INDEXES_BY_TABLE.items() if table in tables):
            raise ValueError('incompatible v1 indexes before upgrade')
        # The reserved writer lock holds the old snapshot stable throughout backup + upgrade.
        backup = _backup_database(path, backup_path)
        _extend_v2(db)
        _validate_v2(db)
        db.execute('PRAGMA user_version=2')
        db.execute('COMMIT')
        return {'version': 2, 'migrated': True,
                'backup_path': (first or {}).get('backup_path') or backup,
                'v1_backup_path': backup}
    except BaseException:
        if db.in_transaction:
            db.execute('ROLLBACK')
        raise
    finally:
        db.close()


def _v3_statements():
    content = (Path(__file__).parent / 'migrations/003_project_conversation.sql').read_text()
    return [part.strip() for part in content.split(';') if part.strip()]


def _validate_v3(db):
    reference = sqlite3.connect(':memory:')
    try:
        for statement in _load_statements():
            reference.execute(statement)
        _extend_v2(reference)
        for statement in _v3_statements():
            reference.execute(statement)
        definitions = lambda con: con.execute("""SELECT type,name,tbl_name,sql FROM sqlite_master
            WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name""").fetchall()
        if definitions(db) != definitions(reference):
            raise ValueError('incompatible Prism v3 schema')
        if db.execute('PRAGMA foreign_key_check').fetchall():
            raise ValueError('invalid Prism foreign key references')
        if db.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
            raise ValueError('corrupt Prism database')
    finally:
        reference.close()


def migrate_v3(path: str | Path, backup_path=None) -> dict:
    """Add the project conversation without rewriting any v2 record."""
    path = Path(path)
    initial = _version(path)
    earlier = None
    if initial < 2:
        earlier = migrate_v2(path)
    elif initial != 2 and initial != 3:
        raise ValueError(f'unsupported future user_version: {initial}')
    db = sqlite3.connect(path, timeout=30, isolation_level=None)
    try:
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('BEGIN IMMEDIATE')
        current = db.execute('PRAGMA user_version').fetchone()[0]
        if current == 3:
            _validate_v3(db)
            db.execute('COMMIT')
            return {'version': 3, 'migrated': False, 'backup_path': None}
        if current != 2:
            raise ValueError(f'unsupported user_version: {current}')
        _validate_v2(db)
        backup = _backup_database(path, backup_path or path.with_name(
            f'{path.name}.backup.v2.{uuid.uuid4().hex}.db'))
        for statement in _v3_statements():
            db.execute(statement)
        _validate_v3(db)
        db.execute('PRAGMA user_version=3')
        db.execute('COMMIT')
        return {'version': 3, 'migrated': True, 'backup_path': backup,
                'earlier_backup_path': (earlier or {}).get('backup_path')}
    except BaseException:
        if db.in_transaction:
            db.execute('ROLLBACK')
        raise
    finally:
        db.close()


def _v4_statements():
    content = (Path(__file__).parent / 'migrations/004_peer_deliberation.sql').read_text()
    return [part.strip() for part in content.split(';') if part.strip()]


def _validate_v4(db):
    reference = sqlite3.connect(':memory:')
    try:
        for statement in _load_statements():
            reference.execute(statement)
        _extend_v2(reference)
        for statement in (*_v3_statements(), *_v4_statements()):
            reference.execute(statement)
        definitions = lambda con: con.execute("""SELECT type,name,tbl_name,sql FROM sqlite_master
            WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name""").fetchall()
        if definitions(db) != definitions(reference):
            raise ValueError('incompatible Prism v4 schema')
        if db.execute('PRAGMA foreign_key_check').fetchall():
            raise ValueError('invalid Prism foreign key references')
        if db.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
            raise ValueError('corrupt Prism database')
    finally:
        reference.close()


def migrate_v4(path: str | Path, backup_path=None) -> dict:
    """Add project peer decisions without changing existing v3 records."""
    path = Path(path)
    initial = _version(path)
    earlier = None
    if initial < 3:
        earlier = migrate_v3(path)
    elif initial not in (3, 4):
        raise ValueError(f'unsupported future user_version: {initial}')
    db = sqlite3.connect(path, timeout=30, isolation_level=None)
    try:
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('BEGIN IMMEDIATE')
        current = db.execute('PRAGMA user_version').fetchone()[0]
        if current == 4:
            _validate_v4(db)
            db.execute('COMMIT')
            return {'version': 4, 'migrated': False, 'backup_path': None}
        if current != 3:
            raise ValueError(f'unsupported user_version: {current}')
        _validate_v3(db)
        backup = _backup_database(path, backup_path or path.with_name(
            f'{path.name}.backup.v3.{uuid.uuid4().hex}.db'))
        for statement in _v4_statements():
            db.execute(statement)
        _validate_v4(db)
        db.execute('PRAGMA user_version=4')
        db.execute('COMMIT')
        return {'version': 4, 'migrated': True, 'backup_path': backup,
                'earlier_backup_path': (earlier or {}).get('backup_path')}
    except BaseException:
        if db.in_transaction:
            db.execute('ROLLBACK')
        raise
    finally:
        db.close()


def _v5_statements():
    content = (Path(__file__).parent / 'migrations/005_reviewed_peer_tasks.sql').read_text()
    return [part.strip() for part in content.split(';') if part.strip()]


def _validate_v5(db):
    reference = sqlite3.connect(':memory:')
    try:
        for statement in _load_statements():
            reference.execute(statement)
        _extend_v2(reference)
        for statement in (*_v3_statements(), *_v4_statements(), *_v5_statements()):
            reference.execute(statement)
        definitions = lambda con: con.execute("""SELECT type,name,tbl_name,sql FROM sqlite_master
            WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name""").fetchall()
        if definitions(db) != definitions(reference):
            raise ValueError('incompatible Prism v5 schema')
        if db.execute('PRAGMA foreign_key_check').fetchall():
            raise ValueError('invalid Prism foreign key references')
        if db.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
            raise ValueError('corrupt Prism database')
    finally:
        reference.close()


def migrate_v5(path: str | Path, backup_path=None) -> dict:
    """Bind peer decisions to reviewed worker results without rewriting v4 records."""
    path = Path(path)
    initial = _version(path)
    earlier = None
    if initial < 4:
        earlier = migrate_v4(path)
    elif initial not in (4, 5):
        raise ValueError(f'unsupported future user_version: {initial}')
    db = sqlite3.connect(path, timeout=30, isolation_level=None)
    try:
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('BEGIN IMMEDIATE')
        current = db.execute('PRAGMA user_version').fetchone()[0]
        if current == 5:
            _validate_v5(db)
            db.execute('COMMIT')
            return {'version': 5, 'migrated': False, 'backup_path': None}
        if current != 4:
            raise ValueError(f'unsupported user_version: {current}')
        _validate_v4(db)
        backup = _backup_database(path, backup_path or path.with_name(
            f'{path.name}.backup.v4.{uuid.uuid4().hex}.db'))
        for statement in _v5_statements():
            db.execute(statement)
        _validate_v5(db)
        db.execute('PRAGMA user_version=5')
        db.execute('COMMIT')
        return {'version': 5, 'migrated': True, 'backup_path': backup,
                'earlier_backup_path': (earlier or {}).get('backup_path')}
    except BaseException:
        if db.in_transaction:
            db.execute('ROLLBACK')
        raise
    finally:
        db.close()


def _v6_statements():
    content = (Path(__file__).parent / 'migrations/006_worker_usage.sql').read_text()
    return [part.strip() for part in content.split(';') if part.strip()]


def _validate_v6(db):
    reference = sqlite3.connect(':memory:')
    try:
        for statement in _load_statements():
            reference.execute(statement)
        _extend_v2(reference)
        for statement in (*_v3_statements(), *_v4_statements(), *_v5_statements(), *_v6_statements()):
            reference.execute(statement)
        definitions = lambda con: con.execute("""SELECT type,name,tbl_name,sql FROM sqlite_master
            WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name""").fetchall()
        if definitions(db) != definitions(reference):
            raise ValueError('incompatible Prism v6 schema')
        if db.execute('PRAGMA foreign_key_check').fetchall():
            raise ValueError('invalid Prism foreign key references')
        if db.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
            raise ValueError('corrupt Prism database')
    finally:
        reference.close()


def migrate_v6(path: str | Path, backup_path=None) -> dict:
    """Add source-deduplicated native usage without rewriting v5 history."""
    path = Path(path)
    initial = _version(path)
    earlier = None
    if initial < 5:
        earlier = migrate_v5(path)
    elif initial not in (5, 6):
        raise ValueError(f'unsupported future user_version: {initial}')
    db = sqlite3.connect(path, timeout=30, isolation_level=None)
    try:
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('BEGIN IMMEDIATE')
        current = db.execute('PRAGMA user_version').fetchone()[0]
        if current == 6:
            _validate_v6(db)
            db.execute('COMMIT')
            return {'version': 6, 'migrated': False, 'backup_path': None}
        if current != 5:
            raise ValueError(f'unsupported user_version: {current}')
        _validate_v5(db)
        backup = _backup_database(path, backup_path or path.with_name(
            f'{path.name}.backup.v5.{uuid.uuid4().hex}.db'))
        for statement in _v6_statements():
            db.execute(statement)
        _validate_v6(db)
        db.execute('PRAGMA user_version=6')
        db.execute('COMMIT')
        return {'version': 6, 'migrated': True, 'backup_path': backup,
                'earlier_backup_path': (earlier or {}).get('backup_path')}
    except BaseException:
        if db.in_transaction:
            db.execute('ROLLBACK')
        raise
    finally:
        db.close()


def migrate(path: str | Path, *, version=None) -> dict:
    """Keep legacy creation compatible; Prism explicitly selects v2 and reopens it automatically."""
    if version is None:
        current = _version(path)
        version = current if current in (2, 3, 4, 5, 6) else 1
    if type(version) is not int or version not in (1, 2, 3, 4, 5, 6):
        raise ValueError('unsupported migration target')
    if version == 6:
        return migrate_v6(path)
    if version == 5:
        return migrate_v5(path)
    if version == 4:
        return migrate_v4(path)
    return migrate_v3(path) if version == 3 else migrate_v2(path) if version == 2 else migrate_v1(path)
