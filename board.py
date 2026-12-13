"""Orchid-1 durable state foundation. This module does not launch agents."""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time
import uuid
from migrations import migrate


TRANSITIONS = {
    "leased": {"cancelled", "needs_reconcile"},
    "running": {"waiting_on_approval", "awaiting_review", "failed", "cancelled", "needs_reconcile"},
    "waiting_on_approval": {"running", "cancelled", "needs_reconcile"},
    # Acceptance belongs to the independent fingerprint-bound Reviews API.
    "awaiting_review": set(),
    "needs_reconcile": {"awaiting_review", "failed", "cancelled"},
}


class Store:
    def __init__(self, path, *, schema_version=None):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.schema = migrate(self.path, version=schema_version)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def event(db, job_id, state):
        db.execute("INSERT INTO events(job_id,state,at) VALUES(?,?,?)", (job_id, state, time.time()))

    def submit(self, key, task, workspace):
        if not isinstance(key, str) or not key.strip() or not isinstance(task, str) or not task.strip():
            raise ValueError("non-empty request key and task required")
        workspace = str(Path(workspace).resolve(strict=True))
        if not Path(workspace).is_dir():
            raise ValueError("workspace must be a directory")
        fingerprint = hashlib.sha256(json.dumps([task, workspace]).encode()).hexdigest()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT * FROM jobs WHERE request_key=?", (key,)).fetchone()
            if old:
                if old["fingerprint"] != fingerprint:
                    raise ValueError("request key already belongs to different task content")
                return old["id"]
            job_id = str(uuid.uuid4())
            now = time.time()
            db.execute("INSERT INTO jobs VALUES(?,?,?,?,?,'queued',NULL,NULL,0,?,?)",
                       (job_id, key, fingerprint, task, workspace, now, now))
            self.event(db, job_id, "queued")
            return job_id

    def claim(self, job_id, owner):
        if not isinstance(owner, str) or not owner.strip():
            raise ValueError("owner required")
        token = str(uuid.uuid4())
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            changed = db.execute("""UPDATE jobs SET state='leased',owner=?,token=?,
                version=version+1,updated_at=? WHERE id=? AND state='queued'""",
                (owner, token, time.time(), job_id)).rowcount
            if changed != 1:
                raise ValueError("job missing or already claimed; reconciliation is required for uncertain runs")
            self.event(db, job_id, "leased")
        return token

    def mark_running(self, job_id, token, runtime, native_id, *, native_handle=None,
                     session_ref=None, attempt_id=None):
        """Bind a runtime-observed native run; claiming alone is not execution.

        Version 1 keeps its historical one-native-run-per-job behavior.  A v2
        store may additionally bind a capability-specific handle/session to an
        existing attempt; the reusable session owns its concurrency lease.
        """
        if runtime not in {'codex', 'claude', 'antigravity'}:
            raise ValueError('known runtime required')
        if isinstance(native_id, dict):
            if native_handle is not None:
                raise ValueError('native handle supplied twice')
            native_handle = native_id
            native_id = None
            if runtime == 'codex':
                native_id = native_handle.get('turn_id') or native_handle.get('thread_id')
            elif runtime == 'claude':
                native_id = native_handle.get('native_session_id')
            else:
                native_id = native_handle.get('run_id') or native_handle.get('native_session_id')
        if not isinstance(native_id, str) or not native_id.strip() or any(c.isspace() or c == '\0' for c in native_id):
            raise ValueError('explicit native run ID required')
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            is_v2 = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='native_sessions'").fetchone() is not None
            row = db.execute('SELECT state,token FROM jobs WHERE id=?', (job_id,)).fetchone()
            if not row or not token or row['token'] != token or (row['state'] not in {'leased', 'dispatching'}):
                raise ValueError('current lease required')
            if is_v2 and native_handle is not None and session_ref is None:
                profile = native_handle.get('profile')
                workspace = native_handle.get('workspace')
                runtime_handle = native_handle.get('runtime', runtime)
                session_native_id = native_handle.get('native_session_id')
                if runtime_handle == 'codex':
                    session_native_id = session_native_id or native_handle.get('thread_id')
                elif runtime_handle == 'antigravity':
                    session_native_id = session_native_id or native_handle.get('run_id')
                if not isinstance(profile, str) or not profile.strip() or not isinstance(workspace, str) or not os.path.isabs(workspace) or not isinstance(session_native_id, str) or not session_native_id.strip():
                    raise ValueError('complete native handle required for v2 session binding')
                existing_session = db.execute(
                    'SELECT id FROM native_sessions WHERE runtime=? AND profile=? AND native_session_id=?',
                    (runtime_handle, profile, session_native_id),
                ).fetchone()
                if existing_session:
                    session_ref = existing_session['id']
                else:
                    session_ref = str(uuid.uuid4())
                    now_session = time.time()
                    db.execute(
                        'INSERT INTO native_sessions '
                        '(id,runtime,profile,native_session_id,account_pool_id,model,effort,workspace,handle_json,active_attempt_id,created_at,updated_at) '
                        'VALUES(?,?,?,?,?,?,?,?,?,NULL,?,?)',
                        (session_ref, runtime_handle, profile, session_native_id, native_handle.get('account_pool_id'),
                         native_handle.get('model') or native_handle.get('requested_model'), native_handle.get('effort'),
                         workspace, json.dumps(native_handle, sort_keys=True, separators=(',', ':'), ensure_ascii=False), now_session, now_session),
                    )
            if is_v2 and session_ref is not None:
                session = db.execute('SELECT * FROM native_sessions WHERE id=?', (session_ref,)).fetchone()
                if session is None or session['runtime'] != runtime:
                    raise ValueError('native session not found or runtime mismatch')
                if native_handle:
                    from native_runtime import validate_session_scope
                    validate_session_scope(session, native_handle)
                if session['active_attempt_id'] not in (None, attempt_id):
                    raise ValueError('native session already has an active attempt')
            try:
                existing = db.execute('SELECT runtime,native_id FROM native_runs WHERE job_id=?', (job_id,)).fetchone()
                if existing and (existing['runtime'] != runtime or existing['native_id'] != native_id):
                    raise ValueError('job already has a different native run')
                if not existing:
                    db.execute('INSERT INTO native_runs VALUES(?,?,?)', (job_id, runtime, native_id))
            except sqlite3.IntegrityError as error:
                raise ValueError('native run is already bound') from error
            if is_v2 and attempt_id is not None:
                if native_handle is not None:
                    payload = json.dumps(native_handle, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
                    changed = db.execute(
                        'UPDATE attempts SET native_id=?,state=\'running\',session_ref=?,native_handle_json=?,updated_at=? '
                        'WHERE id=? AND owner_token=?',
                        (native_id, session_ref, payload, time.time(), attempt_id, token),
                    ).rowcount
                else:
                    changed = db.execute(
                        'UPDATE attempts SET native_id=?,state=\'running\',session_ref=?,updated_at=? '
                        'WHERE id=? AND owner_token=?',
                        (native_id, session_ref, time.time(), attempt_id, token),
                    ).rowcount
                if changed != 1:
                    raise ValueError('attempt is not owned by current lease')
                if session_ref is not None:
                    changed = db.execute(
                        'UPDATE native_sessions SET active_attempt_id=?,updated_at=? WHERE id=? AND active_attempt_id IS NULL',
                        (attempt_id, time.time(), session_ref),
                    ).rowcount
                    if changed != 1:
                        current = db.execute('SELECT active_attempt_id FROM native_sessions WHERE id=?', (session_ref,)).fetchone()
                        if not current or current['active_attempt_id'] != attempt_id:
                            raise ValueError('native session lease race')
            db.execute("UPDATE jobs SET state='running',version=version+1,updated_at=? WHERE id=?", (time.time(), job_id))
            self.event(db, job_id, 'running')

    def transition(self, job_id, token, state):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT state,token FROM jobs WHERE id=?", (job_id,)).fetchone()
            if not row or not token or row["token"] != token:
                raise ValueError("invalid ownership token")
            if state not in TRANSITIONS.get(row["state"], set()):
                raise ValueError(f"invalid transition: {row['state']} -> {state}")
            db.execute("UPDATE jobs SET state=?,version=version+1,updated_at=? WHERE id=?",
                       (state, time.time(), job_id))
            self.event(db, job_id, state)

    def list(self):
        with self.connect() as db:
            return [dict(row) for row in db.execute("""SELECT id,request_key,task,workspace,state,
                owner,version,created_at,updated_at FROM jobs ORDER BY created_at,id""")]

    def events(self, after=0):
        with self.connect() as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM events WHERE seq>? ORDER BY seq LIMIT 200", (after,))]


def select_route(candidates, allowed_ids, capability):
    """Offline policy only; ready means a caller supplied fresh verified health."""
    valid = []
    for route in candidates:
        if route["id"] not in allowed_ids or route.get("state") != "ready":
            continue
        if capability not in route.get("capabilities", []):
            continue
        if route["provider"] == "antigravity" and route["model"] != "gemini-3.8-flash-high":
            continue
        valid.append(route)
    return min(valid, key=lambda r: (r.get("priority", 100), r["id"])) if valid else None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list")
    events = commands.add_parser("events")
    events.add_argument("--after", type=int, default=0)
    submit = commands.add_parser("submit")
    submit.add_argument("--key", required=True)
    submit.add_argument("--workspace", required=True)
    submit.add_argument("task")
    args = parser.parse_args()
    store = Store(args.db)
    if args.command == "submit":
        result = {"id": store.submit(args.key, args.task, args.workspace), "execution_started": False}
    elif args.command == "events":
        result = store.events(args.after)
    else:
        result = store.list()
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
