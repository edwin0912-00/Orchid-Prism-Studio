"""Durable execution attempts, with v1 compatibility and v2 session leases."""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from typing import Any, Mapping

from board import Store

RUNTIMES = {"codex", "claude", "antigravity"}
ALLOWED_TARGETS = {
    "running",
    "waiting_on_approval",
    "awaiting_review",
    "needs_reconcile",
    "failed",
    "cancelled",
}
TERMINAL_STATES = {"failed", "cancelled", "awaiting_review", "accepted", "rejected"}
ACTIVE_STATES = {"dispatching", "running", "waiting_on_approval", "needs_reconcile"}


def _validate_str(val, name="value"):
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"{name} must be a non-empty string")
    if "\0" in val:
        raise ValueError(f"{name} cannot contain NUL")
    return val


def _validate_id(val, name="id"):
    _validate_str(val, name)
    if val.startswith("-") or any(c.isspace() or c == "\0" for c in val):
        raise ValueError(f"invalid {name}: no leading '-' or whitespace/NUL")
    return val


def _json_object(value: Any, name: str) -> str:
    if not isinstance(value, Mapping):
        raise ValueError(f"{name} must be an object")
    try:
        return json.dumps(dict(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as error:
        raise ValueError(f"invalid {name}") from error


def _snapshot(row):
    if row is None:
        return None
    data = dict(row)
    data.pop("owner_token", None)
    raw = data.get("native_handle_json")
    if raw:
        try:
            data["native_handle"] = json.loads(raw)
        except (TypeError, ValueError, json.JSONDecodeError):
            data["native_handle"] = None
    return data


def _is_v2(db) -> bool:
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='native_sessions'"
    ).fetchone() is not None


def _derive_native_id(handle: Mapping[str, Any], runtime: str) -> str:
    if not isinstance(handle, Mapping):
        raise ValueError("native handle must be an object")
    if handle.get("runtime") not in (None, runtime):
        raise ValueError("native handle runtime mismatch")
    if runtime == "codex":
        # Attempts identify the turn; the reusable native session identifies
        # the thread.  Turn IDs may legitimately repeat in different threads.
        native_id = handle.get("turn_id") or handle.get("thread_id") or handle.get("native_session_id")
    elif runtime == "claude":
        native_id = handle.get("native_session_id")
    elif runtime == "antigravity":
        native_id = handle.get("run_id") or handle.get("native_session_id")
    else:
        native_id = None
    return _validate_id(native_id, "native_id")


class Attempts:
    def __init__(self, store: Store):
        self.store = store

    def prepare(
        self,
        job_id,
        owner_token,
        request_key,
        request_hash,
        runtime,
        route_id,
        *,
        session_ref: str | None = None,
        native_handle: Mapping[str, Any] | None = None,
        command_id: str | None = None,
        principal_id: str | None = None,
        generation: int | None = None,
    ):
        _validate_id(job_id, "job_id")
        _validate_id(owner_token, "owner_token")
        _validate_str(request_key, "request_key")
        _validate_str(request_hash, "request_hash")
        if runtime not in RUNTIMES:
            raise ValueError(f"runtime must be one of {sorted(RUNTIMES)}, got {runtime!r}")
        _validate_id(route_id, "route_id")
        if session_ref is not None:
            _validate_id(session_ref, "session_ref")
        if command_id is not None:
            _validate_id(command_id, "command_id")
        if principal_id is not None:
            _validate_id(principal_id, "principal_id")
        if generation is not None and (type(generation) is not int or generation < 1):
            raise ValueError("generation must be a positive integer")
        handle_json = _json_object(native_handle, "native_handle") if native_handle is not None else None

        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            v2 = _is_v2(db)
            existing = db.execute("SELECT * FROM attempts WHERE request_key=?", (request_key,)).fetchone()
            if existing:
                if (
                    existing["job_id"] != job_id
                    or existing["owner_token"] != owner_token
                    or existing["request_hash"] != request_hash
                    or existing["runtime"] != runtime
                    or existing["route_id"] != route_id
                ):
                    raise ValueError("request_key belongs to different attempt payload or owner")
                job = db.execute("SELECT token FROM jobs WHERE id=?", (job_id,)).fetchone()
                if not job or job["token"] != owner_token:
                    raise ValueError("stale owner token on job")
                return {**_snapshot(existing), "dispatch_allowed": False}

            if v2 and session_ref is not None:
                session = db.execute("SELECT runtime,active_attempt_id FROM native_sessions WHERE id=?", (session_ref,)).fetchone()
                if session is None:
                    raise ValueError("native session not found")
                if session["runtime"] != runtime:
                    raise ValueError("native session runtime mismatch")
                if session["active_attempt_id"] is not None:
                    raise ValueError("native session already has an active attempt")

            job = db.execute("SELECT state, token FROM jobs WHERE id=?", (job_id,)).fetchone()
            if not job:
                raise ValueError(f"job {job_id} not found")
            if job["token"] != owner_token:
                raise ValueError("invalid job owner token")
            if job["state"] != "leased":
                raise ValueError(f"job state must be 'leased', got {job['state']!r}")

            active = db.execute(
                "SELECT id FROM attempts WHERE job_id=? AND state IN "
                "('dispatching','running','waiting_on_approval','needs_reconcile')",
                (job_id,),
            ).fetchone()
            if active:
                raise ValueError(f"job {job_id} already has active attempt {active['id']}")

            now = time.time()
            attempt_id = str(uuid.uuid4())
            if not v2:
                db.execute(
                    "INSERT INTO attempts "
                    "(id,job_id,request_key,request_hash,runtime,route_id,owner_token,native_id,state,created_at,updated_at) "
                    "VALUES(?,?,?,?,?,?,?,NULL,'dispatching',?,?)",
                    (attempt_id, job_id, request_key, request_hash, runtime, route_id, owner_token, now, now),
                )
            else:
                db.execute(
                    "INSERT INTO attempts "
                    "(id,job_id,request_key,request_hash,runtime,route_id,owner_token,native_id,state,created_at,updated_at,"
                    "session_ref,native_handle_json,command_id,principal_id,generation) "
                    "VALUES(?,?,?,?,?,?,?,NULL,'dispatching',?,?,?,?,?,?,?)",
                    (attempt_id, job_id, request_key, request_hash, runtime, route_id, owner_token, now, now,
                     session_ref, handle_json, command_id, principal_id, generation),
                )

            db.execute(
                "UPDATE jobs SET state='dispatching', version=version+1, updated_at=? WHERE id=?",
                (now, job_id),
            )
            Store.event(db, job_id, "dispatching")
            row = db.execute("SELECT * FROM attempts WHERE id=?", (attempt_id,)).fetchone()
            return {**_snapshot(row), "dispatch_allowed": True}

    def acknowledge(
        self,
        attempt_id,
        owner_token,
        native_id=None,
        *,
        native_handle: Mapping[str, Any] | None = None,
        handle: Mapping[str, Any] | None = None,
        session_ref: str | None = None,
        command_id: str | None = None,
        principal_id: str | None = None,
        generation: int | None = None,
    ):
        _validate_id(attempt_id, "attempt_id")
        _validate_id(owner_token, "owner_token")
        if native_handle is None and handle is not None:
            native_handle = handle

        # A mapping supplied in the old positional native_id slot is a new
        # handle-aware call.  A real native ID remains a valid legacy call.
        if isinstance(native_id, Mapping):
            if native_handle is not None:
                raise ValueError("native handle supplied twice")
            native_handle = native_id
            native_id = None
        if native_handle is not None and not isinstance(native_handle, Mapping):
            raise ValueError("native_handle must be an object")
        if native_id is not None:
            _validate_id(native_id, "native_id")
        if session_ref is not None:
            _validate_id(session_ref, "session_ref")
        if command_id is not None:
            _validate_id(command_id, "command_id")
        if principal_id is not None:
            _validate_id(principal_id, "principal_id")
        if generation is not None and (type(generation) is not int or generation < 1):
            raise ValueError("generation must be a positive integer")

        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            model_mismatch = False
            attempt = db.execute("SELECT * FROM attempts WHERE id=?", (attempt_id,)).fetchone()
            if not attempt:
                raise ValueError(f"attempt {attempt_id} not found")
            if attempt["owner_token"] != owner_token:
                raise ValueError("invalid ownership token for attempt")

            job = db.execute("SELECT state, token FROM jobs WHERE id=?", (attempt["job_id"],)).fetchone()
            if not job or job["token"] != owner_token:
                raise ValueError("stale ownership token on job")
            if job["state"] != attempt["state"]:
                raise ValueError("job state changed independently; reconcile before acknowledging")

            is_v2 = _is_v2(db)
            current_handle = None
            if attempt["native_handle_json"] if is_v2 else False:
                try:
                    current_handle = json.loads(attempt["native_handle_json"])
                except (TypeError, ValueError, json.JSONDecodeError) as error:
                    raise ValueError("corrupt attempt native handle") from error

            if session_ref is None and is_v2:
                session_ref = attempt["session_ref"]
            if command_id is None and is_v2:
                command_id = attempt["command_id"]
            if principal_id is None and is_v2:
                principal_id = attempt["principal_id"]
            if generation is None and is_v2:
                generation = attempt["generation"]

            if native_handle is not None:
                runtime = native_handle.get("runtime") or attempt["runtime"]
                job_scope = db.execute('SELECT workspace FROM jobs WHERE id=?', (attempt['job_id'],)).fetchone()
                if job_scope is None or native_handle.get('workspace') != job_scope['workspace']:
                    raise ValueError('native handle does not match exact task workspace')
                native_id_from_handle = _derive_native_id(native_handle, runtime)
                if native_id is not None and native_id != native_id_from_handle:
                    raise ValueError("native_id does not match native handle")
                native_id = native_id_from_handle
                requested = native_handle.get("requested_model")
                observed = native_handle.get("observed_model")
                if requested and observed and requested != observed:
                    # Retain the exact handle for reconciliation, but never
                    # promote a response with a mismatched observed model to
                    # running/accepted execution.
                    model_mismatch = True
                if session_ref is None and is_v2 and native_handle.get("profile") and native_handle.get("workspace"):
                    # Bind before completing the attempt transaction only when
                    # the caller did not already supply the reusable session.
                    # The row is immutable identity; this does not start work.
                    db.execute("SAVEPOINT bind_native_session")
                    try:
                        # NativeSessionStore uses its own connection, so bind
                        # through the current transaction's equivalent DDL.
                        if runtime == "codex":
                            native_session_id = native_handle.get("native_session_id") or native_handle.get("thread_id")
                        elif runtime == "claude":
                            native_session_id = native_handle.get("native_session_id")
                        else:
                            native_session_id = native_handle.get("native_session_id") or native_handle.get("run_id")
                        native_session_id = _validate_id(native_session_id, "native_session_id")
                        existing_session = db.execute(
                            "SELECT * FROM native_sessions WHERE runtime=? AND profile=? AND native_session_id=?",
                            (runtime, native_handle["profile"], native_session_id),
                        ).fetchone()
                        if existing_session:
                            from native_runtime import validate_session_scope
                            validate_session_scope(existing_session, native_handle)
                            session_ref = existing_session["id"]
                        else:
                            session_ref = str(uuid.uuid4())
                            now_session = time.time()
                            encoded = _json_object(native_handle, "native_handle")
                            db.execute(
                                "INSERT INTO native_sessions "
                                "(id,runtime,profile,native_session_id,account_pool_id,model,effort,workspace,handle_json,active_attempt_id,created_at,updated_at) "
                                "VALUES(?,?,?,?,?,?,?,?,?,NULL,?,?)",
                                (session_ref, runtime, native_handle["profile"], native_session_id,
                                 native_handle.get("account_pool_id"), native_handle.get("model") or requested,
                                 native_handle.get("effort"), native_handle["workspace"], encoded, now_session, now_session),
                            )
                        db.execute("RELEASE bind_native_session")
                    except Exception:
                        db.execute("ROLLBACK TO bind_native_session")
                        db.execute("RELEASE bind_native_session")
                        raise

            if native_id is None:
                if attempt["native_id"]:
                    native_id = attempt["native_id"]
                else:
                    raise ValueError("real native ID required")

            if attempt["native_id"] is not None:
                if attempt["native_id"] == native_id and (not native_handle or current_handle == dict(native_handle)):
                    return _snapshot(attempt)
                raise ValueError(f"attempt already bound to conflicting native_id {attempt['native_id']!r}")
            if attempt["state"] not in {"dispatching", "needs_reconcile"}:
                raise ValueError(f"cannot bind native_id when attempt state is {attempt['state']!r}")

            if is_v2 and session_ref is not None:
                session = db.execute("SELECT * FROM native_sessions WHERE id=?", (session_ref,)).fetchone()
                if session is None:
                    raise ValueError("native session not found")
                if session["runtime"] != attempt["runtime"]:
                    raise ValueError("native session runtime mismatch")
                if native_handle:
                    from native_runtime import validate_session_scope
                    validate_session_scope(session, native_handle)
                current_project = db.execute('SELECT project_id FROM prism_tasks WHERE job_id=?', (attempt['job_id'],)).fetchone()
                prior_projects = db.execute('SELECT DISTINCT t.project_id FROM attempts a JOIN prism_tasks t ON t.job_id=a.job_id '
                                            'WHERE a.session_ref=?', (session_ref,)).fetchall()
                if current_project and any(row['project_id'] != current_project['project_id'] for row in prior_projects):
                    raise ValueError('native session is already bound to another project')
                active_attempt = session["active_attempt_id"]
                if active_attempt not in (None, attempt_id):
                    raise ValueError("native session already has an active attempt")

            if is_v2 and session_ref is not None:
                existing_native = db.execute(
                    "SELECT id,session_ref FROM attempts WHERE runtime=? AND native_id=? "
                    "AND state IN ('dispatching','running','waiting_on_approval','needs_reconcile')",
                    (attempt["runtime"], native_id),
                ).fetchall()
                for row in existing_native:
                    if row["id"] != attempt_id and (row["session_ref"] in (None, session_ref)):
                        raise ValueError("native execution is already active")
            else:
                existing_native = db.execute(
                    "SELECT job_id FROM native_runs WHERE runtime=? AND native_id=?",
                    (attempt["runtime"], native_id),
                ).fetchone()
                if existing_native and existing_native["job_id"] != attempt["job_id"]:
                    raise ValueError("native run is already bound to another job")

            job_native = db.execute(
                "SELECT runtime, native_id FROM native_runs WHERE job_id=?", (attempt["job_id"],)
            ).fetchone()
            if job_native and (job_native["runtime"] != attempt["runtime"] or job_native["native_id"] != native_id):
                raise ValueError("job already has a different native run")
            if not job_native:
                try:
                    db.execute("INSERT INTO native_runs(job_id,runtime,native_id) VALUES(?,?,?)",
                               (attempt["job_id"], attempt["runtime"], native_id))
                except sqlite3.IntegrityError as error:
                    raise ValueError("native run conflict in native_runs") from error

            now = time.time()
            bound_state = "needs_reconcile" if model_mismatch else "running"
            updates = ["native_id=?", "state=?", "updated_at=?"]
            values: list[Any] = [native_id, bound_state, now]
            if is_v2:
                updates.extend(("session_ref=?", "native_handle_json=?", "command_id=?", "principal_id=?", "generation=?"))
                values.extend((session_ref, _json_object(native_handle, "native_handle") if native_handle is not None else (attempt["native_handle_json"] if attempt["native_handle_json"] else None), command_id, principal_id, generation))
            values.append(attempt_id)
            try:
                db.execute(f"UPDATE attempts SET {', '.join(updates)} WHERE id=?", values)
            except sqlite3.IntegrityError as error:
                if not is_v2:
                    raise ValueError("duplicate native_id in attempts for runtime") from error
                raise ValueError("duplicate native execution or active session lease") from error
            if is_v2 and session_ref is not None:
                changed = db.execute(
                    "UPDATE native_sessions SET active_attempt_id=?,updated_at=? WHERE id=? AND active_attempt_id IS NULL",
                    (attempt_id, now, session_ref),
                ).rowcount
                if changed != 1:
                    # Idempotent same-attempt ownership is okay; another owner
                    # was caught above, so this is a race/corrupt row.
                    current = db.execute("SELECT active_attempt_id FROM native_sessions WHERE id=?", (session_ref,)).fetchone()
                    if not current or current["active_attempt_id"] != attempt_id:
                        raise ValueError("native session lease race")

            db.execute("UPDATE jobs SET state=?, version=version+1, updated_at=? WHERE id=?", (bound_state, now, attempt["job_id"]))
            Store.event(db, attempt["job_id"], bound_state)
            row = db.execute("SELECT * FROM attempts WHERE id=?", (attempt_id,)).fetchone()
            return _snapshot(row)

    # Explicit name for callers that already have a capability-specific handle.
    acknowledge_handle = acknowledge

    def enrich_native_observation(self, attempt_id, owner_token, observed_handle: Mapping[str, Any]):
        """Persist verified provider metadata without changing the execution ID."""
        _validate_id(attempt_id, "attempt_id")
        _validate_id(owner_token, "owner_token")
        if not isinstance(observed_handle, Mapping):
            raise ValueError("native handle must be an object")
        observed_handle = dict(observed_handle)
        if observed_handle.get("runtime") != "antigravity":
            raise ValueError("Antigravity handle required")
        conversation = observed_handle.get("conversation_id") or observed_handle.get("native_session_id")
        if not isinstance(conversation, str) or not conversation.strip() or any(c in conversation for c in "\0\r\n"):
            raise ValueError("verified Antigravity conversation identity required")
        source_uri = f"antigravity://conversations/{conversation}"
        if observed_handle.get("source_uri") not in (None, source_uri):
            raise ValueError("Antigravity source URI mismatch")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            attempt = db.execute("SELECT * FROM attempts WHERE id=?", (attempt_id,)).fetchone()
            if not attempt or attempt["owner_token"] != owner_token:
                raise ValueError("invalid ownership token for attempt")
            job = db.execute("SELECT state,token FROM jobs WHERE id=?", (attempt["job_id"],)).fetchone()
            if not job or job["token"] != owner_token or job["state"] != attempt["state"]:
                raise ValueError("stale ownership token on job")
            current = json.loads(attempt["native_handle_json"] or "null")
            if not isinstance(current, dict):
                raise ValueError("current native handle is unavailable")
            for key in ("runtime", "route_id", "workspace", "profile", "run_id"):
                if observed_handle.get(key) != current.get(key):
                    raise ValueError(f"native {key} identity changed")
            prior_session = current.get("native_session_id")
            if prior_session not in (None, current.get("run_id"), conversation):
                raise ValueError("native conversation identity changed")
            enriched = {**current, "native_session_id": conversation,
                        "conversation_id": conversation, "source_uri": source_uri}
            command_handle_update = None
            command_id = attempt["command_id"]
            if command_id:
                command = db.execute("SELECT handle_json FROM external_commands WHERE id=?", (command_id,)).fetchone()
                if command is not None and command["handle_json"]:
                    command_handle = json.loads(command["handle_json"])
                    if not isinstance(command_handle, dict):
                        raise ValueError("stored command handle is invalid")
                    for key in ("runtime", "route_id", "workspace", "profile", "run_id"):
                        if command_handle.get(key) != current.get(key):
                            raise ValueError(f"command {key} identity changed")
                    command_session = command_handle.get("native_session_id")
                    if command_session not in (None, current.get("run_id"), conversation):
                        raise ValueError("command conversation identity changed")
                    command_handle.update({"native_session_id": conversation,
                                          "conversation_id": conversation, "source_uri": source_uri})
                    command_handle_update = _json_object(command_handle, "native handle")
            session_ref = attempt["session_ref"]
            if session_ref is not None:
                session = db.execute("SELECT * FROM native_sessions WHERE id=?", (session_ref,)).fetchone()
                if (session is None or session["runtime"] != "antigravity" or
                        session["profile"] != current.get("profile") or session["workspace"] != current.get("workspace")):
                    raise ValueError("native session scope changed")
                if session["native_session_id"] not in (None, current.get("run_id"), conversation):
                    raise ValueError("native session identity changed")
                target = db.execute(
                    "SELECT * FROM native_sessions WHERE runtime=? AND profile=? AND native_session_id=?",
                    ("antigravity", current.get("profile"), conversation),
                ).fetchone()
                if target is not None and target["workspace"] != current.get("workspace"):
                    raise ValueError("native conversation workspace changed")
                if target is not None and target["id"] != session["id"]:
                    project = db.execute("SELECT project_id FROM prism_tasks WHERE job_id=?", (attempt["job_id"],)).fetchone()
                    project_id = project["project_id"] if project else None
                    prior_projects = db.execute(
                        "SELECT DISTINCT t.project_id FROM attempts a JOIN prism_tasks t ON t.job_id=a.job_id WHERE a.session_ref=?",
                        (target["id"],),
                    ).fetchall()
                    if prior_projects and project_id is None:
                        raise ValueError("native conversation belongs to another project")
                    if project_id is not None and any(item["project_id"] != project_id for item in prior_projects):
                        raise ValueError("native conversation belongs to another project")
                    if target["active_attempt_id"] not in (None, attempt_id):
                        raise ValueError("native conversation is actively leased")
                    db.execute("UPDATE native_sessions SET active_attempt_id=NULL,updated_at=? WHERE id=? AND active_attempt_id=?",
                               (time.time(), session["id"], attempt_id))
                    db.execute("UPDATE attempts SET session_ref=? WHERE id=?", (target["id"], attempt_id))
                    if target["active_attempt_id"] is None:
                        changed = db.execute("UPDATE native_sessions SET active_attempt_id=?,updated_at=? WHERE id=? AND active_attempt_id IS NULL",
                                             (attempt_id, time.time(), target["id"])).rowcount
                        if changed != 1:
                            current_target = db.execute("SELECT active_attempt_id FROM native_sessions WHERE id=?", (target["id"],)).fetchone()
                            if not current_target or current_target["active_attempt_id"] != attempt_id:
                                raise ValueError("native conversation lease race")
                    session_ref = target["id"]
                elif target is None:
                    db.execute("UPDATE native_sessions SET native_session_id=?,updated_at=? WHERE id=?",
                               (conversation, time.time(), session["id"]))
                db.execute("UPDATE native_sessions SET handle_json=?,updated_at=? WHERE id=?",
                           (_json_object(enriched, "native handle"), time.time(), session_ref))
            db.execute("UPDATE attempts SET native_handle_json=?,updated_at=? WHERE id=?",
                       (_json_object(enriched, "native handle"), time.time(), attempt_id))
            if command_handle_update is not None:
                db.execute("UPDATE external_commands SET handle_json=?,updated_at=? WHERE id=?",
                           (command_handle_update, time.time(), command_id))
            return _snapshot(db.execute("SELECT * FROM attempts WHERE id=?", (attempt_id,)).fetchone())

    def observe(self, attempt_id, owner_token, state):
        _validate_id(attempt_id, "attempt_id")
        _validate_id(owner_token, "owner_token")
        if not isinstance(state, str) or state not in ALLOWED_TARGETS:
            raise ValueError(f"invalid target state: {state!r}, allowed: {sorted(ALLOWED_TARGETS)}")

        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            attempt = db.execute("SELECT * FROM attempts WHERE id=?", (attempt_id,)).fetchone()
            if not attempt:
                raise ValueError(f"attempt {attempt_id} not found")
            if attempt["owner_token"] != owner_token:
                raise ValueError("invalid ownership token for attempt")

            job = db.execute("SELECT state, token FROM jobs WHERE id=?", (attempt["job_id"],)).fetchone()
            if not job or job["token"] != owner_token:
                raise ValueError("stale owner: job token mismatch")
            if job["state"] != attempt["state"]:
                raise ValueError("job state changed independently; late observation rejected")

            current = attempt["state"]
            if state in {"running", "waiting_on_approval", "awaiting_review"} and not attempt["native_id"]:
                raise ValueError("native_id required for execution observations")
            if current == state:
                return _snapshot(attempt)
            if current in TERMINAL_STATES:
                raise ValueError(f"terminal attempt state {current!r} rejects transition to {state!r}")

            if current == "running":
                pass
            elif current == "waiting_on_approval":
                if state not in {"running", "needs_reconcile", "cancelled", "awaiting_review", "failed"}:
                    raise ValueError(f"invalid transition: {current} -> {state}")
            elif current == "dispatching":
                if state not in {"needs_reconcile", "failed", "cancelled"}:
                    raise ValueError(f"invalid transition: {current} -> {state}")
            elif current == "needs_reconcile":
                if state not in {"running", "waiting_on_approval", "awaiting_review", "failed", "cancelled"}:
                    raise ValueError(f"invalid transition: {current} -> {state}")
                if state == "awaiting_review" and not attempt["native_id"]:
                    raise ValueError("cannot transition needs_reconcile to awaiting_review without native_id")
            else:
                raise ValueError(f"unknown attempt state: {current!r}")

            now = time.time()
            db.execute("UPDATE attempts SET state=?,updated_at=? WHERE id=?", (state, now, attempt_id))
            db.execute("UPDATE jobs SET state=?,version=version+1,updated_at=? WHERE id=?", (state, now, attempt["job_id"]))
            # A session remains leased across uncertainty.  It is released only
            # after this exact attempt reaches a known terminal state.
            if state in TERMINAL_STATES and _is_v2(db):
                db.execute("UPDATE native_sessions SET active_attempt_id=NULL,updated_at=? WHERE active_attempt_id=?", (now, attempt_id))
            Store.event(db, attempt["job_id"], state)
            row = db.execute("SELECT * FROM attempts WHERE id=?", (attempt_id,)).fetchone()
            return _snapshot(row)

    def pending(self):
        with self.store.connect() as db:
            rows = db.execute(
                "SELECT * FROM attempts WHERE state IN "
                "('dispatching','running','waiting_on_approval','needs_reconcile') "
                "ORDER BY created_at ASC,id ASC"
            ).fetchall()
            return [_snapshot(row) for row in rows]

    def get(self, attempt_id):
        _validate_id(attempt_id, "attempt_id")
        with self.store.connect() as db:
            row = db.execute("SELECT * FROM attempts WHERE id=?", (attempt_id,)).fetchone()
            return _snapshot(row) if row else None

    def get_by_command(self, command_id):
        _validate_id(command_id, "command_id")
        with self.store.connect() as db:
            columns = {row[1] for row in db.execute("PRAGMA table_info(attempts)").fetchall()}
            if "command_id" not in columns:
                return None
            row = db.execute("SELECT * FROM attempts WHERE command_id=? ORDER BY created_at DESC,id DESC LIMIT 1", (command_id,)).fetchone()
            return _snapshot(row) if row else None


__all__ = ["Attempts", "ACTIVE_STATES", "ALLOWED_TARGETS", "RUNTIMES", "TERMINAL_STATES"]
