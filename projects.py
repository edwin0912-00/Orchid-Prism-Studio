"""Orchid project setup and questionnaire planning foundation."""
import hashlib
import json
import os
from pathlib import Path
import posixpath
import re
import subprocess
import time
from typing import Any, Callable, Dict, List, Optional, Union

from migrations import PROJECT_PLANS_DDL
from board import Store

MAX_DECISIONS_BYTES = 64 * 1024  # 64 KiB bounded read cap
CONSERVATIVE_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
SECRET_KEYS = ("token", "secret", "password", "credential", "auth")


def _assert_json_primitives(obj: Any) -> None:
    """Validate that object consists strictly of JSON primitive structures."""
    if obj is None or type(obj) in (bool, int, float, str):
        return
    if type(obj) is list:
        for item in obj:
            _assert_json_primitives(item)
        return
    if type(obj) is dict:
        for k, v in obj.items():
            if type(k) is not str:
                raise ValueError("JSON dictionary keys must be strings")
            _assert_json_primitives(v)
        return
    raise ValueError(f"unsupported non-JSON primitive type: {type(obj).__name__}")


def _conceal_tokens(data: Any) -> Any:
    """Recursively ensure no secret or token fields are exposed."""
    if not isinstance(data, dict):
        return data
    cleaned = {}
    for k, v in data.items():
        if any(secret in k.lower() for secret in SECRET_KEYS):
            continue
        if isinstance(v, dict):
            cleaned[k] = _conceal_tokens(v)
        elif isinstance(v, list):
            cleaned[k] = [_conceal_tokens(x) if isinstance(x, dict) else x for x in v]
        else:
            cleaned[k] = v
    return cleaned


def _validate_workspace_path(workspace: Union[str, Path]) -> Path:
    """Validate canonical absolute existing directory without symlinks or non-canonical segments."""
    if not isinstance(workspace, (str, Path)):
        raise ValueError("workspace must be a str or Path")
    if isinstance(workspace, str):
        if not workspace.strip():
            raise ValueError("workspace cannot be empty or whitespace")
        if "\0" in workspace:
            raise ValueError("workspace path cannot contain NUL")
        if workspace != "/" and (workspace.endswith("/") or workspace.endswith("\\")):
            raise ValueError(f"workspace path must be canonical without trailing slash: {workspace!r}")
        if os.path.normpath(workspace) != workspace:
            raise ValueError(f"workspace path is not normalized: {workspace!r}")

    ws = Path(workspace)
    if not ws.is_absolute():
        raise ValueError(f"workspace path must be absolute: {workspace!r}")
    if not ws.exists():
        raise ValueError(f"workspace directory does not exist: {workspace!r}")
    if not ws.is_dir():
        raise ValueError(f"workspace must be a directory: {workspace!r}")
    if ws.is_symlink():
        raise ValueError(f"workspace cannot be a symlink: {workspace!r}")

    try:
        resolved = ws.resolve()
    except Exception as e:
        raise ValueError(f"failed to resolve workspace path: {e}") from e

    if resolved != ws:
        raise ValueError(f"workspace path is not canonical: {workspace!r} resolves to {resolved!r}")
    if os.path.realpath(str(ws)) != str(ws):
        raise ValueError(f"workspace path is not canonical: {workspace!r}")

    return ws


