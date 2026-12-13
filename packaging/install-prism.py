#!/usr/bin/env python3
"""Prepare a reviewable Prism candidate, LaunchAgent plist, and URL app.

The installer stages allowlisted source beside the existing state directory and
never invokes launchctl, stops a service, changes PATH, or installs a package.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import plistlib
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid
from typing import Any, Mapping, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
SERVICE_LABEL = "com.orchid-1.service"
DEFAULT_STATE_DIR = Path.home() / ".local" / "state" / "orchid-1"
DEFAULT_INSTALL_ROOT = Path.home() / ".local" / "share" / "prism"
DEFAULT_PLIST_PATH = Path.home() / "Library" / "LaunchAgents" / f"{SERVICE_LABEL}.plist"
DEFAULT_URL_HANDLER = DEFAULT_INSTALL_ROOT / "Prism URL Handler.app"
DEFAULT_SERVICE_PYTHON = sys.executable
DEFAULT_MCP_PYTHON = str(Path.home() / ".local/share/orchid-prism/mcp-runtime/bin/python")
PRODUCT_VERSIONS = {"orchid": "0.0.1", "prism": "0.0.1"}
BOOTSTRAP_FILES = ("updater.py", "prism_cli.py", "packaging/prism-launcher.py")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {name}")
    value = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(value)
    return value


INSTALLER = _module(Path(__file__).with_name("install-local-service.py"), "prism_local_installer")
RELEASE = _module(ROOT / "release.py", "prism_release")
from updater import UpdateError, Updater  # noqa: E402


def _canonical_path(value: Any, name: str, *, directory: bool = False) -> Path:
    if not isinstance(value, (str, Path)) or not str(value) or "\0" in str(value):
        raise ValueError(f"{name} is required")
    path = Path(value)
    if not path.is_absolute() or path.is_symlink():
        raise ValueError(f"{name} must be an absolute non-symlink path")
    try:
        resolved = path.resolve(strict=directory)
    except OSError as error:
        raise ValueError(f"{name} is unavailable") from error
    if resolved != path:
        raise ValueError(f"{name} must be canonical")
    if directory and not path.is_dir():
        raise ValueError(f"{name} must be a directory")
    return path


def _executable(value: Any, name: str) -> str:
    if not isinstance(value, (str, Path)) or not str(value) or "\0" in str(value):
        raise ValueError(f"{name} is required")
    path = Path(value)
    if not path.is_absolute() or not path.exists() or not os.access(path, os.X_OK):
        raise ValueError(f"{name} must be an absolute executable")
    target = path.resolve(strict=True)
    info = target.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink < 1:
        raise ValueError(f"{name} must resolve to a regular executable")
    return str(path)


def _revision(source_root: Path, supplied: Any = None) -> str:
    if supplied is not None:
        if not isinstance(supplied, str) or not supplied or "\0" in supplied or len(supplied) > 256:
            raise ValueError("revision must be a bounded non-empty string")
        return supplied
    if (source_root / '.git').exists():
        try:
            commit = subprocess.run(['git', '-C', str(source_root), 'rev-parse', '--verify', 'HEAD'],
                                    capture_output=True, text=True, timeout=5, check=False)
            status = subprocess.run(['git', '-C', str(source_root), 'status', '--porcelain', '--untracked-files=no'],
                                    capture_output=True, text=True, timeout=5, check=False)
            revision = commit.stdout.strip()
            if (commit.returncode == 0 and status.returncode == 0 and
                    re.fullmatch(r'[0-9a-f]{40,64}', revision)):
                return revision if not status.stdout.strip() else 'working-tree:' + revision
        except (OSError, subprocess.SubprocessError):
            pass
    head = source_root / '.git' / 'HEAD'
    if head.is_file() and not head.is_symlink():
        try:
            value = head.read_text(encoding="utf-8").strip()
            if value and "\n" not in value and "\r" not in value:
                return "working-tree:" + value
        except OSError:
            pass
    return "working-tree"


def _copy_allowlisted_source(source_root: Path, destination: Path, files: Sequence[str] | None = None) -> list[str]:
    allowlist = tuple(files or RELEASE.DEFAULT_REPO_ALLOWLIST)
    copied: list[str] = []
    for relative in allowlist:
        source = source_root / relative
        if not source.is_file():
            continue
        rel = Path(relative)
        RELEASE.validate_selected_file(source_root, rel, 64 * 1024 * 1024, set())
        target = destination / rel
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        shutil.copyfile(source, target, follow_symlinks=False)
        os.chmod(target, stat.S_IMODE(source.stat().st_mode))
        copied.append(rel.as_posix())
    required = {"service.py", "orchid_mcp.py", "updater.py"}
    if not required.issubset(copied):
        raise ValueError(f"candidate allowlist is missing required files: {sorted(required - set(copied))}")
    return copied


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(64 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _materialize_bootstrap(install_root: Path, version: str, candidate_path: Path) -> Path:
    """Create an immutable launcher bootstrap independent of the source checkout."""
    target = install_root / "bootstrap" / version
    expected = {relative: candidate_path / relative for relative in BOOTSTRAP_FILES}
    for relative, source in expected.items():
        if source.is_symlink() or not source.is_file():
            raise UpdateError(f"candidate bootstrap file is missing: {relative}")
    if target.exists():
        if target.is_symlink() or not target.is_dir():
            raise UpdateError("bootstrap version path is unsafe")
        for relative, source in expected.items():
            existing = target / relative
            if (existing.is_symlink() or not existing.is_file() or
                    existing.stat().st_nlink != 1 or _sha256_file(existing) != _sha256_file(source)):
                raise UpdateError("bootstrap version already exists with different content")
        return target

    parent = target.parent
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(parent, 0o700)
    temporary = parent / f".{version}.{uuid.uuid4().hex}.tmp"
    temporary.mkdir(mode=0o700)
    try:
        for relative, source in expected.items():
            destination = temporary / relative
            destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            shutil.copyfile(source, destination, follow_symlinks=False)
            os.chmod(destination, stat.S_IMODE(source.stat().st_mode))
        os.replace(temporary, target)
        return target
    except BaseException:
        if temporary.exists():
            shutil.rmtree(temporary, ignore_errors=True)
        raise


def _set_current_bootstrap(install_root: Path, bootstrap: Path) -> str | None:
    """Atomically retarget the mutable plugin entrypoint to an immutable bootstrap."""
    link = install_root / 'bootstrap' / 'current'
    previous = None
    if link.exists() or link.is_symlink():
        if not link.is_symlink():
            raise UpdateError('current bootstrap entrypoint is not a symlink')
        previous = os.readlink(link)
        if previous != Path(previous).name or previous in {'.', '..'}:
            raise UpdateError('current bootstrap link escapes managed versions')
    temporary = link.with_name(f'.current.{uuid.uuid4().hex}.tmp')
    os.symlink(bootstrap.name, temporary)
    try:
        os.replace(temporary, link)
    finally:
        if temporary.is_symlink():
            temporary.unlink()
    return previous


def _restore_current_bootstrap(install_root: Path, previous: str | None,
                               expected_version: str) -> None:
    link = install_root / 'bootstrap' / 'current'
    if not link.is_symlink() or os.readlink(link) != expected_version:
        raise UpdateError('current bootstrap changed during activation rollback')
    if previous is None:
        link.unlink()
        return
    temporary = link.with_name(f'.current.restore.{uuid.uuid4().hex}.tmp')
    os.symlink(previous, temporary)
    try:
        os.replace(temporary, link)
    finally:
        if temporary.is_symlink():
            temporary.unlink()


def _read_validation_receipt(path_value: Any, *, version: str, source_hash: str,
                             expected_hash: str | None = None) -> dict[str, Any]:
    if not isinstance(path_value, (str, Path)) or not str(path_value):
        raise UpdateError("--validation-receipt is required for --activate")
    path = Path(path_value)
    if (not path.is_absolute() or path.is_symlink() or not path.is_file() or
            path.resolve(strict=True) != path):
        raise UpdateError("validation receipt must be a canonical regular file")
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise UpdateError("validation receipt must be a unique regular file")
    digest = _sha256_file(path)
    if expected_hash is not None and (not _SHA256_RE.fullmatch(expected_hash) or digest != expected_hash):
        raise UpdateError("validation receipt hash does not match")
    try:
        receipt = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise UpdateError("validation receipt is invalid JSON") from error
    if not isinstance(receipt, dict) or receipt.get("candidate_version") != version:
        raise UpdateError("validation receipt candidate version does not match")
    if receipt.get("source_hash") != source_hash or receipt.get("status") != "verified":
        raise UpdateError("validation receipt does not prove this candidate")
    checks = receipt.get("checks")
    if not isinstance(checks, dict) or not (
            checks.get("verified") is True or checks.get("passed") is True or
            str(checks.get("state", checks.get("status", ""))).casefold() in
            {"verified", "passed", "pass", "success"}):
        raise UpdateError("validation receipt checks are not verified")
    return {"path": path, "sha256": digest, "receipt": receipt, "checks": checks}


def render_prism_plist(source_root: Path, state_dir: Path, policy_file: Path,
                       launcher_path: Path, service_python: str) -> bytes:
    logs = state_dir / "logs"
    data = {
        "Label": SERVICE_LABEL,
        "ProgramArguments": [service_python, str(launcher_path), "--mode", "service",
                              "--state-dir", str(state_dir), "--policy-file", str(policy_file),
                              "--service-python", service_python],
        "RunAtLoad": True,
        "KeepAlive": False,
        "StandardOutPath": str(logs / "stdout.log"),
        "StandardErrorPath": str(logs / "stderr.log"),
        "WorkingDirectory": str(source_root),
        "EnvironmentVariables": {"HOME": str(Path.home()), "PYTHONDONTWRITEBYTECODE": "1"},
    }
    INSTALLER.validate_plist_dict(data)
    return plistlib.dumps(data)


def _backup_tree(source: Path, backup_dir: Path) -> Path:
    if source.is_symlink() or not source.is_dir():
        raise ValueError("existing URL handler must be a real directory")
    if any(item.is_symlink() for item in source.rglob("*")):
        raise ValueError("existing URL handler cannot contain symlinks")
    backup_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(backup_dir, 0o700)
    target = backup_dir / f"{source.name}.{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S%f')}"
    shutil.copytree(source, target, symlinks=False)
    return target


def _apple_script(service_python: str, cli_path: Path, state_dir: Path) -> str:
    command = (f"{shlex.quote(service_python)} {shlex.quote(str(cli_path))} "
               f"--state-dir {shlex.quote(str(state_dir))} open ")
    # The URL is passed as an AppleScript quoted shell argument.  The CLI then
    # performs the canonical UUID/URI check before calling the local service.
    return "on open location theURL\n" \
           f"    do shell script {json.dumps(command)} & quoted form of theURL\n" \
           "end open location\n"


def _write_info(app: Path, executable: str, *, supports_url: bool) -> None:
    info = {
        "CFBundleDevelopmentRegion": "en",
        "CFBundleExecutable": executable,
        "CFBundleIdentifier": "local.prism.url-handler",
        "CFBundleName": "Prism URL Handler",
        "CFBundlePackageType": "APPL",
        "CFBundleShortVersionString": PRODUCT_VERSIONS["prism"],
        "CFBundleVersion": PRODUCT_VERSIONS["prism"],
        "CFBundleURLTypes": ([{
            "CFBundleURLName": "Prism project",
            "CFBundleURLSchemes": ["prism"],
        }] if supports_url else []),
    }
    (app / "Contents" / "Info.plist").write_bytes(plistlib.dumps(info))


def build_url_handler(app_path: Any, *, cli_path: Path, state_dir: Path,
                      service_python: str, backup_dir: Path | None = None,
                      use_osacompile: bool | None = None,
                      require_native: bool = False) -> dict[str, Any]:
    target = _canonical_path(app_path, "URL handler app")
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if target.exists() and not target.is_dir():
        raise ValueError("URL handler target must be a directory")
    if target.exists() and target.is_symlink():
        raise ValueError("URL handler target cannot be a symlink")
    temporary = target.parent / f".{target.stem}.{uuid.uuid4().hex}.tmp.app"
    work = target.parent / f".{target.name}.{uuid.uuid4().hex}.work"
    work.mkdir(mode=0o700)
    try:
        compiled = bool(shutil.which("osacompile")) if use_osacompile is None else use_osacompile
        if require_native and not compiled:
            raise RuntimeError("native prism:// URL handling requires macOS osacompile")
        executable = "PrismURLHandler"
        if compiled:
            script = work / "open-location.applescript"
            script.write_text(_apple_script(service_python, cli_path, state_dir), encoding="utf-8")
            subprocess.run([shutil.which("osacompile") or "osacompile", "-o", str(temporary), str(script)],
                           check=True, capture_output=True, text=True)
            macos = temporary / "Contents" / "MacOS"
            executables = sorted(path.name for path in macos.iterdir() if path.is_file()) if macos.is_dir() else []
            if executables:
                executable = executables[0]
            signature = temporary / "Contents" / "_CodeSignature"
            if signature.exists():
                shutil.rmtree(signature)
        else:
            temporary.mkdir(mode=0o700)
            macos = temporary / "Contents" / "MacOS"
            macos.mkdir(mode=0o755, parents=True, exist_ok=True)
            handler = macos / executable
            command = ("#!/bin/sh\nset -eu\nexec " + shlex.quote(service_python) + " " +
                       shlex.quote(str(cli_path)) + " --state-dir " + shlex.quote(str(state_dir)) +
                       " open \"$1\"\n")
            handler.write_text(command, encoding="utf-8")
            os.chmod(handler, 0o755)
        _write_info(temporary, executable, supports_url=compiled)
        backup = None
        replaced_existing = False
        if target.exists():
            if backup_dir is None:
                raise RuntimeError("URL handler exists; backup_dir is required before replacement")
            backup = _backup_tree(target, backup_dir)
            shutil.rmtree(target)
            replaced_existing = True
        try:
            os.replace(temporary, target)
        except BaseException:
            if replaced_existing and backup is not None and not target.exists():
                shutil.copytree(backup, target, symlinks=False)
            raise
        return {"path": target, "backup": backup, "compiled": compiled,
                "supported": compiled}
    except BaseException:
        if temporary.exists():
            shutil.rmtree(temporary, ignore_errors=True)
        raise
    finally:
        if work.exists():
            shutil.rmtree(work, ignore_errors=True)


def _stage_root(install_root: Path, version: str) -> Path:
    target = install_root / "staged" / version
    if target.exists() and (target.is_symlink() or not target.is_dir()):
        raise UpdateError("staged entrypoint directory is unsafe")
    target.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(target, 0o700)
    return target


def _stage_plist(path: Path, content: bytes) -> tuple[Path, None]:
    if path.exists():
        if path.is_symlink() or not path.is_file() or path.read_bytes() != content:
            raise UpdateError("staged plist already exists with different content")
        return path, None
    written, backup = INSTALLER.write_plist_atomic(path, content)
    if backup is not None:
        raise UpdateError("new staged plist unexpectedly has a backup")
    return written, None


def _stage_url_handler(path: Path, *, cli_path: Path, state_dir: Path,
                       service_python: str, use_osacompile: bool | None,
                       require_native: bool) -> dict[str, Any]:
    if path.exists():
        if path.is_symlink() or not path.is_dir():
            raise UpdateError("staged URL handler already exists with unsafe type")
        info_path = path / "Contents" / "Info.plist"
        if info_path.is_symlink() or not info_path.is_file():
            raise UpdateError("staged URL handler is incomplete")
        try:
            info = plistlib.loads(info_path.read_bytes())
        except (OSError, plistlib.InvalidFileException, ValueError) as error:
            raise UpdateError("staged URL handler metadata is invalid") from error
        supported = bool(info.get("CFBundleURLTypes")) if isinstance(info, Mapping) else False
        if require_native and not supported:
            raise RuntimeError("native prism:// URL handling requires macOS osacompile")
        return {"path": path, "backup": None, "compiled": supported, "supported": supported}
    return build_url_handler(path, cli_path=cli_path, state_dir=state_dir,
                             service_python=service_python, use_osacompile=use_osacompile,
                             require_native=require_native)


def _restore_plist(path: Path, backup: Path | None, *, previous: bytes | None,
                   existed: bool) -> None:
    if backup is not None or previous is not None:
        temporary = path.with_name(f'.{path.name}.{uuid.uuid4().hex}.restore')
        try:
            if backup is not None:
                shutil.copyfile(backup, temporary, follow_symlinks=False)
            else:
                temporary.write_bytes(previous)
            os.chmod(temporary, 0o600)
            os.replace(temporary, path)
        finally:
            if temporary.exists():
                temporary.unlink()
    elif not existed and (path.exists() or path.is_symlink()):
        path.unlink()


def _restore_url_handler(result: Mapping[str, Any] | None) -> None:
    if not isinstance(result, Mapping):
        return
    path = Path(result["path"])
    backup = result.get("backup")
    if path.exists() or path.is_symlink():
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()
    if backup is not None:
        shutil.copytree(Path(backup), path, symlinks=False)


def _restore_promoted_pointer(updater: Updater, previous: Mapping[str, Any] | None,
                              promotion: Mapping[str, Any] | None) -> None:
    if not isinstance(promotion, Mapping) or promotion.get("state") != "promoted":
        return
    if previous is None:
        if updater.active_pointer.exists() or updater.active_pointer.is_symlink():
            updater.active_pointer.unlink()
        return
    previous_updater = Updater(updater.state_dir, schema_version=previous["schema_version"],
                               runtime=updater.runtime, product_versions=updater.product_versions)
    previous_updater.rollback(target_version=str(previous["version"]))


def install(*, source_root: Any, state_dir: Any, install_root: Any,
            version: str, plist_path: Any, url_handler: Any,
            service_python: Any = DEFAULT_SERVICE_PYTHON,
            mcp_python: Any = DEFAULT_MCP_PYTHON,
            backup_dir: Any | None = None, activate: bool = False,
            revision: Any = None, allowlist: Sequence[str] | None = None,
            use_osacompile: bool | None = None,
            require_native_url: bool = True,
            validation_receipt: Any | None = None,
            validation_receipt_sha256: str | None = None) -> dict[str, Any]:
    source = _canonical_path(source_root, "source root", directory=True)
    root = _canonical_path(install_root, "install root")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    if root.resolve() != root:
        raise ValueError("install root must be canonical")
    state = _canonical_path(state_dir, "state directory")
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(state, 0o700)
    service = _executable(service_python, "service Python")
    mcp = _executable(mcp_python, "MCP Python")
    plist = _canonical_path(plist_path, "plist path")
    app = _canonical_path(url_handler, "URL handler app")
    backup = _canonical_path(backup_dir, "backup directory") if backup_dir is not None else root / "backups"
    backup.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(backup, 0o700)
    policy, policy_created = INSTALLER.ensure_policy(state, backup_dir=backup)
    launcher = source / "packaging" / "prism-launcher.py"
    cli = source / "prism_cli.py"
    if launcher.is_symlink() or not launcher.is_file() or cli.is_symlink() or not cli.is_file():
        raise ValueError("Prism launcher and CLI must be regular source files")
    runtime = {"python": f"{sys.version_info.major}.{sys.version_info.minor}"}
    updater = Updater(state, schema_version=6, runtime=runtime, product_versions=PRODUCT_VERSIONS)
    with tempfile.TemporaryDirectory(prefix=".prism-candidate-", dir=str(root.parent)) as temporary:
        candidate_source = Path(temporary) / "source"
        candidate_source.mkdir(mode=0o700)
        copied = _copy_allowlisted_source(source, candidate_source, allowlist)
        staged = updater.stage_candidate(
            candidate_source, version,
            provenance={"source": str(source), "revision": _revision(source, revision)},
            runtime=runtime, product_versions=PRODUCT_VERSIONS,
            schema_version=6, checks={"state": "staged", "content_hash": "verified", "files": len(copied)},
        )
    candidate_path = Path(staged["path"])
    bootstrap = _materialize_bootstrap(root, staged["candidate_version"], candidate_path)
    version = staged["candidate_version"]
    staged_root = _stage_root(root, version)
    staged_plist = staged_root / "LaunchAgents" / plist.name
    staged_app = staged_root / app.name
    receipt = None
    if activate:
        receipt = _read_validation_receipt(
            validation_receipt, version=staged["candidate_version"],
            source_hash=staged["source_hash"], expected_hash=validation_receipt_sha256,
        )
    bootstrap_launcher = bootstrap / "packaging" / "prism-launcher.py"
    bootstrap_cli = bootstrap / "prism_cli.py"
    plist_bytes = render_prism_plist(bootstrap, state, policy, bootstrap_launcher, service)
    staged_plist_result, _ = _stage_plist(staged_plist, plist_bytes)
    staged_app_result = _stage_url_handler(
        staged_app, cli_path=bootstrap_cli, state_dir=state, service_python=service,
        use_osacompile=use_osacompile, require_native=require_native_url,
    )
    promoted = None
    written_plist = staged_plist_result
    plist_backup = None
    app_result = dict(staged_app_result)
    if activate:
        previous = updater.active()
        plist_existed = plist.exists() or plist.is_symlink()
        plist_before = plist.read_bytes() if plist.is_file() and not plist.is_symlink() else None
        previous_link = _set_current_bootstrap(root, bootstrap)
        try:
            promoted = updater.promote(version, checks=receipt["checks"])
        except BaseException:
            _restore_current_bootstrap(root, previous_link, version)
            raise
        written_plist = plist
        app_result = None
        try:
            written_plist, plist_backup = INSTALLER.write_plist_atomic(plist, plist_bytes, backup_dir=backup)
            app_result = build_url_handler(
                app, cli_path=bootstrap_cli, state_dir=state, service_python=service,
                backup_dir=backup, use_osacompile=use_osacompile,
                require_native=require_native_url,
            )
        except BaseException as error:
            try:
                _restore_plist(plist, plist_backup, previous=plist_before, existed=plist_existed)
                _restore_url_handler(app_result)
                _restore_promoted_pointer(updater, previous, promoted)
                _restore_current_bootstrap(root, previous_link, version)
            except BaseException as rollback_error:
                raise UpdateError(f"activation host write failed and rollback failed: {rollback_error}") from error
            raise
    requested_paths = {"plist": plist, "url_handler": app}
    staged_paths = {"plist": staged_plist_result, "url_handler": Path(staged_app_result["path"])}
    return {
        "state_dir": state, "install_root": root, "policy_file": policy,
        "policy_created": policy_created, "candidate": staged, "promoted": promoted,
        "bootstrap": bootstrap, "validation_receipt": receipt,
        "plist_path": written_plist, "plist_backup": plist_backup,
        "url_handler": app_result, "service_python": service, "mcp_python": mcp,
        "staged_plist_path": staged_paths["plist"], "staged_url_handler": staged_paths["url_handler"],
        "requested_plist_path": requested_paths["plist"], "requested_url_handler": requested_paths["url_handler"],
        "staged_paths": staged_paths, "requested_paths": requested_paths,
        "activation_required": not activate,
    }


install_prism = install


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, required=True)
    parser.add_argument("--state-dir", type=Path, default=DEFAULT_STATE_DIR)
    parser.add_argument("--install-root", type=Path, default=DEFAULT_INSTALL_ROOT)
    parser.add_argument("--version", "--candidate-version", dest="version", required=True)
    parser.add_argument("--plist-path", type=Path, default=DEFAULT_PLIST_PATH)
    parser.add_argument("--url-handler", type=Path, default=DEFAULT_URL_HANDLER)
    parser.add_argument("--backup-dir", type=Path)
    parser.add_argument("--service-python", default=DEFAULT_SERVICE_PYTHON)
    parser.add_argument("--mcp-python", default=DEFAULT_MCP_PYTHON)
    parser.add_argument("--revision")
    parser.add_argument("--validation-receipt", type=Path)
    parser.add_argument("--validation-receipt-sha256")
    parser.add_argument("--activate", action="store_true")
    parser.add_argument("--without-osacompile", action="store_true")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    try:
        args = parse_args(argv)
        result = install(
            source_root=args.source_root, state_dir=args.state_dir, install_root=args.install_root,
            version=args.version, plist_path=args.plist_path, url_handler=args.url_handler,
            service_python=args.service_python, mcp_python=args.mcp_python,
            backup_dir=args.backup_dir, activate=args.activate, revision=args.revision,
            use_osacompile=False if args.without_osacompile else None,
            require_native_url=not args.without_osacompile,
            validation_receipt=args.validation_receipt,
            validation_receipt_sha256=args.validation_receipt_sha256,
        )
        output = {
            "candidate_version": result["candidate"]["candidate_version"],
            "candidate_path": result["candidate"]["path"],
            "active": result["promoted"],
            "plist_path": str(result["plist_path"]),
            "url_handler": str(result["url_handler"]["path"]),
            "url_handler_supported": result["url_handler"]["supported"],
            "policy_file": str(result["policy_file"]),
            "bootstrap": str(result["bootstrap"]),
            "launchctl": "not executed",
            "mcp_command": [result["mcp_python"], str(result["bootstrap"] / "prism_cli.py"),
                             "--state-dir", str(result["state_dir"]), "mcp",
                             "--mcp-python", result["mcp_python"]],
        }
        print(json.dumps(output, ensure_ascii=False, sort_keys=True))
        return 0
    except Exception as error:
        print(f"Prism install error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
