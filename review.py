"""Orchid approved reviewer authority module.

Documenting Same-User Filesystem Threat Boundary:
------------------------------------------------
1. Threat Model & UID Co-tenancy:
   In environments where workers and the reviewer service run under the same OS user
   (same UID), the operating system kernel does not enforce memory isolation or DAC
   (discretionary access control) boundaries between processes. If untrusted code
   executes with full user privileges, it could theoretically read or write files owned
   by that user, attach debuggers (ptrace), or access /proc/$PID/mem (on systems where
   permitted). The Store SQLite permissions (0o600) protect against *other* local users,
   not against co-tenant processes under the same UID.

2. Enforced Protections Against Malicious / Untrusted Worker File Manipulation:
   - Symlink Traversal & Escapes: All relative paths are verified from the canonical
     workspace root downward. Every path component (parents and target) is checked with
     os.lstat() to ensure no symlinks exist. Opening uses O_NOFOLLOW. The resolved path
     is strictly verified to remain within the workspace boundary.
   - Hardlinks: Rejection of any file with st_nlink > 1 prevents workers from hardlinking
     external files (e.g., /etc/passwd or sensitive files) into the workspace, or sharing
     inodes across files to mutate content out-of-band.
   - TOCTOU (Time-Of-Check to Time-Of-Use) Races: Files are hashed via bounded streaming
     chunks, verifying fstat() before and after reading (matching st_size, st_mtime_ns,
     st_ino, st_dev, and exact bytes read).
   - Double-Click & Stale Transitions: Transactions are guarded with BEGIN IMMEDIATE,
     verifying exact job state ('awaiting_review') and exact jobs.version. Any modification
     to bytes, checks, or version between capture and decide triggers an immediate reject.
   - Worker Token Isolation: Reviewer credentials must be a separate secret (>= 32 chars).
     Only its SHA-256 digest is retained in memory. Worker execution tokens from jobs are
     strictly rejected for reviewer operations. Tokens and file contents are never persisted.
"""

import hashlib
import hmac
import json
import os
from pathlib import Path
import stat
import subprocess
import time
import uuid

from board import Store

MAX_FILE_SIZE = 100 * 1024 * 1024  # 100 MB bounded streaming threshold
NATIVE_RESULT_MANIFEST = "__prism_native_result__"
MAX_NATIVE_OUTPUT = 64 * 1024


class ReviewAuthError(PermissionError, ValueError):
    """Raised when reviewer authorization fails or worker token is presented."""
    pass


def _validate_path_segment(p: str, workspace_path: Path) -> Path:
    if not isinstance(p, str) or not p.strip() or "\0" in p:
        raise ValueError(f"invalid path: {p!r}")
    if p.startswith("/") or p.startswith("\\") or os.path.isabs(p):
        raise ValueError(f"path must be relative: {p!r}")
    if p.endswith("/") or p.endswith("\\"):
        raise ValueError(f"path refers to directory: {p!r}")

    parts = Path(p).parts
    if not parts:
        raise ValueError("empty path")
    if any(part in ("..", ".") for part in parts):
        raise ValueError(f"path contains directory traversal elements: {p!r}")
    if any(part == ".git" for part in parts):
        raise ValueError(f"path contains .git component: {p!r}")

    ws_real = os.path.realpath(workspace_path)
    curr = workspace_path

    # Verify intermediate directories without following symlinks
    for part in parts[:-1]:
        curr = curr / part
        try:
            st = os.lstat(curr)
        except OSError as e:
            raise ValueError(f"path component does not exist: {part}") from e
        if stat.S_ISLNK(st.st_mode):
            raise ValueError(f"symlink detected in directory path: {part}")
        if not stat.S_ISDIR(st.st_mode):
            raise ValueError(f"intermediate component is not a directory: {part}")

    # Verify final target
    target = curr / parts[-1]
    try:
        st = os.lstat(target)
    except OSError as e:
        raise ValueError(f"target file does not exist: {p}") from e

    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f"file is a symlink: {p}")
    if stat.S_ISDIR(st.st_mode):
        raise ValueError(f"target is a directory, regular files only: {p}")
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"target is not a regular file: {p}")
    if st.st_nlink > 1:
        raise ValueError(f"target has multiple hard links: {p}")

    target_real = os.path.realpath(target)
    if not (target_real.startswith(ws_real + "/") or target_real == ws_real):
        raise ValueError(f"path escapes workspace: {p}")

    return target


