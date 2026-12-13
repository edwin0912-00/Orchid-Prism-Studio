"""Orchid P07 pure durable peer-board evidence ledger.

Provides the Board extension over Store for multi-agent advisory consensus,
immutable revision history, deterministic summary ordering, and strictly
enforced root review requirements.

This module is an advisory evidence ledger only:
- Majority or model agreement must never constitute acceptance.
- All decisions require root review (requires_root_review=True).
- No accept, merge, start, cancel, retry, integrate, or provisioning methods exist.
- No tokens or credentials are stored or exposed.
"""

import math
import re
import sqlite3
import time
from typing import Any, Dict, List, Optional, Union
import unicodedata
import uuid

from board import Store
from migrations import BOARD_SCHEMA_DDL

CONSERVATIVE_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
SECRET_KEYS = ("token", "secret", "password", "credential", "auth")


def _validate_plain_text(val: Any, name: str, max_bytes: int = 16 * 1024) -> str:
    """Validate non-empty plain text within byte bounds without control characters."""
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"{name} must be a non-empty string")
    encoded = val.encode("utf-8")
    if len(encoded) > max_bytes:
        raise ValueError(f"{name} exceeds maximum bounded size of {max_bytes} bytes (got {len(encoded)})")
    for ch in val:
        if unicodedata.category(ch) == "Cc" and ch not in ("\n", "\r", "\t"):
            raise ValueError(f"{name} contains forbidden control character: {ord(ch):#x}")
    return val


def _validate_id(val: Any, name: str = "id") -> str:
    """Validate conservative identifier (1-64 chars, alphanumeric, underscore, hyphen; no leading hyphen)."""
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"{name} must be a non-empty string")
    if "\0" in val:
        raise ValueError(f"{name} must not contain NUL byte")
    if not CONSERVATIVE_ID_RE.match(val):
        raise ValueError(
            f"{name} must be a conservative identifier (1-64 alphanumeric, '_', '-'; no leading '-'): {val!r}"
        )
    return val


def _validate_advisor_kind(kind: Any) -> str:
    """Validate advisor kind: strictly chair, peer, or advisor."""
    if not isinstance(kind, str):
        raise ValueError("advisor_kind must be a string")
    if kind not in ("chair", "peer", "advisor"):
        raise ValueError(f"advisor_kind must be exactly 'chair', 'peer', or 'advisor', got {kind!r}")
    return kind


def _validate_confidence(confidence: Any) -> float:
    """Validate finite confidence score between 0.0 and 1.0 inclusive (rejecting NaN/inf/bool)."""
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        raise ValueError("confidence must be a float or int between 0.0 and 1.0")
    if math.isnan(confidence) or math.isinf(confidence):
        raise ValueError("confidence must be finite (rejecting NaN and infinity)")
    if not (0.0 <= confidence <= 1.0):
        raise ValueError("confidence must be between 0.0 and 1.0 inclusive")
    return float(confidence)


def _validate_expected_version(expected_version: Any, allow_none: bool = False) -> Optional[int]:
    """Validate exact positive integer version."""
    if expected_version is None:
        if allow_none:
            return None
        raise ValueError("expected_version is required")
    if isinstance(expected_version, bool) or not isinstance(expected_version, int) or expected_version < 1:
        raise ValueError("expected_version must be an exact positive integer")
    return expected_version


def _extract_board_id(board_id: Any) -> str:
    """Extract string identifier whether passed as raw string or mapping."""
    if isinstance(board_id, dict):
        bid = board_id.get("id") or board_id.get("board_id")
        if bid and isinstance(bid, str):
            return bid
    if isinstance(board_id, str) and board_id.strip():
        return board_id
    raise ValueError(f"invalid board_id: {board_id!r}")


def _conceal_tokens(data: Any) -> Any:
    """Recursively ensure no secret or token fields are exposed."""
    if isinstance(data, dict):
        cleaned = {}
        for k, v in data.items():
            if any(secret in k.lower() for secret in SECRET_KEYS):
                continue
            if isinstance(v, dict):
                cleaned[k] = _conceal_tokens(v)
            elif isinstance(v, list):
                cleaned[k] = [_conceal_tokens(item) for item in v]
            else:
                cleaned[k] = v
        return cleaned
    elif isinstance(data, list):
        return [_conceal_tokens(item) for item in data]
    return data


def _snapshot_board(row: sqlite3.Row) -> Dict[str, Any]:
    """Convert SQLite row to sanitized dictionary with dual id keys."""
    d = dict(row)
    d["board_id"] = d["id"]
    return _conceal_tokens(d)


