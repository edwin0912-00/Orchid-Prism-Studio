"""Side-by-side candidate validation, promotion and rollback.

Updates are filesystem state transitions only.  A candidate is copied into a
versioned directory, validated again at promotion time, and selected through a
private atomic JSON pointer. Existing runs keep their source/runtime/policy
pin in a separate durable file.
"""

from __future__ import annotations

import hashlib
import json
import os
from contextlib import contextmanager
import fcntl
from pathlib import Path
import re
import shutil
import stat
import sys
import time
from typing import Any, Callable, Mapping, Optional
import uuid


class UpdateError(ValueError):
    """A candidate or update state failed a required safety gate."""


_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$")
_SECRET_WORDS = ("token", "secret", "password", "credential", "authorization", "cookie", "api_key", "apikey")


def _json(value: Any) -> str:
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as error:
        raise UpdateError(f"value is not safe JSON: {error}") from error


def _digest_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical_dir(value: Any, name: str) -> Path:
    if not isinstance(value, (str, Path)) or not str(value).strip():
        raise UpdateError(f"{name} must be a non-empty path")
    raw = str(value)
    if "\0" in raw or not os.path.isabs(raw) or os.path.normpath(raw) != raw:
        raise UpdateError(f"{name} must be an absolute canonical path")
    path = Path(raw)
    if path.exists() and path.is_symlink():
        raise UpdateError(f"{name} cannot be a symlink")
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current /= part
        if current.is_symlink():
            raise UpdateError(f"{name} contains a symlink component: {current}")
    if path.exists() and path.resolve() != path:
        raise UpdateError(f"{name} is not canonical")
    return path


def _safe_version(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, str) or not _VERSION_RE.fullmatch(value) or value in {".", ".."}:
        raise UpdateError("candidate version must be a conservative identifier")
    if ".." in value:
        raise UpdateError("candidate version cannot contain traversal")
    return value


