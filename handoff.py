"""Prism project handoff core implementation.

Provides ProjectHandoffs over Store for stable project identity, explicit
job bindings, immutable handoff packets, candidate readiness tracking,
and atomic owner transition via compare-and-swap.
"""

import copy
from contextlib import nullcontext
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, Dict
import uuid

from board import Store
from migrations import HANDOFF_TABLE_STATEMENTS
from projects import _validate_workspace_path

REQUIRED_CONTEXT_KEYS = {"goal", "decisions", "plan", "code_refs", "sources", "blockers"}
SECRET_SUFFIXES = ("token", "secret", "password", "passwd", "credential", "credentials", "apikey")
MAX_PACKET_BYTES = 1024 * 1024


def _canonical_json(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode("utf-8")


def _validate_id(val: Any, name: str) -> str:
    """Validate non-empty string identifier rejecting booleans, whitespace, and NUL bytes."""
    if isinstance(val, bool) or not isinstance(val, str) or not val.strip():
        raise ValueError(f"{name} must be a non-empty string, got {val!r}")
    if "\0" in val:
        raise ValueError(f"{name} cannot contain NUL byte")
    return val.strip()


def _validate_generation(generation: Any, name: str = "generation") -> int:
    """Validate positive integer generation rejecting booleans and non-integers."""
    if isinstance(generation, bool) or not isinstance(generation, int) or generation < 1:
        raise ValueError(f"{name} must be a positive integer, got {generation!r}")
    return generation


def _validate_context(context: Any) -> Dict[str, Any]:
    """Validate context dictionary: exactly 6 keys, no credentials, finite JSON primitives."""
    if not isinstance(context, dict):
        raise ValueError("context must be a dictionary")
    if set(context.keys()) != REQUIRED_CONTEXT_KEYS:
        raise ValueError(
            f"context must contain exactly {sorted(REQUIRED_CONTEXT_KEYS)}, got {sorted(context.keys())}"
        )

    def check_obj(obj: Any):
        if isinstance(obj, float):
            if math.isnan(obj) or math.isinf(obj):
                raise ValueError("context contains non-finite numbers (NaN or Infinity)")
        elif isinstance(obj, dict):
            for k, v in obj.items():
                if not isinstance(k, str):
                    raise ValueError("context dictionary keys must be strings")
                normalized_key = re.sub(r"[^a-z0-9]", "", k.casefold())
                if normalized_key in {"auth", "authorization", "cookie", "setcookie"} or normalized_key.endswith(SECRET_SUFFIXES):
                    raise ValueError(f"credential-bearing transport field found in context: {k!r}")
                check_obj(v)
        elif isinstance(obj, list):
            for item in obj:
                check_obj(item)
        elif obj is not None and not isinstance(obj, (bool, int, str)):
            raise ValueError(f"unsupported non-JSON type in context: {type(obj).__name__}")

    check_obj(context)
    try:
        json.dumps(context, allow_nan=False)
    except (ValueError, TypeError) as e:
        raise ValueError(f"context is not valid JSON: {e}") from e

    return copy.deepcopy(context)


CREDENTIAL_ASSIGNMENT_RE = re.compile(
    r"""
    \bBearer\s+\S+
    | \b[a-zA-Z0-9_.-]*(?:token|secret|password|passwd|authorization|credential|api[_-]?key)[a-zA-Z0-9_.-]*\s*[:=]\s*\S+
    """,
    re.IGNORECASE | re.VERBOSE,
)


def _validate_failure_reason(reason: Any) -> str:
    """Validate bounded, newline-free failure reason rejecting credential assignments and Bearer values."""
    if isinstance(reason, bool) or not isinstance(reason, str) or not reason.strip():
        raise ValueError(f"failure reason must be a non-empty string, got {reason!r}")
    if "\0" in reason:
        raise ValueError("failure reason cannot contain NUL byte")
    if "\n" in reason or "\r" in reason:
        raise ValueError("failure reason must be a single line; raw multiline stderr is not permitted")
    if len(reason) > 4096:
        raise ValueError("failure reason exceeds maximum length of 4096 characters")

    cleaned = reason.strip()
    if CREDENTIAL_ASSIGNMENT_RE.search(cleaned):
        raise ValueError("failure reason must not contain credential assignments or Bearer tokens")

    return cleaned


def _format_project(row: sqlite3.Row) -> Dict[str, Any]:
    result = {
        "id": row["id"],
        "key": row["key"],
        "workspace": row["workspace"],
        "owner_session_id": row["owner_session_id"],
        "generation": row["generation"],
        "created_at": row["created_at"],
    }
    # v2 adds product-facing fields.  The legacy tests use a v1 Store and
    # therefore intentionally receive only the original record shape.
    names = set(row.keys())
    if "name" in names:
        result.update({
            "name": row["name"],
            "goal": row["goal"],
            "revision": row["revision"],
            "queue_paused": bool(row["queue_paused"]),
            "product_version": row["product_version"],
        })
    return result


def _format_handoff(row: sqlite3.Row) -> Dict[str, Any]:
    encoded = row["packet_json"].encode("utf-8")
    if len(encoded) > MAX_PACKET_BYTES or hashlib.sha256(encoded).hexdigest() != row["packet_hash"]:
        raise ValueError("saved handoff packet failed its integrity check")
    packet = json.loads(row["packet_json"])
    return {
        "id": row["id"],
        "project_id": row["project_id"],
        "request_id": row["request_id"],
        "from_owner": row["from_owner"],
        "from_generation": row["from_generation"],
        "target_route_id": row["target_route_id"],
        "packet_hash": row["packet_hash"],
        "packet": packet,
        "state": row["state"],
        "candidate_session_id": row["candidate_session_id"],
        "failure_reason": row["failure_reason"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


class ProjectHandoffs:
    """Internal trusted-controller core for Prism project identity and handoff."""

    def __init__(self, store: Store):
        if not isinstance(store, Store):
            raise TypeError("store must be a Store instance")
        self.store = store
        self._init_db()

    def _init_db(self) -> None:
        """Initialize the declared optional handoff tables atomically in one transaction."""
        with self.store.connect() as db:
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("BEGIN IMMEDIATE")
            for stmt in HANDOFF_TABLE_STATEMENTS:
                db.execute(stmt)

    def register(self, key: str, workspace: str, owner_session_id: str, *,
                 name: str | None = None, goal: str = "", db=None) -> Dict[str, Any]:
        """Register or replay persistent project identity.

        ``db`` lets the controller perform project creation and its command
        result in one BEGIN IMMEDIATE transaction.  The legacy call shape
        still opens and commits its own transaction.
        """
        key = _validate_id(key, "key")
        owner_session_id = _validate_id(owner_session_id, "owner_session_id")
        canonical_ws = str(_validate_workspace_path(workspace))
        if name is not None:
            if type(name) is not str or not name.strip() or len(name) > 200 or "\0" in name:
                raise ValueError("name must be a non-empty bounded string")
            name = name.strip()
        if type(goal) is not str or len(goal) > 65536 or "\0" in goal:
            raise ValueError("goal must be a bounded string")

        connection = nullcontext(db) if db is not None else self.store.connect()
        with connection as db:
            if db is None:
                raise RuntimeError("database connection unavailable")
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM prism_projects WHERE key = ?", (key,)).fetchone()
            if row:
                if row["workspace"] != canonical_ws:
                    raise ValueError(
                        f"project key {key!r} already registered with different workspace: "
                        f"{row['workspace']!r} != {canonical_ws!r}"
                    )
                return _format_project(row)

            project_id = str(uuid.uuid4())
            now = time.time()
            columns = {r[1] for r in db.execute("PRAGMA table_info(prism_projects)")}
            if "name" in columns:
                db.execute(
                    "INSERT INTO prism_projects "
                    "(id,key,workspace,owner_session_id,generation,created_at,name,goal,revision,policy_json,queue_paused,product_version) "
                    "VALUES(?,?,?,?,1,?,?,?,1,'{}',0,'0.0.1')",
                    (project_id, key, canonical_ws, owner_session_id, now,
                     name or key, goal),
                )
            else:
                db.execute(
                    "INSERT INTO prism_projects (id, key, workspace, owner_session_id, generation, created_at) "
                    "VALUES (?, ?, ?, ?, 1, ?)",
                    (project_id, key, canonical_ws, owner_session_id, now),
                )
            new_row = db.execute("SELECT * FROM prism_projects WHERE id = ?", (project_id,)).fetchone()
            return _format_project(new_row)

    def get(self, project_id: str) -> Dict[str, Any]:
        """Retrieve project record by ID."""
        project_id = _validate_id(project_id, "project_id")
        with self.store.connect() as db:
            row = db.execute("SELECT * FROM prism_projects WHERE id = ?", (project_id,)).fetchone()
            if not row:
                raise ValueError(f"project not found: {project_id!r}")
            return _format_project(row)

    def get_by_key(self, key: str) -> Dict[str, Any] | None:
        key = _validate_id(key, "key")
        with self.store.connect() as db:
            row = db.execute("SELECT * FROM prism_projects WHERE key=?", (key,)).fetchone()
            return _format_project(row) if row else None

    def list(self) -> list[Dict[str, Any]]:
        with self.store.connect() as db:
            rows = db.execute("SELECT * FROM prism_projects ORDER BY created_at,id").fetchall()
            return [_format_project(row) for row in rows]

    def rename(self, project_id: str, name: str, *, db=None) -> Dict[str, Any]:
        project_id = _validate_id(project_id, "project_id")
        if type(name) is not str or not name.strip() or len(name) > 200 or "\0" in name:
            raise ValueError("name must be a non-empty bounded string")
        connection = nullcontext(db) if db is not None else self.store.connect()
        with connection as db:
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM prism_projects WHERE id=?", (project_id,)).fetchone()
            if row is None:
                raise ValueError("project not found")
            columns = {r[1] for r in db.execute("PRAGMA table_info(prism_projects)")}
            if "name" not in columns:
                raise ValueError("project rename requires Prism schema v2")
            db.execute("UPDATE prism_projects SET name=? WHERE id=?", (name.strip(), project_id))
            return _format_project(db.execute("SELECT * FROM prism_projects WHERE id=?", (project_id,)).fetchone())

    def rebind(self, project_id: str, workspace: str, *, db=None) -> Dict[str, Any]:
        project_id = _validate_id(project_id, "project_id")
        canonical_ws = str(_validate_workspace_path(workspace))
        connection = nullcontext(db) if db is not None else self.store.connect()
        with connection as db:
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM prism_projects WHERE id=?", (project_id,)).fetchone()
            if row is None:
                raise ValueError("project not found")
            conflict = db.execute("SELECT id FROM prism_projects WHERE workspace=? AND id<>?",
                                  (canonical_ws, project_id)).fetchone()
            if conflict:
                raise ValueError("workspace is already attached to another project")
            db.execute("UPDATE prism_projects SET workspace=? WHERE id=?", (canonical_ws, project_id))
            # Preserve repository identity while moving its canonical path.
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='prism_repositories'").fetchone():
                db.execute("UPDATE prism_repositories SET workspace=? WHERE project_id=? AND state='local'",
                           (canonical_ws, project_id))
            return _format_project(db.execute("SELECT * FROM prism_projects WHERE id=?", (project_id,)).fetchone())

    def bind_job(self, project_id: str, job_id: str) -> None:
        """Bind an existing job to a project under identical canonical workspace."""
        project_id = _validate_id(project_id, "project_id")
        job_id = _validate_id(job_id, "job_id")

        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            proj = db.execute("SELECT * FROM prism_projects WHERE id = ?", (project_id,)).fetchone()
            if not proj:
                raise ValueError(f"project not found: {project_id!r}")

            job = db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if not job:
                raise ValueError(f"job not found: {job_id!r}")

            job_ws = str(Path(job["workspace"]).resolve())
            proj_ws = str(Path(proj["workspace"]).resolve())
            if job_ws != proj_ws:
                raise ValueError(
                    f"job workspace {job_ws!r} does not match project workspace {proj_ws!r}"
                )

            existing_binding = db.execute(
                "SELECT project_id FROM prism_project_jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            if existing_binding:
                if existing_binding["project_id"] == project_id:
                    return
                raise ValueError(
                    f"job {job_id!r} is already bound to another project: {existing_binding['project_id']!r}"
                )

            db.execute(
                "INSERT INTO prism_project_jobs (project_id, job_id) VALUES (?, ?)",
                (project_id, job_id),
            )

    def prepare(
        self,
        project_id: str,
        request_id: str,
        actor: str,
        expected_generation: int,
        target_route_id: str,
        context: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Snapshot public state into an immutable packet and transition handoff to prepared."""
        project_id = _validate_id(project_id, "project_id")
        request_id = _validate_id(request_id, "request_id")
        actor = _validate_id(actor, "actor")
        expected_generation = _validate_generation(expected_generation, "expected_generation")
        target_route_id = _validate_id(target_route_id, "target_route_id")
        validated_context = _validate_context(context)

        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            proj = db.execute("SELECT * FROM prism_projects WHERE id = ?", (project_id,)).fetchone()
            if not proj:
                raise ValueError(f"project not found: {project_id!r}")

            if proj["owner_session_id"] != actor or proj["generation"] != expected_generation:
                raise ValueError(
                    f"actor/generation conflict: project has owner {proj['owner_session_id']!r} and gen {proj['generation']}, "
                    f"expected {actor!r} and {expected_generation}"
                )

            existing_h = db.execute(
                "SELECT * FROM prism_handoffs WHERE project_id = ? AND request_id = ?",
                (project_id, request_id),
            ).fetchone()
            if existing_h:
                saved_packet = json.loads(existing_h["packet_json"])
                saved_context = {
                    k: saved_packet[k]
                    for k in ("goal", "decisions", "plan", "code_refs", "sources", "blockers")
                }
                if (
                    existing_h["from_owner"] != actor
                    or existing_h["from_generation"] != expected_generation
                    or existing_h["target_route_id"] != target_route_id
                    or _canonical_json(saved_context) != _canonical_json(validated_context)
                ):
                    raise ValueError("idempotent replay conflict: changed parameters under same request_id")
                return _format_handoff(existing_h)

            job_rows = db.execute(
                """
                SELECT j.id, j.request_key, j.fingerprint, j.task, j.workspace,
                       j.state, j.owner, j.version, j.created_at, j.updated_at
                FROM jobs j
                JOIN prism_project_jobs pj ON j.id = pj.job_id
                WHERE pj.project_id = ?
                ORDER BY j.created_at ASC, j.id ASC
                """,
                (project_id,),
            ).fetchall()

            jobs_list = [dict(row) for row in job_rows]

            attempt_rows = db.execute(
                """
                SELECT a.id, a.job_id, a.request_key, a.request_hash, a.runtime,
                       a.route_id, a.native_id, a.state, a.created_at, a.updated_at
                FROM attempts a
                JOIN prism_project_jobs pj ON a.job_id = pj.job_id
                WHERE pj.project_id = ?
                ORDER BY a.created_at ASC, a.id ASC
                """,
                (project_id,),
            ).fetchall()

            attempts_list = [dict(row) for row in attempt_rows]

            packet = {
                "goal": validated_context["goal"],
                "decisions": validated_context["decisions"],
                "plan": validated_context["plan"],
                "code_refs": validated_context["code_refs"],
                "sources": validated_context["sources"],
                "blockers": validated_context["blockers"],
                "jobs": jobs_list,
                "attempts": attempts_list,
            }

            encoded = _canonical_json(packet)
            if len(encoded) > MAX_PACKET_BYTES:
                raise ValueError("handoff packet exceeds 1 MiB; retain sources by reference")
            packet_hash = hashlib.sha256(encoded).hexdigest()

            handoff_id = str(uuid.uuid4())
            now = time.time()
            db.execute(
                """
                INSERT INTO prism_handoffs (
                    id, project_id, request_id, from_owner, from_generation,
                    target_route_id, packet_hash, packet_json, state,
                    candidate_session_id, failure_reason, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'prepared', NULL, NULL, ?, ?)
                """,
                (
                    handoff_id,
                    project_id,
                    request_id,
                    actor,
                    expected_generation,
                    target_route_id,
                    packet_hash,
                    encoded.decode("utf-8"),
                    now,
                    now,
                ),
            )
            row = db.execute("SELECT * FROM prism_handoffs WHERE id = ?", (handoff_id,)).fetchone()
            return _format_handoff(row)

    def record_candidate(
        self,
        handoff_id: str,
        native_session_id: str,
        observed_route_id: str,
        packet_hash: str,
    ) -> Dict[str, Any]:
        """Record candidate readiness for takeover."""
        handoff_id = _validate_id(handoff_id, "handoff_id")
        native_session_id = _validate_id(native_session_id, "native_session_id")
        observed_route_id = _validate_id(observed_route_id, "observed_route_id")
        packet_hash = _validate_id(packet_hash, "packet_hash")

        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            h = db.execute("SELECT * FROM prism_handoffs WHERE id = ?", (handoff_id,)).fetchone()
            if not h:
                raise ValueError(f"handoff not found: {handoff_id!r}")

            p = db.execute("SELECT * FROM prism_projects WHERE id = ?", (h["project_id"],)).fetchone()
            if not p:
                raise ValueError(f"project not found: {h['project_id']!r}")
            if p["generation"] != h["from_generation"]:
                raise ValueError(
                    f"source generation is stale: project is at generation {p['generation']}, "
                    f"handoff prepared from {h['from_generation']}"
                )

            if h["state"] == "ready":
                if (
                    h["candidate_session_id"] == native_session_id
                    and h["target_route_id"] == observed_route_id
                    and h["packet_hash"] == packet_hash
                ):
                    return _format_handoff(h)
                raise ValueError(
                    f"candidate conflict: handoff already has candidate {h['candidate_session_id']!r}"
                )

            if h["state"] != "prepared":
                raise ValueError(f"cannot record candidate in state {h['state']!r}")

            if h["target_route_id"] != observed_route_id:
                raise ValueError(
                    f"observed route {observed_route_id!r} does not match target route {h['target_route_id']!r}"
                )
            if h["packet_hash"] != packet_hash:
                raise ValueError("packet hash does not match prepared packet hash")

            now = time.time()
            db.execute(
                """
                UPDATE prism_handoffs
                SET candidate_session_id = ?, state = 'ready', updated_at = ?
                WHERE id = ?
                """,
                (native_session_id, now, handoff_id),
            )
            updated = db.execute("SELECT * FROM prism_handoffs WHERE id = ?", (handoff_id,)).fetchone()
            return _format_handoff(updated)

    def activate(self, handoff_id: str, actor: str, expected_generation: int) -> Dict[str, Any]:
        """Atomically transfer project ownership and generation to ready candidate."""
        handoff_id = _validate_id(handoff_id, "handoff_id")
        actor = _validate_id(actor, "actor")
        expected_generation = _validate_generation(expected_generation, "expected_generation")

        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            h = db.execute("SELECT * FROM prism_handoffs WHERE id = ?", (handoff_id,)).fetchone()
            if not h:
                raise ValueError(f"handoff not found: {handoff_id!r}")

            if h["state"] == "committed":
                if actor != h["from_owner"] or expected_generation != h["from_generation"]:
                    raise ValueError("actor or expected_generation does not match committed handoff")
                res = _format_handoff(h)
                res["owner_session_id"] = h["candidate_session_id"]
                res["generation"] = h["from_generation"] + 1
                return res

            if h["state"] != "ready":
                raise ValueError(f"cannot activate handoff in state {h['state']!r}; must be 'ready'")

            if not h["candidate_session_id"]:
                raise ValueError("candidate session id is missing")

            if actor != h["from_owner"] or expected_generation != h["from_generation"]:
                raise ValueError("actor or expected_generation does not match handoff")

            cur = db.execute(
                """
                UPDATE prism_projects
                SET owner_session_id = ?, generation = generation + 1
                WHERE id = ? AND owner_session_id = ? AND generation = ?
                """,
                (h["candidate_session_id"], h["project_id"], actor, expected_generation),
            )
            if cur.rowcount != 1:
                raise ValueError("stale generation or owner mismatch: takeover rejected")

            now = time.time()
            db.execute(
                "UPDATE prism_handoffs SET state = 'committed', updated_at = ? WHERE id = ?",
                (now, handoff_id),
            )

            committed_h = db.execute("SELECT * FROM prism_handoffs WHERE id = ?", (handoff_id,)).fetchone()
            res = _format_handoff(committed_h)
            res["owner_session_id"] = h["candidate_session_id"]
            res["generation"] = h["from_generation"] + 1
            return res

    def fail(self, handoff_id: str, reason: str) -> Dict[str, Any]:
        """Mark a prepared or ready handoff as failed, preserving incumbent owner."""
        handoff_id = _validate_id(handoff_id, "handoff_id")
        valid_reason = _validate_failure_reason(reason)

        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            h = db.execute("SELECT * FROM prism_handoffs WHERE id = ?", (handoff_id,)).fetchone()
            if not h:
                raise ValueError(f"handoff not found: {handoff_id!r}")

            if h["state"] == "committed":
                raise ValueError("cannot fail an already committed handoff")

            if h["state"] == "failed":
                return _format_handoff(h)

            if h["state"] not in ("prepared", "ready"):
                raise ValueError(f"cannot fail handoff in state {h['state']!r}")

            now = time.time()
            db.execute(
                "UPDATE prism_handoffs SET state = 'failed', failure_reason = ?, updated_at = ? WHERE id = ?",
                (valid_reason, now, handoff_id),
            )
            updated = db.execute("SELECT * FROM prism_handoffs WHERE id = ?", (handoff_id,)).fetchone()
            return _format_handoff(updated)

    def can_control(self, project_id: str, actor: str, generation: int) -> bool:
        """Check if an actor has current control authority for an exact generation."""
        if isinstance(generation, bool) or not isinstance(generation, int) or generation < 1:
            return False
        if isinstance(actor, bool) or not isinstance(actor, str) or not actor.strip():
            return False
        if isinstance(project_id, bool) or not isinstance(project_id, str) or not project_id.strip():
            return False

        with self.store.connect() as db:
            row = db.execute(
                "SELECT owner_session_id, generation FROM prism_projects WHERE id = ?",
                (project_id.strip(),),
            ).fetchone()
            if not row:
                return False
            return row["owner_session_id"] == actor.strip() and row["generation"] == generation
