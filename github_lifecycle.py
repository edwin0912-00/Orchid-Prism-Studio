"""Local Git and explicitly admitted GitHub delivery lifecycle.

The local repository is authoritative for worktree, branch and commit facts.
GitHub facts are optional, separately labelled evidence.  This module never
turns a local bare remote into proof of a GitHub repository and never performs
a remote write without both an allowlisted repository and durable admission.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from typing import Any, Callable, Mapping, Optional
import uuid

from prism_state import CommandLedger


class GitHubLifecycleError(ValueError):
    """A local or policy gate rejected a GitHub lifecycle operation."""

    def __init__(self, message: str, *, phase: str = "pre_effect"):
        super().__init__(message)
        if phase not in {"pre_effect", "post_effect"}:
            raise ValueError("invalid GitHub lifecycle error phase")
        self.phase = phase


_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_UNMERGED = {"AA", "AU", "DD", "DU", "UA", "UD", "UU"}
_SUCCESS = {"success", "successful", "passed", "pass", "completed", "neutral"}
_FAILURE = {"failure", "failed", "error", "cancelled", "canceled", "timed_out", "timed-out"}
_PENDING = {"queued", "pending", "in_progress", "in-progress", "requested", "waiting", "running"}
_DRAFT_ACTIONS = frozenset({"github.draft", "github.create_draft", "github.pr.create_draft"})
_COMMIT_ACTIONS = frozenset({"github.commit", "github.commit_task"})
_MERGE_ACTIONS = frozenset({"github.merge", "github.pr.merge"})
_RELEASE_ACTIONS = frozenset({"github.release", "github.create_release"})
_INITIALIZE_ACTIONS = frozenset({"repository.initialize", "github.initialize"})


def _safe_relative(value: Any, name: str = "path") -> str:
    if not isinstance(value, str) or not value or "\0" in value:
        raise GitHubLifecycleError(f"{name} must be a non-empty relative path")
    path = Path(value)
    if path.is_absolute() or value.startswith(("/", "\\")) or any(part in {"", ".", ".."} for part in path.parts):
        raise GitHubLifecycleError(f"{name} must be a normalized relative path")
    if ".git" in path.parts:
        raise GitHubLifecycleError(f"{name} cannot target .git")
    return path.as_posix()


def _safe_ref(value: Any, name: str = "tag") -> str:
    if not isinstance(value, str) or not value or "\0" in value or len(value) > 256:
        raise GitHubLifecycleError(f"{name} must be a bounded Git ref")
    if value.startswith(("-", "/")) or value.endswith((".", "/")) or ".." in value or "//" in value:
        raise GitHubLifecycleError(f"{name} is not a safe Git ref")
    if any(token in value for token in ("~", "^", ":", "?", "*", "[", "\\", "@{")):
        raise GitHubLifecycleError(f"{name} is not a safe Git ref")
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value):
        raise GitHubLifecycleError(f"{name} is not a safe Git ref")
    return value


def _canonical_dir(value: Any, name: str = "workspace") -> Path:
    if not isinstance(value, (str, Path)) or not str(value).strip():
        raise GitHubLifecycleError(f"{name} must be a non-empty path")
    raw = str(value)
    if "\0" in raw or not os.path.isabs(raw) or os.path.normpath(raw) != raw:
        raise GitHubLifecycleError(f"{name} must be an absolute canonical path")
    path = Path(raw)
    if not path.exists() or not path.is_dir() or path.is_symlink():
        raise GitHubLifecycleError(f"{name} must be an existing non-symlink directory")
    if hasattr(os, "getuid") and path.stat().st_uid != os.getuid():
        raise GitHubLifecycleError(f"{name} is not owned by the current user")
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current /= part
        if current.is_symlink():
            raise GitHubLifecycleError(f"{name} contains a symlink component: {current}")
    if path.resolve() != path:
        raise GitHubLifecycleError(f"{name} is not canonical: {raw!r}")
    return path


def _safe_id(value: Any, name: str) -> str:
    if isinstance(value, bool) or not isinstance(value, str) or not _ID_RE.fullmatch(value):
        raise GitHubLifecycleError(f"{name} must be a conservative identifier")
    if value in {".", ".."} or ".." in value:
        raise GitHubLifecycleError(f"{name} cannot contain traversal")
    return value


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _hash(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _output(result: Any) -> tuple[int, str, str]:
    if isinstance(result, Mapping):
        return int(result.get("returncode", result.get("exit_code", 0)) or 0), str(result.get("stdout", "") or ""), str(result.get("stderr", "") or "")
    return int(getattr(result, "returncode", 1)), str(getattr(result, "stdout", "") or ""), str(getattr(result, "stderr", "") or "")


def _json_value(value: Any, label: str) -> Any:
    if isinstance(value, (bytes, bytearray)):
        value = bytes(value).decode("utf-8")
    if isinstance(value, str):
        if len(value.encode("utf-8")) > 4 * 1024 * 1024:
            raise GitHubLifecycleError(f"{label} is too large")
        try:
            value = json.loads(value)
        except json.JSONDecodeError as error:
            raise GitHubLifecycleError(f"invalid {label} JSON: {error}") from error
    if not isinstance(value, (dict, list)):
        raise GitHubLifecycleError(f"{label} must be a JSON object or array")
    return value


def _remote_identity(url: Optional[str]) -> Optional[str]:
    if not url:
        return None
    value = url.strip()
    match = re.match(r"^(?:https?://|ssh://git@)github\.com[/:]([^/]+)/([^/#]+?)(?:\.git)?/?$", value, re.I)
    if not match:
        match = re.match(r"^git@github\.com:([^/]+)/([^/#]+?)(?:\.git)?/?$", value, re.I)
    if not match:
        return None
    return f"{match.group(1)}/{match.group(2)}"


def _status_lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if line]


def _status_is_unmerged(lines: list[str]) -> bool:
    return any(line[:2] in _UNMERGED for line in lines)


def _check_state(item: Mapping[str, Any]) -> str:
    value = item.get("conclusion") or item.get("state") or item.get("status") or item.get("bucket") or ""
    return str(value).strip().casefold().replace(" ", "_")


def _command_actions(kind: str) -> frozenset[str]:
    actions = {
        "draft": _DRAFT_ACTIONS,
        "commit": _COMMIT_ACTIONS,
        "merge": _MERGE_ACTIONS,
        "release": _RELEASE_ACTIONS,
        "initialize": _INITIALIZE_ACTIONS,
    }.get(kind)
    if actions is None:
        raise GitHubLifecycleError(f"unsupported GitHub command kind: {kind}")
    return actions


class GitHubLifecycle:
    """Persist local Git bindings and separately recorded GitHub evidence."""

    def __init__(self, store: Any, runner: Optional[Callable[..., Any]] = None, clock: Callable[[], float] = time.time):
        if store is None or not hasattr(store, "connect"):
            raise TypeError("store must provide connect()")
        self.store = store
        self.runner = runner or subprocess.run
        self._runner_injected = runner is not None
        self.clock = clock

    def _run(self, argv: list[str]) -> tuple[int, str, str]:
        if not isinstance(argv, list) or not argv or any(not isinstance(part, str) for part in argv):
            raise GitHubLifecycleError("commands must be argument vectors")
        if any("\0" in part for part in argv):
            raise GitHubLifecycleError("command argument contains NUL")
        try:
            result = self.runner(argv, capture_output=True, text=True, timeout=30, check=False)
        except FileNotFoundError:
            return 127, "", "executable not found"
        except subprocess.TimeoutExpired:
            return 124, "", "command timed out"
        except OSError as error:
            return 125, "", str(error)
        return _output(result)

    def _git(self, workspace: Path, *args: str) -> tuple[int, str, str]:
        return self._run(["git", "-C", str(workspace), *args])

    def inspect(self, workspace: Any) -> dict[str, Any]:
        """Inspect only local Git state; no network command is attempted."""
        path = _canonical_dir(workspace)
        status_code, status_out, status_err = self._git(path, "status", "--porcelain=v1", "--untracked-files=all")
        if status_code != 0:
            return {
                "workspace": str(path),
                "local": {"state": "non_git" if "not a git repository" in status_err.casefold() else "unknown", "real": True,
                          "dirty": None, "status": [], "error": status_err or "git status failed"},
                "github": {"state": "unconfigured", "real": False},
                "git": {"state": "non_git" if "not a git repository" in status_err.casefold() else "unknown",
                        "dirty": None, "status": [], "error": status_err or "git status failed"},
                "evidence_refs": [{"kind": "local_git", "real": True, "state": "unknown", "error": status_err or "git status failed"}],
            }

        status = _status_lines(status_out)
        code, commit, error = self._git(path, "rev-parse", "--verify", "HEAD")
        if code != 0 or not commit.strip():
            raise GitHubLifecycleError(f"unable to identify Git baseline: {error or 'HEAD is missing'}")
        code, branch, _ = self._git(path, "symbolic-ref", "--short", "-q", "HEAD")
        branch = branch.strip() if code == 0 else ""
        code, remote_url, _ = self._git(path, "remote", "get-url", "origin")
        remote_url = remote_url.strip() if code == 0 else ""
        top_code, top, top_error = self._git(path, "rev-parse", "--show-toplevel")
        top = top.strip() if top_code == 0 else ""
        if top and Path(top).resolve() != path:
            raise GitHubLifecycleError("workspace must be the repository root, not a parent or child path")
        return {
            "workspace": str(path),
            "local": {
                "state": "dirty" if status else "clean", "real": True, "dirty": bool(status), "status": status,
                "branch": branch or None, "commit": commit.strip(), "remote_url": remote_url or None,
                "remote_identity": _remote_identity(remote_url), "unmerged": _status_is_unmerged(status),
            },
            "github": {"state": "unconfigured", "real": False},
            "git": {"state": "dirty" if status else "clean", "dirty": bool(status), "branch": branch or None,
                    "commit": commit.strip(), "remote_url": remote_url or None,
                    "remote_identity": _remote_identity(remote_url), "status": status},
            "evidence_refs": [{"kind": "local_git", "real": True, "state": "dirty" if status else "clean",
                               "commit": commit.strip(), "fingerprint": _hash([branch, commit.strip(), status])}],
        }

    def _project(self, db: Any, project_id: str) -> Any:
        row = db.execute("SELECT * FROM prism_projects WHERE id=?", (project_id,)).fetchone()
        if not row:
            raise GitHubLifecycleError(f"project not found: {project_id!r}")
        return row

    def _require_schema(self, db: Any) -> None:
        names = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        required = {"prism_projects", "prism_repositories", "prism_tasks", "prism_github_bindings",
                    "external_commands", "prism_principals"}
        if not required <= names:
            raise GitHubLifecycleError("GitHub lifecycle requires Prism schema v2")

    def _binding(self, db: Any, binding_id: str) -> tuple[Any, dict[str, Any]]:
        row = db.execute("SELECT * FROM prism_github_bindings WHERE id=?", (binding_id,)).fetchone()
        if not row:
            raise GitHubLifecycleError(f"binding not found: {binding_id!r}")
        try:
            data = json.loads(row["binding_json"])
        except (TypeError, json.JSONDecodeError) as error:
            raise GitHubLifecycleError("saved GitHub binding is corrupt") from error
        if not isinstance(data, dict):
            raise GitHubLifecycleError("saved GitHub binding is not an object")
        return row, data

    def _save(self, db: Any, binding_id: str, data: dict[str, Any]) -> None:
        db.execute("UPDATE prism_github_bindings SET binding_json=?, observed_at=? WHERE id=?",
                   (_canonical_json(data), self.clock(), binding_id))

    @staticmethod
    def _public(row: Any, data: dict[str, Any]) -> dict[str, Any]:
        result = dict(data)
        result.update({"id": row["id"], "binding_id": row["id"], "project_id": row["project_id"],
                       "repository_id": row["repository_id"], "job_id": row["job_id"]})
        local = result.get("local", {})
        github = result.get("github", {})
        result.update({"remote_identity": local.get("remote_identity") or github.get("remote_identity"),
                       "branch": local.get("branch"), "worktree": local.get("worktree"),
                       "commit": local.get("commit"), "pull_request": github.get("pull_request"),
                       "issue": github.get("issue"), "checks": github.get("checks", []),
                       "policy": result.get("policy", {})})
        return result

    def bind(self, project_id: str, workspace: Any) -> dict[str, Any]:
        project_id = _safe_id(project_id, "project_id")
        path = _canonical_dir(workspace)
        inspection = self.inspect(path)
        if inspection["local"]["state"] in {"non_git", "unknown"}:
            raise GitHubLifecycleError("workspace is not a verifiable Git repository")
        with self.store.connect() as db:
            self._require_schema(db)
            project = self._project(db, project_id)
            if str(project["workspace"]) != str(path):
                raise GitHubLifecycleError("workspace does not match project workspace")
            existing = db.execute("SELECT * FROM prism_repositories WHERE project_id=? AND workspace=?",
                                  (project_id, str(path))).fetchone()
            if existing:
                binding = db.execute("SELECT * FROM prism_github_bindings WHERE repository_id=? AND job_id IS NULL",
                                     (existing["id"],)).fetchone()
                if not binding:
                    binding_id = str(uuid.uuid4())
                    data = self._new_binding(project_id, existing["id"], inspection)
                    db.execute("INSERT INTO prism_github_bindings(id,project_id,repository_id,job_id,binding_json,observed_at) VALUES(?,?,?,?,?,?)",
                               (binding_id, project_id, existing["id"], None, _canonical_json(data), self.clock()))
                    binding = db.execute("SELECT * FROM prism_github_bindings WHERE id=?", (binding_id,)).fetchone()
                return self._public(binding, json.loads(binding["binding_json"]))

            repository_id = str(uuid.uuid4())
            db.execute("INSERT INTO prism_repositories(id,project_id,workspace,remote_identity,branch,commit_id,state) VALUES(?,?,?,?,?,?,?)",
                       (repository_id, project_id, str(path), inspection["local"].get("remote_identity"),
                        inspection["local"].get("branch"), inspection["local"].get("commit"), "local"))
            binding_id = str(uuid.uuid4())
            data = self._new_binding(project_id, repository_id, inspection)
            db.execute("INSERT INTO prism_github_bindings(id,project_id,repository_id,job_id,binding_json,observed_at) VALUES(?,?,?,?,?,?)",
                       (binding_id, project_id, repository_id, None, _canonical_json(data), self.clock()))
            row = db.execute("SELECT * FROM prism_github_bindings WHERE id=?", (binding_id,)).fetchone()
            return self._public(row, data)

    def initialize_repository(self, project_id: str, workspace: Any, selected_paths: Any, policy: Any) -> dict[str, Any]:
        """Initialize one new local repository from explicit paths or an empty commit."""
        project_id = _safe_id(project_id, "project_id")
        path = _canonical_dir(workspace)
        if not isinstance(selected_paths, list):
            raise GitHubLifecycleError("selected_paths must be an explicit list")
        if not isinstance(policy, Mapping) or policy.get("allow_initialize") is not True:
            raise GitHubLifecycleError("repository initialization requires explicit policy")
        selected = [_safe_relative(value, "selected path") for value in selected_paths]
        if len(set(selected)) != len(selected):
            raise GitHubLifecycleError("selected paths contain duplicates")
        message = policy.get("message", "Initial commit")
        if not isinstance(message, str) or not message.strip() or "\0" in message or len(message) > 512:
            raise GitHubLifecycleError("initial commit message must be bounded text")

        with self.store.connect() as db:
            self._require_schema(db)
            project = self._project(db, project_id)
            if str(project["workspace"]) != str(path):
                raise GitHubLifecycleError("workspace does not match project workspace")
            command = self._validate_project_admission(db, project_id, policy, kind="initialize")
            status_code, _, status_error = self._git(path, "status", "--porcelain")
            if status_code == 0 or (path / ".git").exists():
                raise GitHubLifecycleError("repository initialization requires a non-Git workspace")
            if "not a git repository" not in status_error.casefold():
                raise GitHubLifecycleError(f"unable to inspect workspace: {status_error or 'git status failed'}")
            for value in selected:
                target = path / value
                current = path
                for component in Path(value).parts:
                    current = current / component
                    if current.is_symlink():
                        raise GitHubLifecycleError(f"selected path contains a symlink: {value}")
                if not target.exists():
                    raise GitHubLifecycleError(f"selected path is missing or unsafe: {value}")

            self._mark_effect_submitted(command, "initialize")
            code, _, error = self._git(path, "init", "-q")
            if code != 0:
                raise GitHubLifecycleError(f"unable to initialize repository: {error or 'git init failed'}", phase="post_effect")
            if selected:
                code, _, error = self._git(path, "add", "--", *selected)
                if code != 0:
                    raise GitHubLifecycleError(f"unable to stage selected paths: {error or 'git add failed'}", phase="post_effect")
                code, _, error = self._git(path, "diff", "--cached", "--quiet")
                if code == 0:
                    raise GitHubLifecycleError("selected paths produced no staged files; Git ignore rules were respected", phase="post_effect")
                if code != 1:
                    raise GitHubLifecycleError(f"unable to inspect staged paths: {error or 'git diff failed'}", phase="post_effect")
            fd, message_path = tempfile.mkstemp(prefix=".prism-git-message-", dir=str(path))
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="") as message_file:
                    message_file.write(message)
                    message_file.flush()
                    os.fsync(message_file.fileno())
                os.chmod(message_path, 0o600)
                commit_args = ["commit", "--allow-empty", "-F", message_path]
                code, _, error = self._git(path, *commit_args)
            finally:
                try:
                    os.unlink(message_path)
                except FileNotFoundError:
                    pass
            if code != 0:
                raise GitHubLifecycleError(f"unable to create initial commit: {error or 'git commit failed'}", phase="post_effect")
            try:
                inspection = self.inspect(path)
            except GitHubLifecycleError as error:
                raise GitHubLifecycleError(str(error), phase="post_effect") from error
            repository = db.execute("SELECT * FROM prism_repositories WHERE project_id=? AND workspace=?",
                                    (project_id, str(path))).fetchone()
            if repository:
                raise GitHubLifecycleError("repository binding already exists")
            repository_id = str(uuid.uuid4())
            db.execute("INSERT INTO prism_repositories(id,project_id,workspace,remote_identity,branch,commit_id,state) VALUES(?,?,?,?,?,?,?)",
                       (repository_id, project_id, str(path), None, inspection["local"].get("branch"),
                        inspection["local"].get("commit"), "local"))
            binding_id = str(uuid.uuid4())
            data = self._new_binding(project_id, repository_id, inspection)
            db.execute("INSERT INTO prism_github_bindings(id,project_id,repository_id,job_id,binding_json,observed_at) VALUES(?,?,?,?,?,?)",
                       (binding_id, project_id, repository_id, None, _canonical_json(data), self.clock()))
            row = db.execute("SELECT * FROM prism_github_bindings WHERE id=?", (binding_id,)).fetchone()
            return self._public(row, data)

    def _new_binding(self, project_id: str, repository_id: str, inspection: dict[str, Any]) -> dict[str, Any]:
        local = inspection["local"]
        return {
            "version": 1, "project_id": project_id, "repository_id": repository_id, "logical_task_id": None,
            "local": {"workspace": inspection["workspace"], "origin": local.get("remote_url"),
                       "remote_identity": local.get("remote_identity"), "branch": local.get("branch"),
                       "commit": local.get("commit"), "worktree": None, "dirty": local.get("dirty"),
                       "unmerged": local.get("unmerged", False)},
            "github": {"state": "unconfigured", "real": False, "remote_identity": None,
                        "issue": None, "pull_request": None, "checks": [], "reviews": []},
            "policy": {"writes_allowed": False},
            "acceptance": {"state": "unverified", "commit": local.get("commit"), "fingerprint": None},
            "evidence_refs": inspection.get("evidence_refs", []),
        }

    def prepare_worktree(self, project_id: str, task_id: str, repository_id: str) -> dict[str, Any]:
        project_id = _safe_id(project_id, "project_id")
        task_id = _safe_id(task_id, "task_id")
        repository_id = _safe_id(repository_id, "repository_id")
        with self.store.connect() as db:
            self._require_schema(db)
            project = self._project(db, project_id)
            repo = db.execute("SELECT * FROM prism_repositories WHERE id=? AND project_id=?",
                              (repository_id, project_id)).fetchone()
            if not repo:
                raise GitHubLifecycleError("repository is not bound to project")
            root = _canonical_dir(repo["workspace"])
            inspection = self.inspect(root)
            if inspection["local"]["state"] in {"non_git", "unknown"}:
                raise GitHubLifecycleError("repository baseline is not verifiable")
            if inspection["local"].get("unmerged"):
                raise GitHubLifecycleError("unmerged integration root cannot create a worktree")

            task = db.execute(
                "SELECT * FROM prism_tasks WHERE job_id=? AND project_id=? AND repository_id=?",
                (task_id, project_id, repository_id),
            ).fetchone()
            if not task:
                raise GitHubLifecycleError("task must be a persisted Prism task for this project and repository")
            job = db.execute("SELECT * FROM jobs WHERE id=?", (task_id,)).fetchone()
            if not job:
                raise GitHubLifecycleError("Prism task is missing its persisted job")
            existing = db.execute("SELECT * FROM prism_github_bindings WHERE repository_id=? AND job_id=?",
                                  (repository_id, task_id)).fetchone()
            if existing:
                data = json.loads(existing["binding_json"])
                wt = data.get("local", {}).get("worktree")
                if wt and Path(wt).exists() and not Path(wt).is_symlink():
                    return self._public(existing, data)
                raise GitHubLifecycleError("saved worktree mapping exists but its worktree is missing")

            parent = root.parent / f".{root.name}.prism-worktrees" / project_id
            self._safe_worktree_parent(parent, root.parent)
            worktree = parent / task_id
            if worktree.exists() or worktree.is_symlink():
                raise GitHubLifecycleError("worktree target already exists")
            commit = inspection["local"]["commit"]
            branch = f"prism/{project_id[:8]}/{task_id}"
            code, _, error = self._git(root, "worktree", "add", "-b", branch, str(worktree), commit)
            if code != 0:
                raise GitHubLifecycleError(f"unable to create isolated worktree: {error or 'git worktree failed'}")
            worktree_inspection = self.inspect(worktree)
            data = self._new_binding(project_id, repository_id, inspection)
            data["logical_task_id"] = task_id
            data["local"].update({"worktree": str(worktree), "branch": branch,
                                  "commit": worktree_inspection["local"].get("commit", commit),
                                  "dirty": worktree_inspection["local"].get("dirty", False),
                                  "unmerged": worktree_inspection["local"].get("unmerged", False)})
            data["acceptance"] = {"state": "unverified", "commit": commit,
                                   "fingerprint": _hash([commit, branch, str(worktree)])}
            job_id = task_id
            binding_id = str(uuid.uuid4())
            db.execute("INSERT INTO prism_github_bindings(id,project_id,repository_id,job_id,binding_json,observed_at) VALUES(?,?,?,?,?,?)",
                       (binding_id, project_id, repository_id, job_id, _canonical_json(data), self.clock()))
            db.execute("UPDATE prism_repositories SET branch=?,commit_id=?,state='local' WHERE id=?",
                       (branch, commit, repository_id))
            row = db.execute("SELECT * FROM prism_github_bindings WHERE id=?", (binding_id,)).fetchone()
            return self._public(row, data)

    @staticmethod
    def _safe_worktree_parent(path: Path, expected_parent: Path) -> None:
        current = expected_parent
        if current.is_symlink() or not current.is_dir():
            raise GitHubLifecycleError("worktree parent is not a safe directory")
        target = path
        try:
            target.relative_to(expected_parent)
        except ValueError as error:
            raise GitHubLifecycleError("worktree path escapes repository parent") from error
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        current = expected_parent
        for component in target.relative_to(expected_parent).parts:
            current /= component
            if current.is_symlink() or not current.is_dir():
                raise GitHubLifecycleError("worktree parent contains a symlink or non-directory")
        if hasattr(os, "getuid") and path.stat().st_uid != os.getuid():
            raise GitHubLifecycleError("worktree parent is not owned by the current user")

    def _current_git(self, data: Mapping[str, Any], *, require_clean: bool) -> tuple[Path, dict[str, Any]]:
        local = data.get("local", {})
        path_value = local.get("worktree") or local.get("workspace")
        path = _canonical_dir(path_value, "bound worktree")
        inspection = self.inspect(path)
        current = inspection["local"]
        if current.get("state") in {"non_git", "unknown"}:
            raise GitHubLifecycleError("bound worktree is not currently a verifiable Git repository")
        mismatches = []
        if local.get("branch") is not None and current.get("branch") != local.get("branch"):
            mismatches.append("branch")
        if local.get("remote_identity") != current.get("remote_identity"):
            mismatches.append("remote_identity")
        if require_clean and (current.get("dirty") or current.get("unmerged")):
            mismatches.append("dirty_worktree")
        if mismatches:
            raise GitHubLifecycleError("current Git evidence does not match the saved binding: " + ",".join(mismatches))
        return path, inspection

    def _validate_admission(
        self,
        db: Any,
        *,
        project_id: str,
        target_id: str,
        policy: Mapping[str, Any],
        actions: frozenset[str],
        operation: str,
    ) -> dict[str, Any]:
        admission = policy.get("command_admission")
        command_id = admission.get("command_id") if isinstance(admission, Mapping) else policy.get("command_id")
        action = policy.get("action")
        requested_target = policy.get("target_id")
        if not isinstance(command_id, str) or not isinstance(action, str) or action not in actions:
            raise GitHubLifecycleError(f"{operation} requires a typed durable command admission")
        if requested_target != target_id:
            raise GitHubLifecycleError(f"{operation} admission target does not match the bound target")
        command = db.execute(
            """SELECT ec.*, p.role AS principal_role, p.project_id AS principal_project,
                      p.generation AS principal_generation, p.session_id AS principal_session,
                      p.allowed_actions_json, p.expires_at, p.revoked,
                      project.generation AS project_generation, project.revision AS project_revision,
                      project.owner_session_id
                 FROM external_commands ec
                 JOIN prism_principals p ON p.id=ec.principal_id
                 JOIN prism_projects project ON project.id=ec.project_id
                WHERE ec.id=?""",
            (command_id,),
        ).fetchone()
        if not command:
            raise GitHubLifecycleError("command admission is not persisted")
        global_operator = command['principal_role'] == 'operator' and command['principal_project'] is None
        if command["project_id"] != project_id or (not global_operator and command["principal_project"] != project_id):
            raise GitHubLifecycleError("command admission belongs to another project")
        if command["action"] != action or command["target_id"] != target_id:
            raise GitHubLifecycleError(f"persisted command action or target does not match {operation}")
        if command["state"] != "admitted":
            raise GitHubLifecycleError("command is no longer in the admitted state")
        if command["revoked"] or command["expires_at"] <= self.clock():
            raise GitHubLifecycleError("command principal is expired or revoked")
        if command["principal_role"] not in {"operator", "owner"}:
            raise GitHubLifecycleError("command principal is not allowed to create a draft")
        if (not global_operator and command["principal_generation"] != command["project_generation"]) or command["generation"] != command["project_generation"]:
            raise GitHubLifecycleError("command principal or command generation is stale")
        if command["principal_role"] == "owner" and command["principal_session"] != command["owner_session_id"]:
            raise GitHubLifecycleError("owner command principal no longer controls the project")
        if command["expected_revision"] != command["project_revision"]:
            raise GitHubLifecycleError("command admission revision is stale")
        try:
            actions = json.loads(command["allowed_actions_json"])
        except (TypeError, json.JSONDecodeError) as error:
            raise GitHubLifecycleError("command principal permissions are corrupt") from error
        if not isinstance(actions, list) or (action not in actions and "*" not in actions):
            raise GitHubLifecycleError("command principal is not allowed to create this draft")
        requested_principal = policy.get("principal_id")
        if requested_principal is not None and requested_principal != command["principal_id"]:
            raise GitHubLifecycleError("requested principal does not match persisted command")
        return {"command_id": command["id"], "action": action, "target_id": command["target_id"],
                "principal_id": command["principal_id"], "generation": command["project_generation"],
                "revision": command["project_revision"], "state": command["state"]}

    def _validate_command_admission(self, db: Any, binding_row: Any, policy: Mapping[str, Any], *, kind: str = "draft") -> dict[str, Any]:
        return self._validate_admission(
            db,
            project_id=binding_row["project_id"],
            target_id=binding_row["id"],
            policy=policy,
            actions=_command_actions(kind),
            operation=kind,
        )

    def _validate_project_admission(self, db: Any, project_id: str, policy: Mapping[str, Any], *, kind: str) -> dict[str, Any]:
        return self._validate_admission(
            db,
            project_id=project_id,
            target_id=project_id,
            policy=policy,
            actions=_command_actions(kind),
            operation=kind,
        )

    def _mark_effect_submitted(self, command: Mapping[str, Any], operation: str) -> dict[str, Any]:
        """Persist the effect boundary immediately before the first mutation."""
        handle = {"kind": "github", "operation": operation, "target_id": command["target_id"]}
        try:
            CommandLedger(self.store).mark_submitted(command["command_id"], handle)
        except Exception as error:
            raise GitHubLifecycleError(str(error), phase="pre_effect") from error
        return handle

    @staticmethod
    def _allowed_repository(policy: Mapping[str, Any], remote: Optional[str]) -> None:
        allowed = policy.get("allowed_repositories")
        if allowed is None:
            allowed = policy.get("allowlist")
        if allowed is None and isinstance(policy.get("allowed_repository"), str):
            allowed = [policy["allowed_repository"]]
        if not isinstance(allowed, (list, tuple, set)) or not remote or remote not in allowed:
            raise GitHubLifecycleError("repository is not in the explicit GitHub allowlist")

    @staticmethod
    def _write_policy(policy: Mapping[str, Any], operation: str) -> None:
        if operation == "draft":
            allowed = policy.get("allow_github_writes") is True or policy.get("allow") is True
            allowed = allowed or policy.get("github_writes") in {"draft", "create_draft", "allowed"}
        elif operation == "merge":
            allowed = policy.get("allow_merge") is True
        elif operation == "release":
            allowed = policy.get("allow_release") is True
        else:
            allowed = policy.get("allow_github_writes") is True or policy.get("allow") is True
        if not allowed:
            raise GitHubLifecycleError(f"GitHub {operation} writes require explicit policy")
        if policy.get("allow_github_writes") is False or policy.get("github_writes") is False:
            raise GitHubLifecycleError(f"GitHub {operation} writes are disabled by policy")

    @staticmethod
    def _task_paths(value: Any) -> list[str]:
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except json.JSONDecodeError as error:
                raise GitHubLifecycleError("persisted task paths are corrupt") from error
        if not isinstance(value, list) or not value:
            raise GitHubLifecycleError("task has no persisted owned paths")
        paths = []
        seen = set()
        for item in value:
            path = _safe_relative(item, "owned path")
            if path in seen:
                raise GitHubLifecycleError("task owned paths contain duplicates")
            seen.add(path)
            paths.append(path)
        return paths

    @staticmethod
    def _native_terminal(db: Any, task_id: str) -> Any:
        task = db.execute(
            "SELECT t.*, j.state AS job_state, j.version AS job_version, j.workspace AS job_workspace "
            "FROM prism_tasks t JOIN jobs j ON j.id=t.job_id WHERE t.job_id=?",
            (task_id,),
        ).fetchone()
        if not task:
            raise GitHubLifecycleError("task is not persisted")
        if task["job_state"] not in {"awaiting_review", "accepted"}:
            raise GitHubLifecycleError("commit requires a successful terminal native task")
        attempt = db.execute(
            "SELECT * FROM attempts WHERE job_id=? ORDER BY created_at DESC,id DESC LIMIT 1", (task_id,)
        ).fetchone()
        if not attempt or attempt["state"] not in {"awaiting_review", "accepted"}:
            raise GitHubLifecycleError("commit requires a terminal native attempt")
        native_handle = attempt["native_handle_json"]
        if not attempt["native_id"] and not native_handle:
            raise GitHubLifecycleError("commit requires verified native execution evidence")
        if native_handle:
            try:
                handle = json.loads(native_handle)
            except (TypeError, json.JSONDecodeError) as error:
                raise GitHubLifecycleError("native execution evidence is corrupt") from error
            if not isinstance(handle, dict) or not any(handle.get(key) for key in ("thread_id", "turn_id", "run_id", "execution_id", "native_session_id")):
                raise GitHubLifecycleError("native execution evidence has no native identity")
        return task

    def _run_at(self, workspace: Path, argv: list[str]) -> tuple[int, str, str]:
        if not isinstance(argv, list) or not argv or any(not isinstance(part, str) for part in argv):
            raise GitHubLifecycleError("check commands must be argument vectors")
        if any("\0" in part for part in argv):
            raise GitHubLifecycleError("check command contains NUL")
        try:
            result = self.runner(argv, cwd=str(workspace), capture_output=True, text=True, timeout=120, check=False)
        except FileNotFoundError:
            return 127, "", "executable not found"
        except subprocess.TimeoutExpired:
            return 124, "", "command timed out"
        except OSError as error:
            return 125, "", str(error)
        return _output(result)

    def _policy_checks(self, workspace: Path, value: Any, label: str) -> list[dict[str, Any]]:
        if value is True:
            return [{"name": label, "passed": True, "evidence": "policy:true"}]
        if isinstance(value, Mapping):
            if value.get("passed") is True:
                return [{"name": str(value.get("name") or label), "passed": True,
                         "evidence": str(value.get("evidence") or "policy:evidence")}]
            raise GitHubLifecycleError(f"{label} did not pass")
        if not isinstance(value, list) or not value:
            raise GitHubLifecycleError(f"{label} are required")
        if all(isinstance(item, Mapping) for item in value):
            checks = []
            for item in value:
                if item.get("passed") is not True:
                    raise GitHubLifecycleError(f"{label} did not pass")
                checks.append({"name": str(item.get("name") or label), "passed": True,
                               "evidence": str(item.get("evidence") or "policy:evidence")})
            return checks
        checks = []
        for index, command in enumerate(value, start=1):
            if not isinstance(command, (list, tuple)) or not command or any(not isinstance(part, str) or not part for part in command):
                raise GitHubLifecycleError(f"{label} must contain safe argv vectors")
            code, stdout, stderr = self._run_at(workspace, list(command))
            if code != 0:
                raise GitHubLifecycleError(f"{label} check {index} failed: {stderr[:256] or 'non-zero exit'}")
            checks.append({"name": f"{label}-{index}", "passed": True,
                           "evidence": "sha256:" + _hash([list(command), stdout, stderr])})
        return checks

    def _push_branch(self, path: Path, branch: str) -> dict[str, Any]:
        if not isinstance(branch, str) or not branch or branch.startswith("-") or "\0" in branch or any(char.isspace() for char in branch):
            raise GitHubLifecycleError("bound task branch is not safe to push")
        code, stdout, stderr = self._git(path, "push", "--set-upstream", "origin", f"{branch}:{branch}")
        if code != 0:
            raise GitHubLifecycleError(f"GitHub task branch push failed: {stderr or 'unknown error'}", phase="post_effect")
        try:
            commit = self.inspect(path)["local"].get("commit")
        except GitHubLifecycleError as error:
            raise GitHubLifecycleError(str(error), phase="post_effect") from error
        return {"branch": branch, "commit": commit,
                "evidence": "sha256:" + _hash([branch, stdout, stderr])}

    def _approved_review(self, data: Mapping[str, Any], policy: Mapping[str, Any], current_commit: str) -> str:
        expected = policy.get("review_fingerprint") or policy.get("approved_review_fingerprint") or policy.get("fingerprint")
        if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
            raise GitHubLifecycleError("approved current local review fingerprint is required")
        job_id = data.get("logical_task_id")
        if not job_id:
            raise GitHubLifecycleError("review requires an exact task binding")
        # Reviews.review_status re-hashes the captured files and Git state.  Its
        # auth guard is only used by capture/decide, so a private verifier token
        # is sufficient for this read-only validation.
        from review import Reviews
        status = Reviews(self.store, "prism-github-review-verifier-" * 2).review_status(job_id)
        if not status or not status.get("valid") or status.get("decision") != "accepted" or status.get("fingerprint") != expected:
            raise GitHubLifecycleError("approved local review fingerprint is stale or does not match")
        with self.store.connect() as db:
            review = db.execute("SELECT * FROM reviews WHERE job_id=? AND fingerprint=? AND decision='accepted' ORDER BY created_at DESC,id DESC LIMIT 1",
                                (job_id, expected)).fetchone()
            if not review:
                raise GitHubLifecycleError("approved local review evidence is missing")
        if not current_commit:
            raise GitHubLifecycleError("current commit is missing")
        return expected

    @staticmethod
    def _real_merge_evidence(data: Mapping[str, Any], policy: Mapping[str, Any], remote: str, branch: str, commit: str) -> tuple[int, list[dict[str, Any]]]:
        github = data.get("github", {})
        if github.get("real") is not True or github.get("evidence_kind") not in {"gh", "github", "live"}:
            raise GitHubLifecycleError("real GitHub PR/CI evidence is required")
        if github.get("remote_identity") != remote:
            raise GitHubLifecycleError("GitHub PR evidence belongs to another repository")
        pr = github.get("pull_request")
        if not isinstance(pr, Mapping) or not isinstance(pr.get("number"), int) or pr.get("number") < 1:
            raise GitHubLifecycleError("matching GitHub pull request evidence is required")
        if pr.get("headRefOid") != commit:
            raise GitHubLifecycleError("GitHub pull request head does not match the local commit")
        if pr.get("headRefName") != branch:
            raise GitHubLifecycleError("GitHub pull request branch does not match the task branch")
        if pr.get("isDraft") is True:
            raise GitHubLifecycleError("GitHub draft pull request cannot be merged")
        if str(pr.get("state", "")).casefold() not in {"open", "opened"}:
            raise GitHubLifecycleError("GitHub pull request is not open")
        checks = github.get("checks")
        if not isinstance(checks, list) or not checks:
            raise GitHubLifecycleError("real GitHub CI evidence is required")
        required = policy.get("required_checks") or data.get("policy", {}).get("required_checks") or []
        names = {str(item.get("name") or item.get("context")): _check_state(item) for item in checks if isinstance(item, Mapping)}
        missing = [name for name in required if name not in names]
        states = [_check_state(item) for item in checks if isinstance(item, Mapping)]
        if missing or any(state in _FAILURE for state in states) or any(state in _PENDING for state in states) or any(state not in _SUCCESS for state in states):
            raise GitHubLifecycleError("GitHub CI evidence is not passing for the matching head")
        return pr["number"], [dict(item) for item in checks if isinstance(item, Mapping)]

    def commit_task(self, binding_id: str, message: str, policy: Any) -> dict[str, Any]:
        """Commit only persisted task-owned changes in its isolated worktree."""
        binding_id = _safe_id(binding_id, "binding_id")
        if not isinstance(message, str) or not message.strip() or "\0" in message or len(message) > 512:
            raise GitHubLifecycleError("commit message must be bounded non-empty text")
        if not isinstance(policy, Mapping):
            raise GitHubLifecycleError("Git commit policy is required")
        with self.store.connect() as db:
            self._require_schema(db)
            row, data = self._binding(db, binding_id)
            if row["job_id"] is None or data.get("logical_task_id") != row["job_id"]:
                raise GitHubLifecycleError("commit requires an exact task binding")
            task = self._native_terminal(db, row["job_id"])
            if task["project_id"] != row["project_id"] or task["repository_id"] != row["repository_id"]:
                raise GitHubLifecycleError("task binding belongs to another project or repository")
            command = self._validate_command_admission(db, row, policy, kind="commit")
            path, inspection = self._current_git(data, require_clean=False)
            if str(task["job_workspace"]) != str(path):
                raise GitHubLifecycleError("task workspace does not match the bound worktree")
            current_local = inspection["local"]
            if current_local.get("unmerged"):
                raise GitHubLifecycleError("cannot commit an unmerged worktree")
            paths = self._task_paths(task["paths_json"])
            code, status, error = self._git(path, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--", *paths)
            if code != 0:
                raise GitHubLifecycleError(f"unable to inspect task-owned changes: {error or 'git status failed'}")
            if not status:
                raise GitHubLifecycleError("no task-owned changes to commit")
            changed_paths = set()
            for args in (("diff", "--name-only", "HEAD"), ("ls-files", "--others", "--exclude-standard")):
                code, output, error = self._git(path, *args, "--", *paths)
                if code != 0:
                    raise GitHubLifecycleError(f"unable to identify task-owned changes: {error or 'git inspection failed'}")
                changed_paths.update(line for line in output.splitlines() if line)
            if not changed_paths:
                raise GitHubLifecycleError("no task-owned changes to commit")
            self._mark_effect_submitted(command, "commit")
            code, _, error = self._git(path, "add", "--", *paths)
            if code != 0:
                raise GitHubLifecycleError(f"unable to stage task-owned paths: {error or 'git add failed'}", phase="post_effect")
            code, _, error = self._git(path, "diff", "--cached", "--quiet", "--", *paths)
            if code == 0:
                raise GitHubLifecycleError("no task-owned changes to commit", phase="post_effect")
            if code != 1:
                raise GitHubLifecycleError(f"unable to inspect staged task changes: {error or 'git diff failed'}", phase="post_effect")

            fd, message_path = tempfile.mkstemp(prefix=".prism-git-message-", dir=str(path))
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="") as message_file:
                    message_file.write(message)
                    message_file.flush()
                    os.fsync(message_file.fileno())
                os.chmod(message_path, 0o600)
                code, _, error = self._git(path, "commit", "--only", "-F", message_path, "--", *paths)
            finally:
                try:
                    os.unlink(message_path)
                except FileNotFoundError:
                    pass
            if code != 0:
                raise GitHubLifecycleError(f"task commit failed: {error or 'git commit failed'}", phase="post_effect")
            code, commit, error = self._git(path, "rev-parse", "--verify", "HEAD")
            commit = commit.strip()
            if code != 0 or not re.fullmatch(r"[0-9a-f]{40}", commit):
                raise GitHubLifecycleError(f"task commit did not produce a verifiable SHA: {error or commit}", phase="post_effect")
            try:
                updated = self.inspect(path)["local"]
            except GitHubLifecycleError as error:
                raise GitHubLifecycleError(str(error), phase="post_effect") from error
            data["local"].update(updated)
            data["acceptance"].update({"state": "invalidated", "reason": "task_commit", "commit": commit, "fingerprint": None})
            github = data.setdefault("github", {})
            github.update({"state": "stale" if github.get("pull_request") else github.get("state", "unconfigured"),
                           "checks": [], "reviews": [], "evidence_kind": None})
            self._save(db, binding_id, data)
            return {"binding_id": binding_id, "project_id": row["project_id"], "task_id": row["job_id"],
                    "branch": updated.get("branch"), "commit": commit, "sha": commit,
                    "staged_paths": sorted(changed_paths), "status": "completed", "review_invalidated": True,
                    "ci_invalidated": True}

    def sync(self, binding_id: str, github_payload: Any = None) -> dict[str, Any]:
        binding_id = _safe_id(binding_id, "binding_id")
        with self.store.connect() as db:
            self._require_schema(db)
            row, data = self._binding(db, binding_id)
            local_workspace = data.get("local", {}).get("worktree") or data.get("local", {}).get("workspace")
            inspection = self.inspect(local_workspace)
            saved_local = dict(data.get("local", {}))
            integrity = []
            if saved_local.get("branch") is not None and inspection["local"].get("branch") != saved_local.get("branch"):
                integrity.append("branch")
            if saved_local.get("remote_identity") != inspection["local"].get("remote_identity"):
                integrity.append("remote_identity")
            data["local"].update(inspection["local"])
            # Keep the bound identity as the comparison baseline; observed
            # values remain visible without allowing a sync to bless a branch
            # or origin that changed underneath the binding.
            if saved_local.get("branch") is not None:
                data["local"]["branch"] = saved_local["branch"]
            if "remote_identity" in saved_local:
                data["local"]["remote_identity"] = saved_local["remote_identity"]
            data["local"]["observed_branch"] = inspection["local"].get("branch")
            data["local"]["observed_remote_identity"] = inspection["local"].get("remote_identity")
            data["local"]["git_integrity"] = {"state": "mismatch" if integrity else "verified", "mismatches": integrity}
            data["evidence_refs"] = [*data.get("evidence_refs", []), *inspection.get("evidence_refs", [])]
            if github_payload is not None:
                parsed = self._parse_github(github_payload)
                data["github"].update(parsed)
                data["github"]["real"] = False
                data["github"]["evidence_kind"] = "fixture"
            elif self._runner_injected and data["local"].get("remote_identity"):
                # An injected runner is the only path that may exercise a gh
                # read in this lane; the default runner never contacts a
                # remote merely because a local origin looks like GitHub.
                remote = data["local"]["remote_identity"]
                number = (data.get("github", {}).get("pull_request") or {}).get("number")
                argv = ["gh", "pr", "view", str(number), "--repo", remote, "--json",
                        "number,url,state,isDraft,headRefName,headRefOid,baseRefName,reviews,statusCheckRollup"] if number else [
                            "gh", "repo", "view", remote, "--json", "nameWithOwner,url,defaultBranchRef"]
                code, stdout, stderr = self._run(argv)
                if code == 0 and stdout.strip():
                    try:
                        data["github"].update(self._parse_github(stdout))
                        data["github"]["real"] = False
                        data["github"]["evidence_kind"] = "fixture"
                    except GitHubLifecycleError:
                        data["github"].update({"state": "unknown", "error": "malformed_fixture"})
                elif code != 0:
                    error = stderr.casefold()
                    state = "rate_limited" if "rate" in error or "limit" in error else "permission_denied" if "permission" in error or "forbidden" in error else "offline"
                    data["github"].update({"state": state, "real": False, "error": stderr[:512]})
            if integrity:
                data["acceptance"].update({"state": "invalidated", "reason": "git_binding_changed"})
            elif data["acceptance"].get("commit") != data["local"].get("commit"):
                data["acceptance"].update({"state": "invalidated", "reason": "commit_changed"})
            self._save(db, binding_id, data)
            return self._public(row, data)

    @staticmethod
    def _parse_github(payload: Any) -> dict[str, Any]:
        value = _json_value(payload, "GitHub payload")
        if isinstance(value, list):
            value = {"checks": value}
        if not isinstance(value, dict):
            raise GitHubLifecycleError("GitHub payload must be an object")
        # Accept gh --json PR/repository/check payloads while retaining only
        # bounded, typed fields. Raw body/context never enters the database.
        repo = value.get("repository") if isinstance(value.get("repository"), dict) else value
        pr = value.get("pullRequest") or value.get("pull_request") or value.get("pr")
        if not isinstance(pr, dict):
            pr = value
        checks = value.get("checks") or value.get("check_runs") or value.get("statusCheckRollup") or pr.get("statusCheckRollup") or []
        if isinstance(checks, dict):
            checks = checks.get("nodes", [])
        if not isinstance(checks, list):
            checks = []
        clean_checks = []
        for item in checks:
            if not isinstance(item, dict):
                continue
            clean_checks.append({k: item[k] for k in ("name", "context", "state", "status", "conclusion", "bucket", "completedAt", "startedAt", "link") if k in item})
        reviews = value.get("reviews") or pr.get("reviews") or []
        if isinstance(reviews, dict):
            reviews = reviews.get("nodes", [])
        clean_reviews = []
        if isinstance(reviews, list):
            for item in reviews:
                if isinstance(item, dict):
                    clean_reviews.append({k: item[k] for k in ("author", "state", "submittedAt") if k in item})
        number = pr.get("number")
        if number is not None and (isinstance(number, bool) or not isinstance(number, int) or number < 1):
            raise GitHubLifecycleError("GitHub pull request number is invalid")
        remote = repo.get("nameWithOwner") or repo.get("fullName") or value.get("remote_identity")
        issue = value.get("issue")
        if not isinstance(issue, dict):
            issue = None
        return {"state": "configured" if remote or number else "unconfigured", "remote_identity": remote,
                "repository": {k: repo[k] for k in ("nameWithOwner", "url", "defaultBranchRef") if k in repo},
                "issue": {k: issue[k] for k in ("id", "number", "url", "title", "state") if k in issue} if issue else None,
                "pull_request": {k: pr[k] for k in ("number", "url", "state", "isDraft", "headRefName", "headRefOid", "baseRefName") if k in pr} or None,
                "checks": clean_checks, "reviews": clean_reviews}

    def create_draft(self, binding_id: str, title: str, body: str, policy: Any) -> dict[str, Any]:
        binding_id = _safe_id(binding_id, "binding_id")
        if not isinstance(title, str) or not title.strip() or "\0" in title or len(title) > 512:
            raise GitHubLifecycleError("draft title must be bounded non-empty text")
        if not isinstance(body, str) or "\0" in body or len(body) > 128 * 1024:
            raise GitHubLifecycleError("draft body must be bounded text")
        if not isinstance(policy, Mapping):
            raise GitHubLifecycleError("GitHub write policy is required")
        with self.store.connect() as db:
            self._require_schema(db)
            row, data = self._binding(db, binding_id)
            if row["job_id"] is None or data.get("logical_task_id") != row["job_id"]:
                raise GitHubLifecycleError("draft requires an exact task binding")
            path, current_inspection = self._current_git(data, require_clean=True)
            current_local = current_inspection["local"]
            local = data.get("local", {})
            saved_remote = local.get("remote_identity")
            remote = current_local.get("remote_identity") or data.get("github", {}).get("remote_identity")
            if not remote or saved_remote != current_local.get("remote_identity"):
                raise GitHubLifecycleError("current Git remote identity is missing or stale")
            self._allowed_repository(policy, remote)
            self._write_policy(policy, "draft")
            command = self._validate_command_admission(db, row, policy)
            command_id = command["command_id"]
            previous_commit = data.get("acceptance", {}).get("commit")
            current_commit = current_local.get("commit")
            data["local"].update(current_local)
            if previous_commit != current_commit:
                data["acceptance"].update({"state": "invalidated", "reason": "commit_changed", "commit": current_commit})
            branch = current_local.get("branch")
            if not isinstance(branch, str) or not branch:
                raise GitHubLifecycleError("a prepared worktree branch is required before creating a draft")
            base = policy.get("base_branch") or "main"
            if not isinstance(base, str) or not _ID_RE.fullmatch(base):
                raise GitHubLifecycleError("base branch is invalid")
            self._mark_effect_submitted(command, "draft")
            push = self._push_branch(path, branch)
            data["github"]["push"] = {"state": "pushed", **push}
            self._save(db, binding_id, data)
            existing = data.get("github", {}).get("pull_request")
            if isinstance(existing, dict) and existing.get("number"):
                data["policy"] = {"writes_allowed": True, "command_id": command_id, "repository": remote,
                                   "action": command["action"], "target_id": command["target_id"],
                                   "principal_id": command["principal_id"]}
                data["github"]["state"] = "reused"
                self._save(db, binding_id, data)
                return self._public(row, data)
            fd, body_path = tempfile.mkstemp(prefix=".prism-gh-body-", dir=str(path.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="") as body_file:
                    body_file.write(body)
                    body_file.flush()
                    os.fsync(body_file.fileno())
                os.chmod(body_path, 0o600)
                code, stdout, stderr = self._run(["gh", "pr", "create", "--draft", "--repo", remote,
                                                  "--title", title, "--body-file", body_path,
                                                  "--head", branch, "--base", base])
            finally:
                try:
                    os.unlink(body_path)
                except FileNotFoundError:
                    pass
            if code != 0:
                raise GitHubLifecycleError(f"GitHub draft creation failed: {stderr or 'unknown error'}", phase="post_effect")
            number, url = self._parse_pr_result(stdout)
            if number is None:
                raise GitHubLifecycleError("GitHub draft response did not contain a pull request number", phase="post_effect")
            data["policy"] = {"writes_allowed": True, "command_id": command_id, "repository": remote,
                               "action": command["action"], "target_id": command["target_id"],
                               "principal_id": command["principal_id"]}
            data["github"].update({"state": "draft_created", "real": True, "remote_identity": remote,
                                    "pull_request": {"number": number, "url": url, "isDraft": True},
                                    "issue": None, "evidence_kind": "gh"})
            data["acceptance"].update({"state": "unverified", "commit": current_commit,
                                        "fingerprint": _hash([current_commit, remote, number])})
            self._save(db, binding_id, data)
            return self._public(row, data)

    @staticmethod
    def _parse_pr_result(value: str) -> tuple[Optional[int], Optional[str]]:
        text = str(value or "").strip()
        try:
            parsed = json.loads(text)
            if isinstance(parsed, Mapping) and isinstance(parsed.get("number"), int):
                return parsed["number"], parsed.get("url")
        except json.JSONDecodeError:
            pass
        url_match = re.search(r"https://github\.com/[^\s/]+/[^\s/]+/pull/(\d+)", text)
        if url_match:
            return int(url_match.group(1)), url_match.group(0)
        match = re.search(r"(?:#|pull/)(\d+)", text, re.I)
        return (int(match.group(1)), None) if match else (None, None)

    def merge(self, binding_id: str, policy: Any) -> dict[str, Any]:
        """Merge one exact PR head after current local review and real CI gates."""
        binding_id = _safe_id(binding_id, "binding_id")
        if not isinstance(policy, Mapping):
            raise GitHubLifecycleError("GitHub merge policy is required")
        with self.store.connect() as db:
            self._require_schema(db)
            row, data = self._binding(db, binding_id)
            path, inspection = self._current_git(data, require_clean=True)
            current = inspection["local"]
            remote = current.get("remote_identity")
            if not remote or data.get("local", {}).get("remote_identity") != remote:
                raise GitHubLifecycleError("current Git remote identity is missing or stale")
            self._allowed_repository(policy, remote)
            self._write_policy(policy, "merge")
            command = self._validate_command_admission(db, row, policy, kind="merge")
            review_fingerprint = self._approved_review(data, policy, current.get("commit"))
            number, checks = self._real_merge_evidence(data, policy, remote, current["branch"], current["commit"])
            method = policy.get("merge_method", "squash")
            if method not in {"merge", "squash", "rebase"}:
                raise GitHubLifecycleError("merge_method must be merge, squash, or rebase")
            self._mark_effect_submitted(command, "merge")
            code, stdout, stderr = self._run(["gh", "pr", "merge", str(number), "--repo", remote,
                                              "--match-head-commit", current["commit"], f"--{method}"])
            if code != 0:
                raise GitHubLifecycleError(f"GitHub merge failed: {stderr or 'unknown error'}", phase="post_effect")
            data["github"].update({"state": "merged", "real": True, "evidence_kind": "gh",
                                    "merged_commit": current["commit"], "merge_command": _hash([number, remote, current["commit"], method]),
                                    "checks": checks})
            data["acceptance"].update({"state": "merged", "commit": current["commit"],
                                        "fingerprint": review_fingerprint})
            data["policy"] = {"writes_allowed": True, "command_id": command["command_id"],
                               "repository": remote, "action": command["action"],
                               "target_id": command["target_id"], "principal_id": command["principal_id"]}
            self._save(db, binding_id, data)
            return {"binding_id": binding_id, "project_id": row["project_id"], "pull_request": number,
                    "commit": current["commit"], "review_fingerprint": review_fingerprint,
                    "checks": checks, "status": "completed", "stdout": stdout[-512:] if stdout else ""}

    def release(self, binding_id: str, tag: str, title: str, notes: str, policy: Any) -> dict[str, Any]:
        """Publish a release only for an explicitly gated, merged exact commit."""
        binding_id = _safe_id(binding_id, "binding_id")
        tag = _safe_ref(tag, "tag")
        if not isinstance(title, str) or not title.strip() or "\0" in title or len(title) > 512:
            raise GitHubLifecycleError("release title must be bounded non-empty text")
        if not isinstance(notes, str) or "\0" in notes or len(notes) > 128 * 1024:
            raise GitHubLifecycleError("release notes must be bounded text")
        if not isinstance(policy, Mapping):
            raise GitHubLifecycleError("GitHub release policy is required")
        with self.store.connect() as db:
            self._require_schema(db)
            row, data = self._binding(db, binding_id)
            path, inspection = self._current_git(data, require_clean=True)
            current = inspection["local"]
            remote = current.get("remote_identity")
            if not remote or data.get("local", {}).get("remote_identity") != remote:
                raise GitHubLifecycleError("current Git remote identity is missing or stale")
            self._allowed_repository(policy, remote)
            self._write_policy(policy, "release")
            command = self._validate_command_admission(db, row, policy, kind="release")
            if data.get("github", {}).get("state") != "merged" or data.get("github", {}).get("merged_commit") != current.get("commit"):
                raise GitHubLifecycleError("release requires a merged GitHub PR at the exact current commit")
            source_checks = self._policy_checks(path, policy.get("source_checks"), "source")
            release_checks = self._policy_checks(path, policy.get("release_checks"), "release")
            tag_code, tag_out, tag_error = self._git(path, "rev-parse", "--verify", f"refs/tags/{tag}")
            if tag_code == 0 and tag_out.strip() != current.get("commit"):
                raise GitHubLifecycleError("existing release tag points to another commit")
            if tag_code not in {0, 128}:
                raise GitHubLifecycleError(f"unable to inspect release tag: {tag_error or 'git tag check failed'}")
            fd, notes_path = tempfile.mkstemp(prefix=".prism-gh-release-notes-", dir=str(path.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="") as notes_file:
                    notes_file.write(notes)
                    notes_file.flush()
                    os.fsync(notes_file.fileno())
                os.chmod(notes_path, 0o600)
                self._mark_effect_submitted(command, "release")
                code, stdout, stderr = self._run(["gh", "release", "create", tag, "--repo", remote,
                                                  "--target", current["commit"], "--title", title,
                                                  "--notes-file", notes_path])
            finally:
                try:
                    os.unlink(notes_path)
                except FileNotFoundError:
                    pass
            if code != 0:
                raise GitHubLifecycleError(f"GitHub release failed: {stderr or 'unknown error'}", phase="post_effect")
            release_url = None
            url_match = re.search(r"https://github\.com/[^\s]+/releases/tag/[^\s]+", stdout or "")
            if url_match:
                release_url = url_match.group(0)
            data["github"].update({"state": "released", "release": {"tag": tag, "title": title,
                                    "url": release_url, "commit": current["commit"],
                                    "source_checks": source_checks, "release_checks": release_checks,
                                    "evidence_kind": "gh"}})
            data["acceptance"].update({"state": "released", "commit": current["commit"]})
            data["policy"] = {"writes_allowed": True, "command_id": command["command_id"],
                               "repository": remote, "action": command["action"],
                               "target_id": command["target_id"], "principal_id": command["principal_id"]}
            self._save(db, binding_id, data)
            return {"binding_id": binding_id, "project_id": row["project_id"], "tag": tag,
                    "commit": current["commit"], "url": release_url, "source_checks": source_checks,
                    "release_checks": release_checks, "status": "completed"}

    def checks(self, binding_id: str) -> dict[str, Any]:
        binding_id = _safe_id(binding_id, "binding_id")
        with self.store.connect() as db:
            self._require_schema(db)
            row, data = self._binding(db, binding_id)
            try:
                _, inspection = self._current_git(data, require_clean=True)
            except GitHubLifecycleError as error:
                data["acceptance"].update({"state": "invalidated", "reason": "current_git_unverified"})
                self._save(db, binding_id, data)
                return {"binding_id": binding_id, "state": "invalidated", "passed": False,
                        "reason": "current_git_unverified", "error": str(error), "evidence_kind": "local"}
            current_local = inspection["local"]
            commit = current_local.get("commit")
            expected = data.get("acceptance", {}).get("commit")
            if expected and commit != expected:
                result = {"binding_id": binding_id, "state": "invalidated", "passed": False,
                          "reason": "commit_changed", "commit": commit, "expected_commit": expected,
                          "evidence_kind": "local"}
                data["acceptance"].update({"state": "invalidated", "reason": "commit_changed"})
                self._save(db, binding_id, data)
                return result
            github = data.get("github", {})
            pull_request = github.get("pull_request") or {}
            if pull_request.get("headRefName") and pull_request.get("headRefName") != current_local.get("branch"):
                data["acceptance"].update({"state": "invalidated", "reason": "branch_changed"})
                self._save(db, binding_id, data)
                return {"binding_id": binding_id, "state": "invalidated", "passed": False,
                        "reason": "branch_changed", "commit": commit, "evidence_kind": "local"}
            if pull_request.get("headRefOid") and pull_request.get("headRefOid") != commit:
                data["acceptance"].update({"state": "invalidated", "reason": "remote_commit_changed"})
                self._save(db, binding_id, data)
                return {"binding_id": binding_id, "state": "invalidated", "passed": False,
                        "reason": "remote_commit_changed", "commit": commit, "evidence_kind": "local"}
            checks = github.get("checks") or []
            if not checks or not github.get("pull_request"):
                return {"binding_id": binding_id, "state": "unknown", "passed": False,
                        "reason": "github_checks_unavailable", "commit": commit, "evidence_kind": "none"}
            states = [_check_state(item) for item in checks if isinstance(item, Mapping)]
            required = data.get("policy", {}).get("required_checks") or []
            names = {str(item.get("name") or item.get("context")): _check_state(item) for item in checks if isinstance(item, Mapping)}
            missing = [name for name in required if name not in names]
            reviews = github.get("reviews") or []
            review_states = [str(item.get("state", "")).casefold() for item in reviews if isinstance(item, Mapping)]
            required_reviews = data.get("policy", {}).get("required_reviews", 0) or 0
            try:
                required_reviews = max(0, int(required_reviews))
            except (TypeError, ValueError):
                required_reviews = 0
            approved_reviews = sum(state in {"approved", "approve"} for state in review_states)
            reviews_missing = required_reviews > approved_reviews
            if any(state in _FAILURE for state in states) or "changes_requested" in review_states:
                state = "failed"
            elif any(state in _PENDING for state in states) or missing or reviews_missing:
                state = "pending"
            elif all(state in _SUCCESS for state in states):
                state = "passed"
            else:
                state = "unknown"
            fingerprint = _hash([commit, github.get("pull_request"), checks, github.get("reviews", [])])
            data["acceptance"].update({"state": "checks_passed" if state == "passed" else state,
                                        "commit": commit, "fingerprint": fingerprint})
            self._save(db, binding_id, data)
            return {"binding_id": binding_id, "state": state, "passed": state == "passed",
                    "missing": missing, "checks": checks, "fingerprint": fingerprint,
                    "commit": commit, "evidence_kind": github.get("evidence_kind", "fixture")}


__all__ = ["GitHubLifecycle", "GitHubLifecycleError"]