def _hash_file_bounded(file_path: Path) -> str:
    # Anchor every directory by descriptor; O_NOFOLLOW on the leaf alone is insufficient.
    parent_fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in file_path.parts[1:-1]:
            next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
            os.close(parent_fd)
            parent_fd = next_fd
        fd = os.open(file_path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
    finally:
        os.close(parent_fd)
    try:
        st_before = os.fstat(fd)
        if not stat.S_ISREG(st_before.st_mode):
            raise ValueError(f"not a regular file: {file_path}")
        if st_before.st_nlink > 1:
            raise ValueError(f"hardlink detected: {file_path}")
        if st_before.st_size > MAX_FILE_SIZE:
            raise ValueError(f"file size exceeds limit: {st_before.st_size}")

        hasher = hashlib.sha256()
        total_read = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            hasher.update(chunk)
            total_read += len(chunk)
            if total_read > MAX_FILE_SIZE:
                raise ValueError("file read exceeded maximum size limit")

        st_after = os.fstat(fd)
        if (
            st_before.st_size != st_after.st_size
            or st_before.st_mtime_ns != st_after.st_mtime_ns
            or st_before.st_ino != st_after.st_ino
            or st_before.st_dev != st_after.st_dev
            or st_before.st_ctime_ns != st_after.st_ctime_ns
            or st_after.st_nlink != 1
            or total_read != st_before.st_size
        ):
            raise ValueError(f"file modified during read: {file_path}")

        return hasher.hexdigest()
    finally:
        os.close(fd)


def _validate_checks(checks: list) -> list[dict]:
    if not isinstance(checks, list) or not checks:
        raise ValueError("checks must be a non-empty list")
    validated = []
    for c in checks:
        if not isinstance(c, dict):
            raise ValueError("each check must be a dictionary")
        if set(c.keys()) != {"name", "passed", "evidence"}:
            raise ValueError("check dict must have exact keys: 'name', 'passed', 'evidence'")
        name = c["name"]
        passed = c["passed"]
        evidence = c["evidence"]
        if not isinstance(name, str) or not name.strip() or "\0" in name:
            raise ValueError("check 'name' must be a non-empty string")
        if type(passed) is not bool:
            raise ValueError("check 'passed' must be a boolean")
        if not isinstance(evidence, str) or not evidence.strip() or "\0" in evidence:
            raise ValueError("check 'evidence' must be a non-empty string")
        validated.append({"name": name, "passed": passed, "evidence": evidence})
    return validated


def _validate_paths(paths: list) -> list[str]:
    if not isinstance(paths, list) or not paths:
        raise ValueError("paths must be a non-empty list")
    seen = set()
    for p in paths:
        if not isinstance(p, str) or not p.strip():
            raise ValueError("each path must be a non-empty string")
        if p in seen:
            raise ValueError(f"duplicate path detected: {p!r}")
        seen.add(p)
    return paths


def _compute_fingerprint(job_id: str, version: int, manifest: dict[str, str], checks: list[dict]) -> str:
    sorted_manifest = sorted([[p, manifest[p]] for p in manifest])
    normalized_checks = [
        {"evidence": c["evidence"], "name": c["name"], "passed": c["passed"]}
        for c in checks
    ]
    payload = {
        "checks": normalized_checks,
        "job_id": job_id,
        "manifest": sorted_manifest,
        "version": version,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _git_check(workspace, checks):
    """Bind review to HEAD, index and all Git changes, including deletions."""
    checks = [dict(c) for c in checks if c['name'] != 'prism.git-state']
    head = subprocess.run(['git', '-C', str(workspace), 'rev-parse', 'HEAD'], capture_output=True, timeout=10)
    if head.returncode:
        return checks
    digest = hashlib.sha256(head.stdout)
    for args in (['status', '--porcelain=v1', '-z', '--untracked-files=all'],
                 ['diff', '--binary', 'HEAD'], ['diff', '--cached', '--binary']):
        value = subprocess.run(['git', '-C', str(workspace), *args], capture_output=True, timeout=15, check=True)
        digest.update(value.stdout)
        digest.update(b'\0')
    return checks + [{'name': 'prism.git-state', 'passed': True, 'evidence': digest.hexdigest()}]


class Reviews:
    def __init__(self, store: Store, reviewer_secret: str):
        if not isinstance(reviewer_secret, str) or len(reviewer_secret) < 32 or not reviewer_secret.strip():
            raise ValueError("reviewer_secret must be a non-empty string of at least 32 characters")
        self.store = store
        self._secret_digest = hashlib.sha256(reviewer_secret.encode("utf-8")).digest()


    def _authorize(self, token: str) -> None:
        if not isinstance(token, str) or not token:
            raise ReviewAuthError("invalid reviewer token")
        token_digest = hashlib.sha256(token.encode("utf-8")).digest()
        if not hmac.compare_digest(token_digest, self._secret_digest):
            raise ReviewAuthError("invalid reviewer token")

    def capture(self, job_id: str, reviewer_token: str, expected_version: int, paths: list[str], checks: list[dict]) -> dict:
        self._authorize(reviewer_token)
        if type(expected_version) is not int or expected_version < 0:
            raise ValueError('integer job version required')
        valid_paths = _validate_paths(paths)
        valid_checks = _validate_checks(checks)

        with self.store.connect() as db:
            job = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if not job:
                raise ValueError(f"job {job_id} not found")
            if reviewer_token == job["token"]:
                raise ReviewAuthError("worker execution token cannot be used as reviewer token")
            if job["state"] != "awaiting_review":
                raise ValueError(f"job state must be awaiting_review, got {job['state']!r}")
            if job["version"] != expected_version:
                raise ValueError(f"version mismatch: expected {expected_version}, got {job['version']}")

        ws = Path(job["workspace"])
        valid_checks = _git_check(ws, valid_checks)
        manifest = {}
        for p in valid_paths:
            target = _validate_path_segment(p, ws)
            manifest[p] = _hash_file_bounded(target)

        fingerprint = _compute_fingerprint(job_id, expected_version, manifest, valid_checks)
        return {
            "manifest": manifest,
            "checks": valid_checks,
            "fingerprint": fingerprint,
            "version": expected_version,
            "job_id": job_id,
        }

    def capture_native(self, job_id: str, reviewer_token: str, expected_version: int,
                       result_manifest: dict, checks: list[dict], *, output=None,
                       criteria=None) -> dict:
        """Capture a terminal native result without pretending files changed."""
        self._authorize(reviewer_token)
        if type(expected_version) is not int or expected_version < 0:
            raise ValueError('integer job version required')
        if not isinstance(result_manifest, dict):
            raise ValueError('native result manifest must be an object')
        required = {"command_id", "attempt_id", "result_hash"}
        if set(result_manifest) != required:
            raise ValueError('native result manifest fields are incomplete')
        if any(not isinstance(result_manifest[key], str) or not result_manifest[key].strip()
               or '\0' in result_manifest[key] for key in required):
            raise ValueError('native result manifest contains invalid identity')
        if len(result_manifest["result_hash"]) != 64 or any(c not in '0123456789abcdef' for c in result_manifest["result_hash"]):
            raise ValueError('native result hash is invalid')
        valid_checks = _validate_checks(checks)
        encoded_output = json.dumps(output, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
        if len(encoded_output.encode('utf-8')) > MAX_NATIVE_OUTPUT:
            raise ValueError('native output exceeds bounded review receipt')
        if not isinstance(criteria, list):
            raise ValueError('native criteria must be a list')
        with self.store.connect() as db:
            job = db.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone()
            if not job:
                raise ValueError(f'job {job_id} not found')
            if reviewer_token == job['token']:
                raise ReviewAuthError('worker execution token cannot be used as reviewer token')
            if job['state'] != 'awaiting_review':
                raise ValueError(f"job state must be awaiting_review, got {job['state']!r}")
            if job['version'] != expected_version:
                raise ValueError(f'version mismatch: expected {expected_version}, got {job["version"]}')
        manifest = {NATIVE_RESULT_MANIFEST: dict(result_manifest)}
        fingerprint = _compute_fingerprint(job_id, expected_version, manifest, valid_checks)
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            existing = db.execute(
                'SELECT id,decision FROM reviews WHERE job_id=? AND fingerprint=?',
                (job_id, fingerprint),
            ).fetchone()
            if existing is None:
                db.execute(
                    'INSERT INTO reviews (id,job_id,job_version,fingerprint,manifest,checks,decision,created_at) '
                    'VALUES(?,?,?,?,?,?,?,?)',
                    (str(uuid.uuid4()), job_id, expected_version, fingerprint,
                     json.dumps(manifest, sort_keys=True), json.dumps(valid_checks, sort_keys=True),
                     'pending', time.time()),
                )
        return {"manifest": manifest, "checks": valid_checks, "fingerprint": fingerprint,
                "version": expected_version, "job_id": job_id, "native": True,
                "output": output, "criteria": criteria}

    def decide_native(self, job_id: str, reviewer_token: str, expected_version: int,
                      manifest: dict, checks: list[dict], fingerprint: str,
                      decision: str, *, current_manifest: dict | None = None) -> dict:
        if decision not in ('accepted', 'rejected'):
            raise ValueError(f"decision must be 'accepted' or 'rejected', got {decision!r}")
        self._authorize(reviewer_token)
        if type(expected_version) is not int or expected_version < 0:
            raise ValueError('integer job version required')
        if not isinstance(manifest, dict) or set(manifest) != {NATIVE_RESULT_MANIFEST}:
            raise ValueError('native result manifest required')
        valid_checks = _validate_checks(checks)
        if decision == 'accepted' and not all(check['passed'] is True for check in valid_checks):
            raise ValueError('all checks must be passed for accepted decision')
        if current_manifest is not None and current_manifest != manifest:
            raise ValueError('native result changed since capture')
        expected = _compute_fingerprint(job_id, expected_version, manifest, valid_checks)
        if expected != fingerprint:
            raise ValueError('native result fingerprint mismatch')
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            job = db.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone()
            if not job:
                raise ValueError(f'job {job_id} not found')
            if reviewer_token == job['token']:
                raise ReviewAuthError('worker execution token cannot be accepted as reviewer token')
            if job['state'] != 'awaiting_review':
                raise ValueError(f"job state must be awaiting_review, got {job['state']!r}")
            if job['version'] != expected_version:
                raise ValueError(f'version mismatch: expected {expected_version}, got {job["version"]}')
            capture = db.execute(
                'SELECT id,manifest,checks,decision FROM reviews WHERE job_id=? AND fingerprint=? LIMIT 1',
                (job_id, fingerprint),
            ).fetchone()
            if capture is None or capture['decision'] != 'pending':
                raise ValueError('native review capture was not found')
            if json.loads(capture['manifest']) != manifest or json.loads(capture['checks']) != valid_checks:
                raise ValueError('native review capture changed')
            review_id = capture['id']
            now = time.time()
            db.execute('UPDATE reviews SET decision=? WHERE id=?', (decision, review_id))
            db.execute('UPDATE jobs SET state=?,version=version+1,updated_at=? WHERE id=?',
                       (decision, now, job_id))
            Store.event(db, job_id, decision)
        return {"id": review_id, "job_id": job_id, "fingerprint": fingerprint,
                "manifest": manifest, "checks": valid_checks, "decision": decision,
                "created_at": now, "version": expected_version + 1, "native": True}

    def decide(
        self,
        job_id: str,
        reviewer_token: str,
        expected_version: int,
        paths: list[str],
        checks: list[dict],
        fingerprint: str,
        decision: str,
    ) -> dict:
        if decision not in ("accepted", "rejected"):
            raise ValueError(f"decision must be 'accepted' or 'rejected', got {decision!r}")
        self._authorize(reviewer_token)
        if type(expected_version) is not int or expected_version < 0:
            raise ValueError('integer job version required')
        valid_paths = _validate_paths(paths)
        valid_checks = _validate_checks(checks)

        if decision == "accepted":
            if not all(c["passed"] is True for c in valid_checks):
                raise ValueError("all checks must be passed for accepted decision")

        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            job = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if not job:
                raise ValueError(f"job {job_id} not found")
            if reviewer_token == job["token"]:
                raise ReviewAuthError("worker execution token cannot be accepted as reviewer token")
            if job["state"] != "awaiting_review":
                raise ValueError(f"job state must be awaiting_review, got {job['state']!r}")
            if job["version"] != expected_version:
                raise ValueError(f"version mismatch: expected {expected_version}, got {job['version']}")

            ws = Path(job["workspace"])
            valid_checks = _git_check(ws, valid_checks)
            current_manifest = {}
            for p in valid_paths:
                target = _validate_path_segment(p, ws)
                current_manifest[p] = _hash_file_bounded(target)

            current_fingerprint = _compute_fingerprint(job_id, expected_version, current_manifest, valid_checks)
            if current_fingerprint != fingerprint:
                raise ValueError("fingerprint mismatch: workspace content or checks modified since capture")

            review_id = str(uuid.uuid4())
            now = time.time()
            db.execute(
                """INSERT INTO reviews (id, job_id, job_version, fingerprint, manifest, checks, decision, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (review_id, job_id, expected_version, fingerprint, json.dumps(current_manifest), json.dumps(valid_checks), decision, now),
            )
            db.execute(
                "UPDATE jobs SET state=?, version=version+1, updated_at=? WHERE id=?",
                (decision, now, job_id),
            )
            Store.event(db, job_id, decision)

        return {
            "id": review_id,
            "job_id": job_id,
            "fingerprint": fingerprint,
            "manifest": current_manifest,
            "checks": valid_checks,
            "decision": decision,
            "created_at": now,
            "version": expected_version + 1,
        }

    def review_status(self, job_id: str) -> dict | None:
        if not isinstance(job_id, str) or not job_id.strip():
            raise ValueError("job_id must be a non-empty string")

        with self.store.connect() as db:
            review = db.execute(
                "SELECT * FROM reviews WHERE job_id=? ORDER BY created_at DESC, id DESC LIMIT 1",
                (job_id,),
            ).fetchone()
            if not review:
                return None
            job = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()

        manifest = json.loads(review["manifest"])
        checks = json.loads(review["checks"])
        decision = review["decision"]
        fingerprint = review["fingerprint"]
        created_at = review["created_at"]

        valid = True
        if (not job or job['version'] != review['job_version'] + 1 or
                job['state'] != decision or not Path(job["workspace"]).is_dir()):
            valid = False
        elif NATIVE_RESULT_MANIFEST in manifest:
            # Native-result reviews are bound to the persisted terminal
            # command/attempt manifest; there is no filesystem path to hash.
            native = manifest[NATIVE_RESULT_MANIFEST]
            valid = isinstance(native, dict) and set(native) == {"command_id", "attempt_id", "result_hash"}
        else:
            ws = Path(job["workspace"])
            try:
                if any(c['name'] == 'prism.git-state' for c in checks) and _git_check(ws, checks) != checks:
                    valid = False
                for p, expected_hash in manifest.items():
                    target = _validate_path_segment(p, ws)
                    h = _hash_file_bounded(target)
                    if h != expected_hash:
                        valid = False
                        break
            except Exception:
                valid = False

        return {
            "valid": valid,
            "decision": decision,
            "fingerprint": fingerprint,
            "job_id": job_id,
            "created_at": created_at,
            "manifest": manifest,
            "checks": checks,
        }

    def retry(
        self,
        job_id: str,
        reviewer_token: str,
        expected_version: int,
        max_attempts: int = 3,
    ) -> dict:
        self._authorize(reviewer_token)
        if not isinstance(job_id, str) or not job_id.strip() or "\0" in job_id:
            raise ValueError("job_id must be a non-empty string")
        if type(expected_version) is not int or expected_version < 0:
            raise ValueError("integer job version required")
        if type(max_attempts) is not int or max_attempts < 1 or max_attempts > 10:
            raise ValueError("max_attempts must be an integer between 1 and 10")

        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            job = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if not job:
                raise ValueError(f"job {job_id} not found")
            if job["token"] and reviewer_token == job["token"]:
                raise ReviewAuthError("worker execution token cannot be accepted as reviewer token")
            if job["version"] != expected_version:
                raise ValueError(f"version mismatch: expected {expected_version}, got {job['version']}")
            if job["state"] not in ("failed", "cancelled", "rejected"):
                raise ValueError(f"cannot retry job in state {job['state']!r}; must be failed, cancelled, or rejected")

            attempts = db.execute(
                "SELECT * FROM attempts WHERE job_id=? ORDER BY created_at ASC, id ASC",
                (job_id,),
            ).fetchall()
            if not attempts:
                raise ValueError(f"job {job_id} has no existing attempts; cannot retry without attempt evidence")

            if len(attempts) >= max_attempts:
                raise ValueError(f"job {job_id} has reached maximum attempts ({len(attempts)} >= {max_attempts})")

            if not job["token"]:
                raise ValueError("job has no owner token")

            current_attempt = None
            for att in attempts:
                if att["owner_token"] == job["token"]:
                    current_attempt = att
                    break

            if not current_attempt:
                raise ValueError("current attempt matching job token not found")

            for att in attempts:
                if att["state"] not in ("failed", "cancelled", "awaiting_review"):
                    raise ValueError(f"attempt {att['id']} is in non-terminal state {att['state']!r}")
                if att["state"] == "awaiting_review":
                    rejected_review = db.execute(
                        "SELECT 1 FROM reviews WHERE job_id=? AND decision='rejected' LIMIT 1",
                        (job_id,),
                    ).fetchone()
                    if not rejected_review:
                        raise ValueError("attempt in awaiting_review state requires reviewer rejection decision")

            if current_attempt["state"] == "awaiting_review" and job["state"] != "rejected":
                raise ValueError("awaiting_review attempt only allowed when job is rejected")

            if job["state"] == "rejected":
                rejected_review = db.execute(
                    "SELECT 1 FROM reviews WHERE job_id=? AND decision='rejected' LIMIT 1",
                    (job_id,),
                ).fetchone()
                if not rejected_review:
                    raise ValueError("job rejected state requires recorded reviewer rejection decision")

            # v1's native_runs row is only the current binding.  v2 keeps the
            # complete native handle/session history in attempts/native_sessions;
            # clear only the legacy current binding and release any exact
            # terminal session lease.  Unknown/non-terminal attempts are
            # rejected above and retain their lease for reconciliation.
            now = time.time()
            db.execute("DELETE FROM native_runs WHERE job_id=?", (job_id,))
            if any(col[1] == 'active_attempt_id' for col in db.execute('PRAGMA table_info(native_sessions)').fetchall()):
                db.execute(
                    "UPDATE native_sessions SET active_attempt_id=NULL,updated_at=? "
                    "WHERE active_attempt_id IN (SELECT id FROM attempts WHERE job_id=? AND state IN ('failed','cancelled','awaiting_review','accepted','rejected'))",
                    (now, job_id),
                )
            db.execute(
                "UPDATE jobs SET state='queued', owner=NULL, token=NULL, version=version+1, updated_at=? WHERE id=?",
                (now, job_id),
            )
            Store.event(db, job_id, "retry_queued")

        return {
            "job_id": job_id,
            "state": "queued",
            "version": expected_version + 1,
        }