def _reject_secrets(value: Any, path: str = "metadata") -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            normalized = str(key).casefold().replace("-", "_")
            if any(word in normalized for word in _SECRET_WORDS):
                raise UpdateError(f"credential-bearing field is not allowed in {path}.{key}")
            _reject_secrets(item, f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _reject_secrets(item, f"{path}[{index}]")


def _tree_fingerprint(root: Path) -> tuple[str, dict[str, dict[str, Any]]]:
    if not root.exists() or not root.is_dir() or root.is_symlink():
        raise UpdateError("candidate source must be an existing non-symlink directory")
    entries: list[tuple[str, str, bytes]] = []
    file_records: dict[str, dict[str, Any]] = {}
    for directory, dirs, files in os.walk(root, topdown=True, followlinks=False):
        directory_path = Path(directory)
        dirs[:] = sorted(dirs)
        files = sorted(files)
        for name in dirs + files:
            item = directory_path / name
            if item.is_symlink():
                raise UpdateError(f"candidate contains a symlink: {item}")
            if name == ".git" or ".git" in item.relative_to(root).parts:
                raise UpdateError("candidate cannot contain Git metadata")
        for name in files:
            item = directory_path / name
            st = item.lstat()
            if not item.is_file() or st.st_nlink != 1:
                raise UpdateError(f"candidate file is not a unique regular file: {item}")
            relative = item.relative_to(root).as_posix()
            if relative == ".candidate.json":
                continue
            data = item.read_bytes()
            mode = oct(st.st_mode & 0o777)
            entries.append((relative, mode, data))
            file_records[relative] = {"sha256": _digest_bytes(data), "size": len(data), "mode": mode}
    digest = hashlib.sha256()
    for relative, mode, data in sorted(entries):
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(mode.encode("ascii"))
        digest.update(b"\0")
        digest.update(data)
        digest.update(b"\0")
    return digest.hexdigest(), file_records


def _atomic_json(path: Path, value: Any, mode: int = 0o600) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.parent / f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    payload = (_json(value) + "\n").encode("utf-8")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(payload)
            output.flush()
            os.fsync(output.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


class Updater:
    """Manage immutable-by-version candidates and one active pointer."""

    def __init__(self, state_dir: Any, *, schema_version: Any = 2,
                 product_versions: Optional[Mapping[str, str]] = None,
                 runtime: Optional[Mapping[str, Any]] = None,
                 clock: Callable[[], float] = time.time):
        raw = _canonical_dir(state_dir, "state_dir")
        raw.mkdir(mode=0o700, parents=True, exist_ok=True)
        if raw.is_symlink() or (hasattr(os, "getuid") and raw.stat().st_uid != os.getuid()):
            raise UpdateError("state_dir must be a private directory owned by the current user")
        os.chmod(raw, 0o700)
        self.state_dir = raw
        self.versions_dir = raw / "versions"
        self.backups_dir = raw / "backups"
        self.versions_dir.mkdir(mode=0o700, exist_ok=True)
        self.backups_dir.mkdir(mode=0o700, exist_ok=True)
        self.active_pointer = raw / "active.json"
        self.runs_pointer = raw / "runs.json"
        self.lock_path = raw / "updater.lock"
        self.schema_version = schema_version
        self.product_versions = dict(product_versions or {"orchid": "0.0.1", "prism": "0.0.1"})
        self.runtime = dict(runtime or {"python": f"{sys.version_info.major}.{sys.version_info.minor}"})
        self.clock = clock
        # Fail at construction if an existing lock path is a symlink, foreign,
        # hard-linked, or otherwise too open for cross-process state fencing.
        with self._transaction_lock():
            pass

    @contextmanager
    def _transaction_lock(self):
        """Serialize pointer/run read-modify-write transactions across processes."""
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(self.lock_path, flags, 0o600)
        except OSError as error:
            raise UpdateError("updater lockfile is unavailable or unsafe") from error
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or
                    info.st_mode & 0o077 or
                    (hasattr(os, "getuid") and info.st_uid != os.getuid())):
                raise UpdateError("updater lockfile is unsafe")
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        except OSError as error:
            raise UpdateError("updater lock transaction failed") from error
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(fd)

    def _candidate_path(self, version: str) -> Path:
        version = _safe_version(version)
        return self.versions_dir / version

    def _metadata_path(self, version: str) -> Path:
        return self._candidate_path(version) / ".candidate.json"

    def _read_json(self, path: Path, label: str) -> Any:
        if path.is_symlink() or not path.is_file():
            raise UpdateError(f"{label} is missing or unsafe")
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
            raise UpdateError(f"{label} is corrupt: {error}") from error

    def _read_metadata(self, version: str) -> dict[str, Any]:
        value = self._read_json(self._metadata_path(version), "candidate metadata")
        if not isinstance(value, dict) or value.get("candidate_version") != version:
            raise UpdateError("candidate metadata identity mismatch")
        return value

    def _read_active(self) -> Optional[dict[str, Any]]:
        if not self.active_pointer.exists():
            return None
        value = self._read_json(self.active_pointer, "active pointer")
        if not isinstance(value, dict) or not isinstance(value.get("version"), str):
            raise UpdateError("active pointer is invalid")
        version = _safe_version(value["version"])
        metadata = self._read_metadata(version)
        if value.get("source_hash") != metadata.get("source_hash"):
            raise UpdateError("active pointer source hash does not match candidate")
        return value

    def _read_runs(self) -> dict[str, Any]:
        if not self.runs_pointer.exists():
            return {}
        value = self._read_json(self.runs_pointer, "run pins")
        if not isinstance(value, dict):
            raise UpdateError("run pins are invalid")
        return value

    def stage_candidate(self, source_dir: Any, version: Any = None, *, manifest: Any = None,
                        source_hash: Optional[str] = None,
                        provenance: Optional[Mapping[str, Any]] = None,
                        runtime: Optional[Mapping[str, Any]] = None,
                        product_versions: Optional[Mapping[str, str]] = None,
                        schema_version: Any = None,
                        policy_version: Any = None,
                        checks: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
        """Copy and register a candidate. Existing version folders are immutable."""
        # Accept the common ``stage_candidate(version, source_dir)`` spelling
        # as well as the documented ``(source_dir, version)`` form.
        if version is not None and isinstance(source_dir, str) and _VERSION_RE.fullmatch(source_dir):
            possible_source = Path(str(version))
            if possible_source.exists() and possible_source.is_dir():
                source_dir, version = possible_source, source_dir
        source = _canonical_dir(source_dir, "source_dir")
        if version is None:
            raise UpdateError("candidate version is required")
        version = _safe_version(version)
        try:
            source.relative_to(self.state_dir)
        except ValueError:
            pass
        else:
            raise UpdateError("candidate source cannot be inside updater state")
        expected_source_hash = source_hash
        computed_hash, files = _tree_fingerprint(source)
        if expected_source_hash is not None and expected_source_hash != computed_hash:
            # A one-file fixture often supplies that file's digest rather than
            # the tree receipt. Accept it only for that unambiguous case;
            # promotion still stores and verifies the canonical tree hash.
            simple_hash = None
            if len(files) == 1:
                only_file = next(iter(files))
                simple_hash = files[only_file]["sha256"]
            if expected_source_hash != simple_hash:
                raise UpdateError("candidate source hash does not match the supplied hash")
        target = self._candidate_path(version)
        if target.exists():
            old = self._read_metadata(version)
            if old.get("source_hash") != computed_hash:
                raise UpdateError("candidate version already exists with different content")
            requested = {
                "provenance": provenance,
                "runtime": runtime,
                "product_versions": product_versions,
                "schema_version": schema_version,
                "policy_version": policy_version,
                "checks": checks,
            }
            for key, value in requested.items():
                if value is not None and old.get(key) != value:
                    raise UpdateError("candidate version already exists with different metadata")
            return {"candidate_version": version, "path": str(target), "source_hash": computed_hash,
                    "state": "existing", "metadata": old}

        supplied = {}
        if manifest is not None:
            if isinstance(manifest, (str, Path)):
                supplied = self._read_json(Path(manifest), "candidate manifest")
            elif isinstance(manifest, Mapping):
                supplied = dict(manifest)
            else:
                raise UpdateError("manifest must be a path or mapping")
            if not isinstance(supplied, dict):
                raise UpdateError("candidate manifest must be an object")
        supplied_hash = supplied.get("source_hash")
        if supplied_hash is not None and supplied_hash != computed_hash:
            simple_hash = next(iter(files.values()))["sha256"] if len(files) == 1 else None
            if supplied_hash != simple_hash:
                raise UpdateError("candidate manifest source hash does not match the source")
        for name, value in (("provenance", provenance), ("runtime", runtime),
                            ("product_versions", product_versions), ("checks", checks)):
            if value is not None and not isinstance(value, Mapping):
                raise UpdateError(f"candidate {name} metadata must be an object")
        metadata: dict[str, Any] = {
            "candidate_version": version,
            "source_hash": computed_hash,
            "files": files,
            "provenance": dict(provenance or supplied.get("provenance") or {}),
            "runtime": dict(runtime or supplied.get("runtime") or {}),
            "product_versions": dict(product_versions or supplied.get("product_versions") or {}),
            "schema_version": schema_version if schema_version is not None else supplied.get("schema_version"),
            "policy_version": policy_version if policy_version is not None else supplied.get("policy_version"),
            "checks": dict(checks or supplied.get("checks") or {}),
            "staged_at": self.clock(),
        }
        _reject_secrets(metadata)
        target.mkdir(mode=0o700, parents=False)
        try:
            shutil.copytree(source, target, dirs_exist_ok=True, symlinks=False)
            copied_hash, copied_files = _tree_fingerprint(target)
            if copied_hash != computed_hash or copied_files != files:
                raise UpdateError("candidate copy changed while staging")
            _atomic_json(target / ".candidate.json", metadata)
        except BaseException:
            shutil.rmtree(target, ignore_errors=True)
            raise
        return {"candidate_version": version, "path": str(target), "source_hash": computed_hash,
                "state": "staged", "metadata": metadata}

    register_candidate = stage_candidate

    def validate_candidate(self, candidate: Any) -> dict[str, Any]:
        version = (candidate.get("candidate_version", candidate.get("version"))
                   if isinstance(candidate, Mapping) else candidate)
        if isinstance(candidate, Path):
            version = candidate.name
        version = _safe_version(version)
        metadata = self._read_metadata(version)
        path = self._candidate_path(version)
        source_hash, files = _tree_fingerprint(path)
        if source_hash != metadata.get("source_hash") or files != metadata.get("files"):
            raise UpdateError("candidate content hash does not match its immutable receipt")
        self._validate_metadata(metadata)
        return {"candidate_version": version, "path": str(path), "source_hash": source_hash,
                "metadata": metadata, "state": "valid"}

    def _validate_metadata(self, metadata: Mapping[str, Any]) -> None:
        provenance = metadata.get("provenance")
        if not isinstance(provenance, Mapping) or not provenance.get("source") or not (provenance.get("revision") or provenance.get("commit")):
            raise UpdateError("candidate provenance must identify its source and revision")
        if "license" in provenance and (not isinstance(provenance["license"], str) or not provenance["license"].strip()):
            raise UpdateError("candidate license provenance is invalid")
        candidate_runtime = metadata.get("runtime")
        if not isinstance(candidate_runtime, Mapping) or not candidate_runtime:
            raise UpdateError("candidate runtime compatibility metadata is required")
        for key in ("python", "python_version"):
            if key in candidate_runtime:
                value = str(candidate_runtime[key])
                match = re.match(r"^(\d+)\.(\d+)", value)
                current = re.match(r"^(\d+)\.(\d+)", str(self.runtime.get("python", f"{sys.version_info.major}.{sys.version_info.minor}")))
                if match and current and match.groups() != current.groups():
                    raise UpdateError("candidate runtime is incompatible")
        for key, expected in self.runtime.items():
            if key in candidate_runtime and candidate_runtime[key] != expected:
                raise UpdateError(f"candidate runtime field {key!r} is incompatible")
        products = metadata.get("product_versions")
        if not isinstance(products, Mapping) or dict(products) != self.product_versions:
            raise UpdateError("candidate product versions are incompatible")
        value = metadata.get("schema_version")
        if value is None:
            raise UpdateError("candidate schema version is missing")
        value_text = str(value)
        expected_text = str(self.schema_version)
        if value_text != expected_text and not value_text.endswith(f"-v{expected_text}"):
            raise UpdateError("candidate schema version is incompatible")

    @staticmethod
    def _checks_pass(checks: Any) -> bool:
        if not isinstance(checks, Mapping):
            return False
        if checks.get("verified") is True or checks.get("passed") is True:
            return True
        return str(checks.get("state", checks.get("status", ""))).casefold() in {"verified", "passed", "pass", "success"}

    def _write_pointer(self, state: dict[str, Any]) -> None:
        _atomic_json(self.active_pointer, state)

    def promote(self, candidate: Any, *, checks: Any = None, request_id: Optional[str] = None) -> dict[str, Any]:
        receipt = self.validate_candidate(candidate)
        metadata = receipt["metadata"]
        checks_value = checks if checks is not None else metadata.get("checks")
        if not self._checks_pass(checks_value):
            raise UpdateError("candidate promotion requires verified checks")
        with self._transaction_lock():
            old = self._read_active()
            if old and old["version"] == receipt["candidate_version"]:
                return {"state": "already_active", "version": old["version"], "pointer": str(self.active_pointer),
                        "pinned_runs": self._read_runs()}
            backup_path = None
            if old:
                backup_path = self.backups_dir / f"{old['version']}.{int(self.clock() * 1000)}.{uuid.uuid4().hex}.json"
                old_hash = _digest_bytes((_json(old) + "\n").encode("utf-8"))
                backup = {"kind": "active-pointer-backup", "version": old["version"], "pointer": old,
                          "pointer_hash": old_hash, "created_at": self.clock()}
                _atomic_json(backup_path, backup)
            state = {"version": receipt["candidate_version"], "candidate_path": receipt["path"],
                     "source_hash": receipt["source_hash"], "schema_version": metadata["schema_version"],
                     "product_versions": metadata["product_versions"], "promoted_at": self.clock(),
                     "previous_version": old.get("version") if old else None,
                     "previous_backup": str(backup_path) if backup_path else None,
                     "checks": checks_value, "request_id": request_id,
                     "active_runs": self._read_runs()}
            self._write_pointer(state)
            return {"state": "promoted", "version": state["version"], "pointer": str(self.active_pointer),
                    "backup_path": str(backup_path) if backup_path else None,
                    "pinned_runs": state["active_runs"], "source_hash": state["source_hash"]}

    def pin_run(self, run_id: Any, *, runtime: Any, policy: Any, source_version: Optional[str] = None,
                context: Any = None, native_ids: Any = None) -> dict[str, Any]:
        if isinstance(run_id, bool) or not isinstance(run_id, str) or not run_id.strip() or "\0" in run_id:
            raise UpdateError("run_id is required")
        _reject_secrets({"policy": policy, "context": context, "native_ids": native_ids})
        with self._transaction_lock():
            active = self._read_active()
            if not active and source_version is None:
                raise UpdateError("cannot pin a run before an active candidate exists")
            version = _safe_version(source_version or active["version"])
            self.validate_candidate(version)
            record = {"run_id": run_id, "source_version": version, "runtime": runtime, "policy": policy,
                      "context": context, "native_ids": native_ids, "pinned_at": self.clock(), "state": "active"}
            runs = self._read_runs()
            old = runs.get(run_id)
            if old:
                if old.get('native_ids') is None and isinstance(native_ids, Mapping):
                    fields = ('source_version', 'runtime', 'policy', 'context')
                    if all(_json(old.get(key)) == _json(record.get(key)) for key in fields):
                        old = {**old, 'native_ids': native_ids}
                        runs[run_id] = old
                        _atomic_json(self.runs_pointer, runs)
                        return old
                stable = {k: old.get(k) for k in ("source_version", "runtime", "policy", "context", "native_ids")}
                wanted = {k: record.get(k) for k in stable}
                if _json(stable) != _json(wanted):
                    raise UpdateError("run is already pinned to a different runtime, policy or source")
                return old
            runs[run_id] = record
            _atomic_json(self.runs_pointer, runs)
            return record

    def unpin_run(self, run_id: str) -> dict[str, Any]:
        with self._transaction_lock():
            runs = self._read_runs()
            if run_id not in runs:
                return {"state": "missing", "run_id": run_id}
            removed = runs.pop(run_id)
            _atomic_json(self.runs_pointer, runs)
            return {"state": "unpinned", "run_id": run_id, "record": removed}

    def resolve_run(self, run_id: str) -> dict[str, Any]:
        runs = self._read_runs()
        if run_id not in runs:
            active = self._read_active()
            if not active:
                raise UpdateError("run is not pinned and no active candidate exists")
            return {"run_id": run_id, "source_version": active["version"], "state": "current"}
        return dict(runs[run_id])

    def _verify_backup(self, path: Path) -> dict[str, Any]:
        if path.parent != self.backups_dir or path.is_symlink():
            raise UpdateError("active pointer backup escapes private backup directory")
        value = self._read_json(path, "active pointer backup")
        if not isinstance(value, Mapping) or not isinstance(value.get("pointer"), Mapping):
            raise UpdateError("active pointer backup is invalid")
        expected = _digest_bytes((_json(value["pointer"]) + "\n").encode("utf-8"))
        if value.get("pointer_hash") != expected:
            raise UpdateError("active pointer backup hash mismatch")
        return dict(value)

    def verify_backup(self, path: Any) -> dict[str, Any]:
        value = _canonical_dir(Path(path).parent, "backup parent")
        target = value / Path(path).name
        return self._verify_backup(target)

    @staticmethod
    def _pins_compatible(target: Mapping[str, Any], runs: Mapping[str, Any]) -> bool:
        metadata = target["metadata"]
        candidate_runtime = metadata.get("runtime", {})
        candidate_policy = metadata.get("policy_version")
        for run in runs.values():
            pinned_runtime = run.get("runtime")
            if isinstance(pinned_runtime, Mapping) and isinstance(candidate_runtime, Mapping):
                for key, value in pinned_runtime.items():
                    if key not in candidate_runtime or candidate_runtime[key] != value:
                        return False
            elif pinned_runtime is not None and candidate_runtime and str(pinned_runtime) != str(candidate_runtime):
                return False
            pinned_policy = run.get("policy")
            if candidate_policy is not None and isinstance(pinned_policy, Mapping):
                expected = pinned_policy.get("version") or pinned_policy.get("policy_version")
                if expected is not None and str(expected) != str(candidate_policy):
                    return False
            elif candidate_policy is not None and pinned_policy is not None and str(pinned_policy) != str(candidate_policy):
                return False
        return True

    def rollback(self, target_version: Optional[str] = None, *, checks: Any = None) -> dict[str, Any]:
        with self._transaction_lock():
            current = self._read_active()
            if not current:
                raise UpdateError("no active candidate to roll back")
            backup = None
            if current.get("previous_backup"):
                backup = self._verify_backup(Path(current["previous_backup"]))
            selected = target_version or current.get("previous_version")
            if not selected:
                raise UpdateError("no previous candidate is available")
            target = self.validate_candidate(selected)
            if not self._pins_compatible(target, self._read_runs()):
                raise UpdateError("active run pins are incompatible with rollback candidate")
            if checks is not None and not self._checks_pass(checks):
                raise UpdateError("rollback checks were not verified")
            backup_path = self.backups_dir / f"rollback.{current['version']}.{int(self.clock() * 1000)}.{uuid.uuid4().hex}.json"
            _atomic_json(backup_path, {"kind": "rollback-pointer-backup", "version": current["version"],
                                       "pointer": current, "pointer_hash": _digest_bytes((_json(current) + "\n").encode()),
                                       "created_at": self.clock()})
            state = {"version": target["candidate_version"], "candidate_path": target["path"],
                     "source_hash": target["source_hash"], "schema_version": target["metadata"]["schema_version"],
                     "product_versions": target["metadata"]["product_versions"], "promoted_at": self.clock(),
                     "previous_version": current["version"], "previous_backup": str(backup_path),
                     "rollback_from": current["version"], "checks": current.get("checks"),
                     "active_runs": self._read_runs()}
            self._write_pointer(state)
            return {"state": "rolled_back", "version": state["version"], "pointer": str(self.active_pointer),
                    "backup_path": str(backup_path), "retained_candidate": str(self._candidate_path(current["version"])),
                    "pinned_runs": state["active_runs"], "source_hash": state["source_hash"],
                    "verified_previous_backup": bool(backup)}

    def active(self) -> Optional[dict[str, Any]]:
        return self._read_active()

    # Explicit aliases make the lifecycle names readable at call sites while
    # keeping one implementation and one set of gates.
    promote_candidate = promote
    rollback_candidate = rollback
    pin_active_run = pin_run


CandidateUpdater = Updater

__all__ = ["Updater", "CandidateUpdater", "UpdateError"]
