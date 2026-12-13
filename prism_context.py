"""Durable, source-linked Prism context.

Context is intentionally small: the project row stores the authoritative
summary and ``prism_context_sources`` stores references and hashes.  Original
logs and conversations stay where they are; a handoff packet carries their
references, never an unbounded transcript or an execution credential.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import time
import uuid
from typing import Any, Iterable, Mapping

from handoff import _canonical_json, _validate_context
from projects import canonical_workspace


MAX_SOURCE_BYTES = 8 * 1024 * 1024
CONTEXT_KEYS = ("goal", "plan", "decisions", "code_refs", "sources", "blockers")
SOURCE_KINDS = frozenset({"document", "conversation", "decision", "result"})


def _credential_path(path: Path) -> bool:
    """Reject obvious credential stores by path, before any file read."""
    name = path.name.casefold()
    if name == ".env" or name.startswith(".env."):
        return True
    if name in {"credentials", "credentials.json", "credential.json", "secrets", "secrets.json",
                "auth.json", "id_rsa", "id_ed25519", "private.key", "private.pem"}:
        return True
    return path.suffix.casefold() in {".pem", ".key", ".p12", ".pfx"}


def _safe_text(value: Any, name: str, maximum: int = 4096) -> str:
    if type(value) is not str or not value.strip() or len(value) > maximum or "\0" in value:
        raise ValueError(f"{name} must be a non-empty bounded string")
    return value.strip()


def _json(value: Any, name: str) -> Any:
    try:
        encoded = json.dumps(value, sort_keys=True, separators=(",", ":"),
                             ensure_ascii=False, allow_nan=False)
        return json.loads(encoded)
    except (TypeError, ValueError) as error:
        raise ValueError(f"invalid {name}") from error


def _public_handle(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    fields = ("runtime", "route_id", "model", "effort", "requested_model", "observed_model",
              "native_session_id", "thread_id", "turn_id", "run_id", "execution_id")
    return {key: value[key] for key in fields if key in value}


def _sha256_file(path: Path) -> tuple[str, int, os.stat_result]:
    """Hash one regular file while checking it did not change underneath us."""
    try:
        before = os.lstat(path)
    except OSError as error:
        raise ValueError(f"source is unavailable: {path}") from error
    if not stat.S_ISREG(before.st_mode) or stat.S_ISLNK(before.st_mode):
        raise ValueError("source must be a regular non-symlink file")
    if before.st_nlink != 1:
        raise ValueError("hard-linked source is not accepted")
    if before.st_size > MAX_SOURCE_BYTES:
        raise ValueError("source exceeds bounded read limit")

    digest = hashlib.sha256()
    total = 0
    try:
        with open(path, "rb", buffering=0) as stream:
            while True:
                chunk = stream.read(64 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_SOURCE_BYTES:
                    raise ValueError("source exceeds bounded read limit")
                digest.update(chunk)
            after = os.fstat(stream.fileno())
    except OSError as error:
        raise ValueError(f"source could not be read: {path}") from error
    if (before.st_size != after.st_size or before.st_mtime_ns != after.st_mtime_ns
            or before.st_ino != after.st_ino or before.st_dev != after.st_dev
            or before.st_ctime_ns != after.st_ctime_ns or after.st_nlink != 1
            or total != before.st_size):
        raise ValueError("source changed during read")
    return digest.hexdigest(), total, before


def _path_inside(path: Path, roots: Iterable[Path]) -> bool:
    for root in roots:
        try:
            path.relative_to(root)
            return True
        except ValueError:
            continue
    return False


def _safe_source_path(raw: Any, roots: Iterable[Path]) -> tuple[Path, str]:
    value = _safe_text(raw, "source path", 4096)
    candidate = Path(value)
    if not candidate.is_absolute():
        candidate = roots[0] / candidate
    if any(part in {"", ".", "..", ".git"} for part in candidate.parts):
        raise ValueError("source path contains unsafe components")
    # Inspect the user-supplied spelling before resolve(); otherwise an
    # in-root symlink would disappear into its target and look safe.
    current = candidate
    existing = []
    while current != current.parent:
        existing.append(current)
        current = current.parent
    for part in reversed(existing):
        try:
            if stat.S_ISLNK(os.lstat(part).st_mode):
                raise ValueError("source path cannot traverse symlinks")
        except FileNotFoundError:
            break
    try:
        resolved = candidate.resolve(strict=False)
    except OSError as error:
        raise ValueError("source path could not be resolved") from error
    if _credential_path(resolved):
        raise ValueError("credential-bearing source path is not importable")
    if not _path_inside(resolved, roots):
        # A missing external history reference is retained as unavailable
        # provenance, but it is never read if that path later appears.
        if not candidate.exists():
            return resolved, str(resolved)
        raise ValueError("source path escapes the project source roots")
    # Check every component with lstat so a later read cannot silently follow
    # a symlink inserted between the workspace and the source.
    for parent in (resolved, *resolved.parents):
        if not _path_inside(parent, roots):
            break
        try:
            if stat.S_ISLNK(os.lstat(parent).st_mode):
                raise ValueError("source path cannot traverse symlinks")
        except FileNotFoundError:
            break
    try:
        relative = str(resolved.relative_to(roots[0]))
    except ValueError:
        relative = str(resolved)
    return resolved, relative


def _now() -> float:
    return time.time()


class ContextStore:
    """Read/write the project context and source references over Store v2."""

    def __init__(self, store, *, source_roots: Iterable[str | Path] = (), clock=_now):
        if not hasattr(store, "connect"):
            raise TypeError("store must provide connect()")
        self.store = store
        self.clock = clock
        roots = []
        for root in source_roots:
            roots.append(canonical_workspace(root))
        self.source_roots = tuple(dict.fromkeys(roots))

    @staticmethod
    def _default() -> dict[str, Any]:
        return {"goal": "", "plan": [], "decisions": [], "code_refs": [],
                "sources": [], "blockers": []}

    def _project(self, db, project_id: str):
        row = db.execute("SELECT * FROM prism_projects WHERE id=?", (project_id,)).fetchone()
        if row is None:
            raise ValueError("project not found")
        return row

    def _repository_roots(self, db, project_id: str) -> list[Path]:
        try:
            rows = db.execute(
                "SELECT workspace FROM prism_repositories WHERE project_id=?",
                (project_id,),
            ).fetchall()
        except Exception:
            return []
        roots = []
        for row in rows:
            try:
                roots.append(canonical_workspace(row["workspace"]))
            except ValueError:
                # A disconnected repository remains visible in state, but it
                # is not an import root until it is canonical and available.
                continue
        return roots

    def _summary(self, db, project_id: str) -> dict[str, Any]:
        row = self._project(db, project_id)
        try:
            policy = json.loads(row["policy_json"] or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            policy = {}
        context = policy.get("context") if isinstance(policy, dict) else None
        if not isinstance(context, dict):
            context = self._default()
        else:
            context = {**self._default(), **context}
        context["goal"] = row["goal"]
        return _validate_context(context)

    def _sources(self, db, project_id: str) -> list[dict[str, Any]]:
        rows = db.execute(
            "SELECT * FROM prism_context_sources WHERE project_id=? ORDER BY observed_at,id",
            (project_id,),
        ).fetchall()
        result = []
        for row in rows:
            item = {
                "id": row["id"], "kind": row["kind"], "location": row["location"],
                "availability": row["availability"], "sha256": row["sha256"],
                "revision": row["revision"], "observed_at": row["observed_at"],
            }
            try:
                summary = json.loads(row["summary_json"] or "{}")
            except (TypeError, ValueError, json.JSONDecodeError):
                summary = {}
            if isinstance(summary, dict):
                for key, value in summary.items():
                    if key in {"token", "secret", "password", "profile", "owner_daemon_id",
                               "process_start_identity", "executable", "socket", "socket_path"}:
                        continue
                    item[key] = _public_handle(value) if key == "native_handle" else value
            # A source hash is an observation, not proof that the file remains
            # unchanged.  Recheck available local sources and expose staleness.
            if (row["availability"] == "available" and row["location"]
                    and "://" not in str(row["location"])
                    and not str(row["location"]).startswith("handoff:")):
                path = Path(row["location"])
                if not path.is_absolute():
                    path = Path(self._project(db, project_id)["workspace"]) / path
                try:
                    roots = (Path(self._project(db, project_id)['workspace']),
                             *self._repository_roots(db, project_id), *self.source_roots)
                    path, _ = _safe_source_path(str(path), roots)
                    if not _path_inside(path, roots):
                        raise ValueError('source is outside the current project roots')
                    current, _, _ = _sha256_file(path)
                    if row["sha256"] and current != row["sha256"]:
                        item["availability"] = "stale"
                except ValueError:
                    item["availability"] = "missing"
            result.append(item)
        return result

    def get(self, project_id: str) -> dict[str, Any]:
        with self.store.connect() as db:
            context = self._summary(db, project_id)
            context["sources"] = self._sources(db, project_id)
            return _json(context, "context")

    def update(self, project_id: str, context: Mapping[str, Any], *, db=None) -> dict[str, Any]:
        if type(context) is not dict:
            raise ValueError("context must be a dictionary")
        checked = _validate_context(dict(context))
        checked["goal"] = _safe_text(checked["goal"], "goal", 65536) if checked["goal"] else ""

        def write(connection):
            row = self._project(connection, project_id)
            try:
                policy = json.loads(row["policy_json"] or "{}")
            except (TypeError, ValueError, json.JSONDecodeError):
                policy = {}
            if not isinstance(policy, dict):
                policy = {}
            policy["context"] = {k: checked[k] for k in CONTEXT_KEYS if k != "sources"}
            connection.execute(
                "UPDATE prism_projects SET goal=?, policy_json=? WHERE id=?",
                (checked["goal"], json.dumps(policy, sort_keys=True, separators=(",", ":")), project_id),
            )
            checked["sources"] = self._sources(connection, project_id)
            return _json(checked, "context")

        if db is not None:
            return write(db)
        with self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            return write(connection)

    def attach(self, project_id: str, path: Any, kind: Any, *, db=None) -> dict[str, Any]:
        if kind not in SOURCE_KINDS:
            raise ValueError("unsupported source kind")
        roots = self.source_roots

        def write(connection):
            project = self._project(connection, project_id)
            project_root = canonical_workspace(project["workspace"])
            roots_local = tuple(dict.fromkeys((project_root, *self._repository_roots(connection, project_id), *roots)))
            resolved, location = _safe_source_path(path, roots_local)
            source_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"prism:{project_id}:{kind}:{location}"))
            now = float(self.clock())
            available = resolved.is_file() and not resolved.is_symlink()
            digest = revision = None
            summary: dict[str, Any] = {"original_location": str(resolved)}
            if available:
                digest, size, st = _sha256_file(resolved)
                revision = f"{st.st_mtime_ns}:{st.st_size}"
                summary.update({"size": size, "read_only": True})
                availability = "available"
            else:
                availability = "missing"
                summary["read_only"] = True
            encoded = json.dumps(summary, sort_keys=True, separators=(",", ":"))
            connection.execute(
                "INSERT INTO prism_context_sources "
                "(id,project_id,kind,location,native_handle_json,sha256,revision,availability,summary_json,observed_at) "
                "VALUES(?,?,?,?,NULL,?,?,?,?,?) "
                "ON CONFLICT(project_id,kind,location) DO UPDATE SET "
                "sha256=excluded.sha256,revision=excluded.revision,availability=excluded.availability,"
                "summary_json=excluded.summary_json,observed_at=excluded.observed_at",
                (source_id, project_id, kind, location, digest, revision, availability, encoded, now),
            )
            row = connection.execute(
                "SELECT * FROM prism_context_sources WHERE project_id=? AND kind=? AND location=?",
                (project_id, kind, location),
            ).fetchone()
            item = {
                "id": row["id"], "kind": row["kind"], "location": row["location"],
                "availability": row["availability"], "sha256": row["sha256"],
                "revision": row["revision"], "observed_at": row["observed_at"],
                **summary,
            }
            return _json(item, "source")

        if db is not None:
            return write(db)
        with self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            return write(connection)

    def validate_source(self, project_id: str, path: Any) -> tuple[Path, str]:
        """Validate an import path without reading or persisting it."""
        with self.store.connect() as db:
            project = self._project(db, project_id)
            roots = [canonical_workspace(project["workspace"])]
            roots.extend(self._repository_roots(db, project_id))
            roots.extend(self.source_roots)
        return _safe_source_path(path, tuple(dict.fromkeys(roots)))

    attach_source = attach
    import_source = attach

    def attach_sources(self, project_id: str, sources: Iterable[Mapping[str, Any] | str]) -> list[dict[str, Any]]:
        entries = sources if isinstance(sources, (list, tuple)) else [sources]
        result = []
        for entry in entries:
            if isinstance(entry, Mapping):
                result.append(self.attach(project_id, entry.get("path") or entry.get("location"),
                                          entry.get("kind", "document")))
            else:
                result.append(self.attach(project_id, entry, "document"))
        return result

    def sources(self, project_id: str) -> list[dict[str, Any]]:
        with self.store.connect() as db:
            return self._sources(db, project_id)

    def packet(self, project_id: str, *, goal=None, plan=None, decisions=None,
               code_refs=None, blockers=None) -> dict[str, Any]:
        context = self.get(project_id)
        context['sources'] = [s for s in context['sources'] if not str(s.get('location', '')).startswith('handoff:')]
        for name, value in (("goal", goal), ("plan", plan), ("decisions", decisions),
                            ("code_refs", code_refs), ("blockers", blockers)):
            if value is not None:
                context[name] = value
        context = _validate_context(context)
        encoded = _canonical_json(context)
        if len(encoded) > 1024 * 1024:
            raise ValueError("context packet exceeds 1 MiB")
        context["packet_hash"] = hashlib.sha256(encoded).hexdigest()
        return context

    def source_revision(self, project_id: str) -> str:
        """Return a deterministic source revision for readiness evidence."""
        with self.store.connect() as db:
            project = self._project(db, project_id)
            workspace = Path(project["workspace"])
        if not workspace.is_dir():
            return "unavailable"
        head = workspace / ".git" / "HEAD"
        if head.is_file() and not head.is_symlink():
            try:
                probe = subprocess.run(
                    ["git", "--no-optional-locks", "-C", str(workspace), "rev-parse", "HEAD"],
                    capture_output=True, text=True, timeout=10, check=False,
                )
                revision = (probe.stdout or "").strip()
                if probe.returncode == 0 and revision and "\n" not in revision:
                    return revision
            except (OSError, subprocess.SubprocessError):
                pass
            try:
                return hashlib.sha256(head.read_bytes()).hexdigest()
            except OSError:
                pass
        try:
            st = os.stat(workspace)
            return f"workspace:{st.st_mtime_ns}"
        except OSError:
            return "unavailable"

    get_context = get
    set_context = update
    snapshot = get
    build_packet = packet


ProjectContext = ContextStore
PrismContext = ContextStore

__all__ = ["ContextStore", "ProjectContext", "PrismContext", "MAX_SOURCE_BYTES"]