class Board:
    """Pure durable peer-board evidence ledger over the existing Store.

    Declared as a dedicated SQLite companion extension to preserve the Store's
    migration invariants while persisting all peer board state, advice, and
    revisions across Store reopen.
    """

    def __init__(self, store: Store):
        if not isinstance(store, Store):
            raise TypeError("store must be a Store instance")
        self.store = store
        self._init_db()

    def _init_db(self) -> None:
        """Initialize the declared optional tables in the Store database."""
        with self.store.connect() as db:
            db.execute("PRAGMA foreign_keys = ON")
            db.executescript(BOARD_SCHEMA_DDL)

    def open(
        self,
        key: str,
        task_hash: str,
        chair_id: str,
        expected_version: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Create immutable request with revision/version and state open.

        Same key/task_hash/chair is idempotent; conflicting use of key rejects.
        """
        key = _validate_plain_text(key, "key", max_bytes=256)
        task_hash = _validate_plain_text(task_hash, "task_hash", max_bytes=256)
        chair_id = _validate_id(chair_id, "chair_id")
        exp_ver = _validate_expected_version(expected_version, allow_none=True)

        now = time.time()
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT * FROM boards WHERE key=?", (key,)).fetchone()
            if existing:
                if existing["task_hash"] != task_hash or existing["chair_id"] != chair_id:
                    raise ValueError(
                        f"conflicting use of key {key!r}: already bound to different task_hash or chair_id"
                    )
                if exp_ver is not None and existing["version"] != exp_ver:
                    raise ValueError(
                        f"optimistic conflict: version mismatch on idempotent open, expected {exp_ver}, got {existing['version']}"
                    )
                return _snapshot_board(existing)

            if exp_ver is not None and exp_ver != 1:
                raise ValueError(
                    f"optimistic conflict: initial version for new board is 1, but expected_version {exp_ver} was specified"
                )

            board_id = str(uuid.uuid4())
            db.execute(
                """INSERT INTO boards (id, key, task_hash, chair_id, revision, version, state, created_at, updated_at)
                   VALUES (?, ?, ?, ?, 1, 1, 'open', ?, ?)""",
                (board_id, key, task_hash, chair_id, now, now),
            )
            row = db.execute("SELECT * FROM boards WHERE id=?", (board_id,)).fetchone()
            return _snapshot_board(row)

    def record_advice(
        self,
        board_id: Union[str, Dict[str, Any]],
        advisor_id: str,
        advisor_kind: str,
        evidence: str,
        recommendation: str,
        confidence: Union[float, int],
    ) -> Dict[str, Any]:
        """Record advisory evidence only; no acceptance or integration.

        advisor_id must be conservative; advisor_kind exactly chair|peer|advisor;
        evidence/recommendation bounded nonempty plain text <=16 KiB without control characters;
        confidence finite 0..1 including rejecting NaN/infinity.
        """
        bid = _extract_board_id(board_id)
        aid = _validate_id(advisor_id, "advisor_id")
        akind = _validate_advisor_kind(advisor_kind)
        ev = _validate_plain_text(evidence, "evidence")
        rec = _validate_plain_text(recommendation, "recommendation")
        conf = _validate_confidence(confidence)

        now = time.time()
        advice_id = str(uuid.uuid4())

        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            board = db.execute("SELECT * FROM boards WHERE id=? OR key=?", (bid, bid)).fetchone()
            if not board:
                raise ValueError(f"board not found: {bid!r}")
            if board["state"] != "open":
                raise ValueError(f"board state must be open to record advice, got {board['state']!r}")

            if akind == "chair" and aid != board["chair_id"]:
                raise ValueError(
                    f"chair mismatch: advisor_id {aid!r} does not match recorded chair {board['chair_id']!r}"
                )

            current_revision = board["revision"]
            db.execute(
                """INSERT INTO advice (id, board_id, revision, advisor_id, advisor_kind, evidence, recommendation, confidence, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (advice_id, board["id"], current_revision, aid, akind, ev, rec, conf, now),
            )
            row = db.execute("SELECT * FROM advice WHERE id=?", (advice_id,)).fetchone()
            res = dict(row)
            res["advice_id"] = advice_id
            return _conceal_tokens(res)

    def summarize(
        self,
        board_id: Union[str, Dict[str, Any]],
        expected_version: int,
    ) -> Dict[str, Any]:
        """Require all current-revision evidence, at least two distinct advisor IDs and one chair record.

        Returns deterministic ordered summary plus requires_root_review=true.
        Majority or model agreement must never constitute acceptance.
        """
        bid = _extract_board_id(board_id)
        exp_ver = _validate_expected_version(expected_version, allow_none=False)

        with self.store.connect() as db:
            board = db.execute("SELECT * FROM boards WHERE id=? OR key=?", (bid, bid)).fetchone()
            if not board:
                raise ValueError(f"board not found: {bid!r}")
            if board["version"] != exp_ver:
                raise ValueError(
                    f"optimistic conflict: version mismatch, expected {exp_ver}, got {board['version']}"
                )

            current_revision = board["revision"]
            rows = db.execute(
                """SELECT * FROM advice WHERE board_id=? AND revision=? ORDER BY advisor_id ASC, id ASC""",
                (board["id"], current_revision),
            ).fetchall()

            current_records = [dict(r) for r in rows]

            distinct_advisors = sorted({r["advisor_id"] for r in current_records})
            if len(distinct_advisors) < 2:
                raise ValueError(
                    f"two-distinct-advisor minimum not met: found {len(distinct_advisors)} distinct advisor(s)"
                )

            chair_records = [r for r in current_records if r["advisor_kind"] == "chair"]
            if not chair_records:
                raise ValueError("chair record missing: at least one chair advice record is required")

            ordered_records = sorted(current_records, key=lambda r: (r["advisor_id"], r["id"]))

            summary = {
                "board_id": board["id"],
                "key": board["key"],
                "task_hash": board["task_hash"],
                "chair_id": board["chair_id"],
                "revision": current_revision,
                "version": board["version"],
                "state": board["state"],
                "requires_root_review": True,
                "distinct_advisors": distinct_advisors,
                "advisor_count": len(distinct_advisors),
                "record_count": len(ordered_records),
                "records": ordered_records,
            }
            return _conceal_tokens(summary)

    def revise(
        self,
        board_id: Union[str, Dict[str, Any]],
        chair_id: str,
        expected_version: int,
        task_hash: str,
    ) -> Dict[str, Any]:
        """Only the recorded chair may revise.

        Increments revision, invalidates current summary/advice set, and
        preserves older advice as history attached to its prior revision.
        Current summary must not incorporate stale-revision advice.
        """
        bid = _extract_board_id(board_id)
        cid = _validate_id(chair_id, "chair_id")
        exp_ver = _validate_expected_version(expected_version, allow_none=False)
        thash = _validate_plain_text(task_hash, "task_hash", max_bytes=256)

        now = time.time()
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            board = db.execute("SELECT * FROM boards WHERE id=? OR key=?", (bid, bid)).fetchone()
            if not board:
                raise ValueError(f"board not found: {bid!r}")

            if cid != board["chair_id"]:
                raise ValueError(
                    f"chair mismatch: only recorded chair {board['chair_id']!r} may revise, got {cid!r}"
                )

            if board["version"] != exp_ver:
                raise ValueError(
                    f"optimistic conflict: version mismatch, expected {exp_ver}, got {board['version']}"
                )

            new_revision = board["revision"] + 1
            new_version = board["version"] + 1

            changed = db.execute(
                """UPDATE boards
                   SET revision=?, version=?, task_hash=?, updated_at=?
                   WHERE id=? AND version=?""",
                (new_revision, new_version, thash, now, board["id"], exp_ver),
            ).rowcount

            if changed != 1:
                raise ValueError("optimistic conflict: concurrent modification detected during revision")

            updated = db.execute("SELECT * FROM boards WHERE id=?", (board["id"],)).fetchone()
            return _snapshot_board(updated)

    def get(self, board_id: Union[str, Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """Retrieve board state without exposing tokens."""
        bid = _extract_board_id(board_id)
        with self.store.connect() as db:
            row = db.execute("SELECT * FROM boards WHERE id=? OR key=?", (bid, bid)).fetchone()
            if not row:
                return None
            return _snapshot_board(row)

    def list(self) -> List[Dict[str, Any]]:
        """List all boards ordered deterministically by creation time and id."""
        with self.store.connect() as db:
            rows = db.execute("SELECT * FROM boards ORDER BY created_at ASC, id ASC").fetchall()
            return [_snapshot_board(r) for r in rows]

    def get_advice(
        self,
        board_id: Union[str, Dict[str, Any]],
        revision: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """Retrieve advice records (current or specific revision) without exposing tokens."""
        bid = _extract_board_id(board_id)
        with self.store.connect() as db:
            board = db.execute("SELECT * FROM boards WHERE id=? OR key=?", (bid, bid)).fetchone()
            if not board:
                raise ValueError(f"board not found: {bid!r}")
            if revision is not None:
                rows = db.execute(
                    "SELECT * FROM advice WHERE board_id=? AND revision=? ORDER BY advisor_id ASC, id ASC",
                    (board["id"], revision),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM advice WHERE board_id=? ORDER BY revision ASC, advisor_id ASC, id ASC",
                    (board["id"],),
                ).fetchall()
            return [_conceal_tokens(dict(r)) for r in rows]


# Prism's worker map is a separate evidence ledger, but re-exporting the
# read/write-free class here keeps the historical board import seam useful.
from worker_evidence import WorkerEvidence  # noqa: E402