def _validate_streams_and_paths(streams: List[Dict[str, Any]]) -> None:
    """Validate streams, conservative IDs, relative paths, and reject overlapping ownership."""
    if not isinstance(streams, list):
        raise ValueError("streams must be a list")

    seen_ids = set()
    claimed_paths: List[tuple[str, str]] = []  # (stream_id, norm_path)

    for s in streams:
        if not isinstance(s, dict):
            raise ValueError("each stream must be a dictionary")
        if set(s.keys()) != {"id", "responsibility", "paths"}:
            raise ValueError("each stream record must contain exactly 'id', 'responsibility', 'paths'")

        sid = s["id"]
        if not isinstance(sid, str) or not CONSERVATIVE_ID_RE.match(sid):
            raise ValueError(f"stream id must be conservative (alphanumeric, underscores, hyphens): {sid!r}")
        if sid in seen_ids:
            raise ValueError(f"duplicate stream id detected: {sid!r}")
        seen_ids.add(sid)

        resp = s["responsibility"]
        if not isinstance(resp, str) or not resp.strip():
            raise ValueError(f"stream responsibility must be a non-empty string for stream {sid!r}")

        paths = s["paths"]
        if not isinstance(paths, list):
            raise ValueError(f"stream paths must be a list for stream {sid!r}")

        stream_norm_paths = []
        for p in paths:
            if not isinstance(p, str) or not p.strip() or "\0" in p:
                raise ValueError(f"invalid path in stream {sid!r}: {p!r}")
            if os.path.isabs(p) or p.startswith("/") or p.startswith("\\"):
                raise ValueError(f"stream path must be relative: {p!r}")

            norm = posixpath.normpath(p.replace("\\", "/"))
            parts = [part for part in norm.split("/") if part]
            if not parts or any(part in ("..", ".") for part in parts) or norm.startswith("../") or norm == "..":
                raise ValueError(f"unsafe directory traversal in path: {p!r}")
            if any(part == ".git" for part in parts) or norm == ".git" or norm.startswith(".git/"):
                raise ValueError(f"path cannot access .git: {p!r}")

            raw_parts = [part for part in p.replace("\\", "/").split("/") if part]
            if any(part in ("..", ".", ".git") for part in raw_parts):
                raise ValueError(f"path contains forbidden traversal or .git component: {p!r}")

            stream_norm_paths.append(norm)

        # Check overlapping within this stream and across prior streams
        for np in stream_norm_paths:
            for other_sid, other_np in claimed_paths:
                if np == other_np:
                    raise ValueError(f"overlapping path ownership: {np!r} claimed by {other_sid!r} and {sid!r}")
                if np.startswith(other_np + "/"):
                    raise ValueError(f"overlapping parent/child ownership: {np!r} is inside {other_np!r} (stream {other_sid!r})")
                if other_np.startswith(np + "/"):
                    raise ValueError(f"overlapping parent/child ownership: {other_np!r} (stream {other_sid!r}) is inside {np!r}")
            claimed_paths.append((sid, np))


def _validate_routes(routes: Dict[str, Any], stream_ids: set[str]) -> None:
    """Validate route entries for each stream without making authenticity claims."""
    if not isinstance(routes, dict):
        raise ValueError("routes must be a dictionary")
    if set(routes.keys()) != stream_ids:
        raise ValueError(f"routes must map each stream id exactly: expected {stream_ids}, got {set(routes.keys())}")

    for sid, entry in routes.items():
        if not isinstance(entry, dict):
            raise ValueError(f"route entry for stream {sid!r} must be a dictionary")
        if set(entry.keys()) != {"provider", "model", "effort"}:
            raise ValueError(f"route entry for stream {sid!r} must contain exactly 'provider', 'model', 'effort'")

        provider = entry["provider"]
        model = entry["model"]
        effort = entry["effort"]

        if not isinstance(provider, str) or not provider.strip() or "\0" in provider:
            raise ValueError(f"invalid provider in route for stream {sid!r}: {provider!r}")
        if not isinstance(model, str) or not model.strip() or "\0" in model:
            raise ValueError(f"invalid model in route for stream {sid!r}: {model!r}")
        if (isinstance(effort, bool) or not isinstance(effort, (str, int, float)) or
                (isinstance(effort, str) and (not effort.strip() or "\0" in effort))):
            raise ValueError(f"invalid effort in route for stream {sid!r}: {effort!r}")


