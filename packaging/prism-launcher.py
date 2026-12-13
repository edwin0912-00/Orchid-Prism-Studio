#!/usr/bin/env python3
"""Verify the active Prism candidate, then exec one native entrypoint.

This file is the stable LaunchAgent/MCP boundary.  It never imports a module
from the active candidate before ``Updater.validate_candidate`` succeeds.
"""

from __future__ import annotations

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
from typing import Any

sys.dont_write_bytecode = True
os.environ['PYTHONDONTWRITEBYTECODE'] = '1'

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from updater import UpdateError, Updater  # noqa: E402


DEFAULT_SERVICE_PYTHON = sys.executable
DEFAULT_MCP_PYTHON = str(Path.home() / ".local/share/orchid-prism/mcp-runtime/bin/python")


def _private_dir(value: Any, name: str) -> Path:
    if not isinstance(value, (str, Path)) or not str(value):
        raise UpdateError(f"{name} is required")
    path = Path(value)
    if not path.is_absolute() or "\0" in str(path) or path.is_symlink():
        raise UpdateError(f"{name} must be an absolute non-symlink path")
    try:
        resolved = path.resolve(strict=True)
    except OSError as error:
        raise UpdateError(f"{name} is unavailable") from error
    if resolved != path or not path.is_dir():
        raise UpdateError(f"{name} must be a canonical directory")
    info = path.stat()
    if info.st_mode & 0o077:
        raise UpdateError(f"{name} must be private")
    if hasattr(os, "getuid") and info.st_uid != os.getuid():
        raise UpdateError(f"{name} must be owned by the current user")
    return path


def _executable(value: Any, name: str) -> str:
    if not isinstance(value, (str, Path)) or not str(value) or "\0" in str(value):
        raise UpdateError(f"{name} is required")
    path = Path(value)
    if not path.is_absolute() or not path.exists() or not os.access(path, os.X_OK):
        raise UpdateError(f"{name} must be an absolute executable")
    if path.is_symlink():
        # The configured MCP path is a supported virtualenv symlink on macOS;
        # resolve it for validation while preserving the configured argv value.
        try:
            resolved = path.resolve(strict=True)
        except OSError as error:
            raise UpdateError(f"{name} is unavailable") from error
        if not resolved.is_file() or not os.access(resolved, os.X_OK):
            raise UpdateError(f"{name} is not an executable file")
    else:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise UpdateError(f"{name} must be a unique regular file")
    return str(path)


def _private_file(value: Any, name: str) -> Path:
    if not isinstance(value, (str, Path)) or not str(value) or "\0" in str(value):
        raise UpdateError(f"{name} is required")
    path = Path(value)
    if not path.is_absolute() or path.is_symlink() or not path.is_file():
        raise UpdateError(f"{name} must be an absolute regular file")
    try:
        if path.resolve(strict=True) != path:
            raise UpdateError(f"{name} must be canonical")
    except OSError as error:
        raise UpdateError(f"{name} is unavailable") from error
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & 0o077:
        raise UpdateError(f"{name} must be a private unique regular file")
    return path


def _candidate_file(root: Path, relative: str) -> Path:
    path = root / relative
    if path.is_symlink() or not path.is_file():
        raise UpdateError(f"active candidate is missing {relative}")
    try:
        if path.resolve(strict=True) != path:
            raise UpdateError(f"active candidate {relative} is not canonical")
    except OSError as error:
        raise UpdateError(f"active candidate {relative} is unavailable") from error
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise UpdateError(f"active candidate {relative} is not a unique regular file")
    return path


def resolve_active_candidate(state_dir: Any, *, required: tuple[str, ...] = ("service.py", "orchid_mcp.py")) -> dict[str, Any]:
    """Return a fully validated active candidate without importing it."""
    state = _private_dir(state_dir, "state directory")
    active = Updater(state).active()
    if not isinstance(active, dict):
        raise UpdateError("no active Prism candidate")
    schema = active.get("schema_version")
    if type(schema) is not int or schema not in (2, 3, 4, 5, 6):
        raise UpdateError("unsupported active candidate schema")
    database = state / "state.sqlite"
    if database.exists():
        _private_file(database, "Prism database")
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
            current_schema = connection.execute("PRAGMA user_version").fetchone()[0]
        if current_schema > schema or current_schema < 0:
            raise UpdateError("active candidate cannot read the current Prism database")
    updater = Updater(state, schema_version=schema)
    version = active.get("version")
    receipt = updater.validate_candidate(version)
    managed = state / "versions" / str(version)
    if managed.is_symlink() or not managed.is_dir():
        raise UpdateError("active candidate is not a managed directory")
    if managed.resolve(strict=True) != managed:
        raise UpdateError("active candidate path is not canonical")
    if active.get("candidate_path") != str(managed) or receipt.get("path") != str(managed):
        raise UpdateError("active pointer candidate path is not managed")
    files = {name: str(_candidate_file(managed, name)) for name in required}
    return {
        "version": version,
        "candidate_path": str(managed),
        "source_hash": receipt["source_hash"],
        "metadata": receipt["metadata"],
        "files": files,
    }


def exec_service(state_dir: Any, policy_file: Any, *, service_python: Any = DEFAULT_SERVICE_PYTHON) -> None:
    candidate = resolve_active_candidate(state_dir, required=("service.py",))
    state = _private_dir(state_dir, "state directory")
    policy = _private_file(policy_file, "policy file")
    python = _executable(service_python, "service Python")
    os.execv(python, [python, candidate["files"]["service.py"], "--prism",
                      "--state-dir", str(state), "--policy-file", str(policy)])


def exec_mcp(state_dir: Any, *, mcp_python: Any = DEFAULT_MCP_PYTHON) -> None:
    candidate = resolve_active_candidate(state_dir, required=("orchid_mcp.py",))
    state = _private_dir(state_dir, "state directory")
    python = _executable(mcp_python, "MCP Python")
    os.execv(python, [python, candidate["files"]["orchid_mcp.py"], "--state-dir",
                      str(state), "--product", "prism"])


verify_active_candidate = resolve_active_candidate
launch_service = exec_service
launch_mcp = exec_mcp


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("service", "mcp"), required=True)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--policy-file", type=Path)
    parser.add_argument("--service-python", default=DEFAULT_SERVICE_PYTHON)
    parser.add_argument("--mcp-python", default=DEFAULT_MCP_PYTHON)
    return parser.parse_args(argv)


def main(argv=None) -> int:
    try:
        args = parse_args(argv)
        if args.mode == "service":
            if args.policy_file is None:
                raise UpdateError("--policy-file is required for service mode")
            exec_service(args.state_dir, args.policy_file, service_python=args.service_python)
        else:
            exec_mcp(args.state_dir, mcp_python=args.mcp_python)
    except (UpdateError, OSError, ValueError) as error:
        print(json.dumps({"error": str(error)}, ensure_ascii=False), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