class ProjectSetup:
    def __init__(self, store: Store, git_runner: Optional[Callable[..., Any]] = None):
        self.store = store
        self._git_runner = git_runner or subprocess.run
        self._init_db()

    def _init_db(self) -> None:
        with self.store.connect() as db:
            db.execute(PROJECT_PLANS_DDL)
    def inspect(self, workspace: Union[str, Path]) -> Dict[str, Any]:
        """Inspect a canonical absolute directory for Git status and bounded DECISIONS.md."""
        ws = _validate_workspace_path(workspace)

        # 1. Read decisions from workspace/DECISIONS.md safely, capped at 64 KiB
        decisions = None
        decisions_error = None
        decisions_capped = False
        decisions_path = ws / "DECISIONS.md"

        if decisions_path.exists():
            if decisions_path.is_symlink():
                decisions_error = "DECISIONS.md cannot be a symlink"
            elif not decisions_path.is_file():
                decisions_error = "DECISIONS.md is not a regular file"
            else:
                try:
                    with open(decisions_path, "rb") as f:
                        raw = f.read(MAX_DECISIONS_BYTES + 1)
                    if len(raw) > MAX_DECISIONS_BYTES:
                        raw = raw[:MAX_DECISIONS_BYTES]
                        decisions_capped = True
                    decisions = raw.decode("utf-8")
                except UnicodeDecodeError as e:
                    decisions = None
                    decisions_error = f"decoding error: {e}"
                except (OSError, PermissionError) as e:
                    decisions = None
                    decisions_error = f"read error: {e}"

        # 2. Safe argument-vector git status
        cmd = ["git", "--no-optional-locks", "-C", str(ws), "status", "--porcelain"]
        env = {**os.environ, "GIT_CEILING_DIRECTORIES": str(ws.parent)}

        try:
            proc = self._git_runner(
                cmd,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
                env=env,
            )
        except subprocess.TimeoutExpired:
            return {
                "workspace": str(ws),
                "git_status": "error",
                "git_state": "error",
                "is_git": None,
                "dirty": None,
                "is_dirty": False,
                "git_error": "git status timed out after 10s",
                "decisions": decisions,
                "decisions_error": decisions_error,
                "decisions_capped": decisions_capped,
            }
        except FileNotFoundError:
            return {
                "workspace": str(ws),
                "git_status": "error",
                "git_state": "error",
                "is_git": None,
                "dirty": None,
                "is_dirty": False,
                "git_error": "git executable not found",
                "decisions": decisions,
                "decisions_error": decisions_error,
                "decisions_capped": decisions_capped,
            }
        except (subprocess.SubprocessError, OSError) as e:
            return {
                "workspace": str(ws),
                "git_status": "error",
                "git_state": "error",
                "is_git": None,
                "dirty": None,
                "is_dirty": False,
                "git_error": f"git execution error: {e}",
                "decisions": decisions,
                "decisions_error": decisions_error,
                "decisions_capped": decisions_capped,
            }

        if not (ws / ".git").exists() or proc.returncode == 128 or "not a git repository" in (proc.stderr or "").lower():
            git_status = "non_git"
            is_git = False
            dirty = None
            is_dirty = False
            git_error = None
        elif proc.returncode != 0:
            git_status = "error"
            is_git = None
            dirty = None
            is_dirty = False
            git_error = proc.stderr.strip() or f"git command failed with code {proc.returncode}"
        else:
            is_git = True
            is_dirty = bool(proc.stdout.strip())
            dirty = is_dirty
            git_status = "dirty" if is_dirty else "clean"
            git_error = None

        return {
            "workspace": str(ws),
            "git_status": git_status,
            "git_state": git_status,
            "is_git": is_git,
            "dirty": dirty,
            "is_dirty": is_dirty,
            "git_error": git_error,
            "decisions": decisions,
            "decisions_error": decisions_error,
            "decisions_capped": decisions_capped,
        }

    def configure(
        self,
        key: str,
        workspace: Union[str, Path],
        split: bool,
        streams: List[Dict[str, Any]],
        routes: Dict[str, Any],
        integration: str,
        expected_version: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Configure and persist an idempotent immutable project plan."""
        # 1. Validate JSON primitives
        _assert_json_primitives(key)
        _assert_json_primitives(split)
        _assert_json_primitives(streams)
        _assert_json_primitives(routes)
        _assert_json_primitives(integration)
        if expected_version is not None:
            _assert_json_primitives(expected_version)

        # 2. Key validation
        if not isinstance(key, str) or not key.strip() or "\0" in key:
            raise ValueError(f"invalid key: {key!r}")

        # 3. Workspace validation and inspection
        ws = _validate_workspace_path(workspace)
        insp = self.inspect(ws)
        workspace_dirty = (insp["dirty"] is True)

        # 4. Split validation
        if type(split) is not bool:
            raise ValueError(f"split must be a bool, got {type(split).__name__}")

        # 5. Streams validation
        _validate_streams_and_paths(streams)
        stream_ids = {s["id"] for s in streams}

        # 6. Routes validation
        _validate_routes(routes, stream_ids)

        # 7. Integration validation
        if integration not in ("review_then_apply", "manual"):
            raise ValueError(f"integration must be 'review_then_apply' or 'manual', got {integration!r}")

        # 8. Expected version validation
        if expected_version is not None:
            if type(expected_version) is not int or expected_version < 1:
                raise ValueError(f"expected_version must be a positive integer, got {expected_version!r}")

        # 9. Compute canonical content fingerprint
        canonical_content = {
            "integration": integration,
            "routes": routes,
            "split": split,
            "streams": streams,
            "workspace": str(ws),
        }
        canonical_json = json.dumps(canonical_content, sort_keys=True, separators=(",", ":"))
        fingerprint = hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()

        # 10. Persist or replay with BEGIN IMMEDIATE
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT * FROM project_plans WHERE key=?", (key,)).fetchone()
            if old:
                if expected_version is not None and old["version"] != expected_version:
                    raise ValueError(f"optimistic version conflict: expected {expected_version}, got {old['version']}")
                if old["fingerprint"] != fingerprint:
                    raise ValueError(f"plan key {key!r} already belongs to different configuration content")
                plan = json.loads(old["plan_json"])
                return _conceal_tokens(plan)

            if expected_version is not None and expected_version != 1:
                raise ValueError(f"optimistic version conflict: new record has version 1, expected {expected_version}")

            now = time.time()
            plan = {
                "key": key,
                "workspace": str(ws),
                "workspace_dirty": workspace_dirty,
                "split": split,
                "streams": streams,
                "routes": routes,
                "integration": integration,
                "state": "planned",
                "version": 1,
                "created_at": now,
                "updated_at": now,
                "provision_plan": {
                    "status": "manual_approval_required",
                    "manual_approval_required": True,
                    "message": "Manual approval is required before any native session or Git worktree creation.",
                },
            }
            db.execute(
                "INSERT INTO project_plans (key, fingerprint, plan_json, version, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                (key, fingerprint, json.dumps(plan, sort_keys=True), 1, now, now),
            )
            return _conceal_tokens(plan)

    def get(self, key: str) -> Optional[Dict[str, Any]]:
        """Retrieve a project plan by key, concealing tokens."""
        if not isinstance(key, str) or not key.strip() or "\0" in key:
            raise ValueError(f"invalid key: {key!r}")
        with self.store.connect() as db:
            row = db.execute("SELECT plan_json FROM project_plans WHERE key=?", (key,)).fetchone()
            if not row:
                return None
            return _conceal_tokens(json.loads(row["plan_json"]))

    def list(self) -> List[Dict[str, Any]]:
        """List all project plans ordered by creation time, concealing tokens."""
        with self.store.connect() as db:
            rows = db.execute("SELECT plan_json FROM project_plans ORDER BY created_at ASC, key ASC").fetchall()
            return [_conceal_tokens(json.loads(r["plan_json"])) for r in rows]


def validate_project_name(name: Any) -> str:
    """Validate the small public project label used by Prism snapshots."""
    if type(name) is not str or not name.strip() or len(name) > 200 or "\0" in name:
        raise ValueError("project name must be a non-empty string of at most 200 characters")
    return name.strip()


def canonical_workspace(workspace: Union[str, Path]) -> Path:
    """Return a canonical, existing workspace for project/repository binding."""
    return _validate_workspace_path(workspace)


def project_key_for_workspace(workspace: Union[str, Path]) -> str:
    """Derive a stable local key from a canonical workspace path.

    The UUID stored in ``prism_projects.id`` is the public identity.  This key
    only makes repeated attach/import requests converge on one row.
    """
    ws = canonical_workspace(workspace)
    return "workspace-" + hashlib.sha256(str(ws).encode("utf-8")).hexdigest()[:48]


__all__ = [
    "ProjectSetup", "MAX_DECISIONS_BYTES", "canonical_workspace",
    "project_key_for_workspace", "validate_project_name",
]
