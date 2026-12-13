#!/usr/bin/env python3
"""Local user LaunchAgent packager and installer for Orchid-1 service.

Packages com.orchid-1.service LaunchAgent for local user execution.
Standard library only; never invokes launchctl or modifies service state.
"""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import plistlib
import re
import shlex
import stat
import sys
import tempfile
from typing import Any, Dict, Optional, Tuple

SERVICE_LABEL = "com.orchid-1.service"
DEFAULT_POLICY = {"enabled": False, "monitor_enabled": False}
ENV_PATH = "/usr/bin/env"
APPLE_DTD_URL = "http://www.apple.com/DTDs/PropertyList-1.0.dtd"
APPLE_DTD_URL_HTTPS = "https://www.apple.com/DTDs/PropertyList-1.0.dtd"

# Forbidden patterns: credentials, remote endpoints, shell expansions
CREDENTIAL_PATTERN = re.compile(
    r"(?:access[-_]token|reviewer[-_]token|bearer\s+[a-f0-9]+|token_hex|api[-_]key|secret|password)",
    re.IGNORECASE,
)
REMOTE_URL_PATTERN = re.compile(
    r"(?:https?://|ftp://|wss?://)",
    re.IGNORECASE,
)
SHELL_EXPANSION_PATTERN = re.compile(r"(?:\$[A-Za-z0-9_]+|\$\{[^}]+\}|~)")


def _check_path(path: Path, *, leaf_may_be_missing: bool = True) -> None:
    if not path.is_absolute():
        raise ValueError(f"path must be absolute: {path}")
    current = Path(path.anchor)
    for index, part in enumerate(path.parts[1:], 1):
        current /= part
        if not (current.exists() or current.is_symlink()):
            if leaf_may_be_missing:
                return
            raise FileNotFoundError(f"path component missing: {current}")
        if current.is_symlink():
            raise ValueError(f"symlink path component refused: {current}")


def get_default_state_dir() -> Path:
    """Compute default state directory safely at runtime without shell env vars."""
    return Path.home() / ".local" / "state" / "orchid-1"


def get_default_plist_path() -> Path:
    """Compute default user LaunchAgent plist path at runtime."""
    return Path.home() / "Library" / "LaunchAgents" / f"{SERVICE_LABEL}.plist"


def get_default_template_path() -> Path:
    """Return path to packaged local-service.plist template."""
    return Path(__file__).resolve().parent / "local-service.plist"


def discover_python(python_bin: Optional[str] = None) -> str:
    """Discover python executable at runtime without hardcoding version or path."""
    exe = python_bin or sys.executable
    if not exe:
        raise ValueError("Cannot determine python executable path")
    path = Path(exe)
    if not path.is_absolute():
        raise ValueError(f"Python executable must be an absolute path: {exe}")
    if not path.exists():
        raise FileNotFoundError(f"Python executable does not exist: {exe}")
    if not os.access(str(path), os.X_OK):
        raise PermissionError(f"Python executable is not executable: {exe}")
    return str(path)


def validate_source_root(source_root_arg: str | Path) -> Path:
    """Validate source root directory and regular service.py file."""
    if not source_root_arg:
        raise ValueError("--source-root must be provided and non-empty")
    source_root = Path(source_root_arg)
    if not source_root.is_absolute():
        raise ValueError(f"--source-root must be an absolute path: {source_root}")
    if source_root.is_symlink():
        raise ValueError(f"--source-root must not be a symlink: {source_root}")
    if not source_root.is_dir():
        raise ValueError(f"--source-root must be an existing directory: {source_root}")
    _check_path(source_root, leaf_may_be_missing=False)

    service_path = source_root / "service.py"
    if not service_path.exists():
        raise ValueError(f"service.py not found in source-root: {service_path}")
    if service_path.is_symlink():
        raise ValueError(f"service.py must not be a symlink: {service_path}")
    st = service_path.lstat()
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"service.py must be a regular file: {service_path}")
    _check_path(service_path, leaf_may_be_missing=False)

    return source_root


def validate_forbidden_patterns(content: str, label: str = "content") -> None:
    """Assert content contains no credentials, remote endpoints, or shell expansions."""
    if SHELL_EXPANSION_PATTERN.search(content):
        raise ValueError(f"Forbidden shell variable expansion detected in {label}")
    if CREDENTIAL_PATTERN.search(content):
        raise ValueError(f"Forbidden credential pattern detected in {label}")

    # Remote URLs check: exclude standard Apple XML DOCTYPE DTD URL
    sanitized = content.replace(APPLE_DTD_URL, "").replace(APPLE_DTD_URL_HTTPS, "")
    if REMOTE_URL_PATTERN.search(sanitized):
        raise ValueError(f"Forbidden remote endpoint or URL detected in {label}")


def validate_plist_dict(data: Dict[str, Any]) -> None:
    """Recursively validate parsed plist structure and values."""
    def check_val(v: Any):
        if isinstance(v, str):
            if SHELL_EXPANSION_PATTERN.search(v):
                raise ValueError(f"Forbidden shell expansion in plist value: {v}")
            if REMOTE_URL_PATTERN.search(v):
                raise ValueError(f"Forbidden remote URL in plist value: {v}")
            if CREDENTIAL_PATTERN.search(v):
                raise ValueError(f"Forbidden credential in plist value: {v}")
        elif isinstance(v, list):
            for item in v:
                check_val(item)
        elif isinstance(v, dict):
            for key, val in v.items():
                if key in ("Sockets", "inetdCompatibility", "Port", "ListenStream"):
                    raise ValueError(f"Forbidden network listener key '{key}' in plist")
                check_val(val)

    check_val(data)


def validate_policy_file(policy_path: Path) -> Dict[str, Any]:
    """Validate policy file as trusted and config-owned before use."""
    if not policy_path.exists():
        raise FileNotFoundError(f"Policy file does not exist: {policy_path}")
    if policy_path.is_symlink():
        raise ValueError(f"Policy file must not be a symlink: {policy_path}")
    st = policy_path.lstat()
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"Policy file must be a regular file: {policy_path}")
    if st.st_uid != os.getuid():
        raise PermissionError(
            f"Policy file must be owned by current user (uid {os.getuid()}, got {st.st_uid})"
        )
    if st.st_mode & 0o077:
        raise PermissionError(
            f"Policy file permissions too open ({oct(st.st_mode)}): must be 0600"
        )
    if st.st_nlink != 1:
        raise ValueError(f"Policy file must not have hard links (nlink={st.st_nlink})")

    try:
        raw = policy_path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except Exception as exc:
        raise ValueError(f"Policy file contains invalid JSON: {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError(f"Policy file JSON must be an object, got {type(data).__name__}")
    return data


def ensure_state_dir(state_dir: Path) -> Path:
    """Create state directory and logs directory with mode 0700."""
    if not state_dir.is_absolute():
        raise ValueError(f"State directory must be an absolute path: {state_dir}")
    _check_path(state_dir)

    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if state_dir.is_symlink() or not state_dir.is_dir():
        raise ValueError(f"State directory must be a real directory: {state_dir}")
    os.chmod(state_dir, 0o700)

    logs_dir = state_dir / "logs"
    logs_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(logs_dir, 0o700)
    return state_dir


def backup_file(source_path: Path, backup_dir: Path) -> Path:
    """Back up exact existing bytes to backup directory, restricted to 0600."""
    if not source_path.exists() and not source_path.is_symlink():
        raise FileNotFoundError(f"Source file to back up does not exist: {source_path}")
    _check_path(source_path, leaf_may_be_missing=False)
    source_stat = source_path.lstat()
    if not stat.S_ISREG(source_stat.st_mode) or source_stat.st_nlink != 1:
        raise ValueError(f"Source file must be an unlinked regular file: {source_path}")
    if not backup_dir.is_absolute():
        raise ValueError(f"backup_dir must be absolute: {backup_dir}")
    _check_path(backup_dir)
    backup_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(backup_dir, 0o700)

    existing_bytes = source_path.read_bytes()
    dest_path = backup_dir / source_path.name
    if dest_path.exists():
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S%f")
        dest_path = backup_dir / f"{source_path.name}.{timestamp}"

    fd = os.open(dest_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(existing_bytes)
    except Exception:
        if dest_path.exists():
            dest_path.unlink()
        raise
    os.chmod(dest_path, 0o600)

    if dest_path.read_bytes() != existing_bytes:
        raise RuntimeError("Backup byte verification mismatch")
    return dest_path


def ensure_policy(
    state_dir: Path,
    backup_dir: Optional[Path] = None,
    policy_path: Optional[Path] = None,
    replace: bool = False,
) -> Tuple[Path, bool]:
    """Ensure trusted policy exists. Writes default only when absent; preserves existing operator policy."""
    target_policy = policy_path or (state_dir / "policy.json")
    if not target_policy.is_absolute():
        raise ValueError(f"Policy path must be absolute: {target_policy}")
    _check_path(target_policy)

    if target_policy.exists() or target_policy.is_symlink():
        # Validate existing operator policy before use
        validate_policy_file(target_policy)
        if replace:
            if backup_dir is None:
                raise RuntimeError(
                    f"Policy file exists at '{target_policy}', but no backup directory was supplied. "
                    "Refusing to overwrite without backup."
                )
            backup_file(target_policy, backup_dir)
            content = json.dumps(DEFAULT_POLICY, indent=2) + "\n"
            fd = os.open(target_policy, os.O_WRONLY | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(content)
            os.chmod(target_policy, 0o600)
            return target_policy, True
        # An existing operator policy must remain unchanged
        return target_policy, False

    # Absent: write explicit default policy with mode 0600
    content = json.dumps(DEFAULT_POLICY, indent=2) + "\n"
    fd = os.open(target_policy, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(content)
    os.chmod(target_policy, 0o600)
    validate_policy_file(target_policy)
    return target_policy, True


def render_plist(
    template_path: Path,
    source_root: Path,
    state_dir: Path,
    policy_path: Path,
    python_exe: str,
) -> bytes:
    """Render template plist with absolute runtime arguments and strict validation."""
    if not os.path.exists(ENV_PATH):
        raise RuntimeError(f"Required environment binary missing: {ENV_PATH}")

    template_raw = template_path.read_text(encoding="utf-8")
    validate_forbidden_patterns(template_raw, label="template plist")

    service_file = source_root / "service.py"
    replacements = {
        "@PYTHON_EXECUTABLE@": python_exe,
        "@SERVICE_PATH@": str(service_file),
        "@STATE_DIR@": str(state_dir),
        "@POLICY_FILE@": str(policy_path),
        "@SOURCE_ROOT@": str(source_root),
        "@HOME_DIR@": str(Path.home()),
    }

    rendered = template_raw
    for placeholder, value in replacements.items():
        rendered = rendered.replace(placeholder, value)

    unresolved = re.findall(r"@[A-Z0-9_]+@", rendered)
    if unresolved:
        raise ValueError(f"Unresolved template macros remaining in plist: {unresolved}")

    validate_forbidden_patterns(rendered, label="rendered plist")

    # Parse and rigorously validate plist structure
    try:
        plist_data = plistlib.loads(rendered.encode("utf-8"))
    except Exception as exc:
        raise ValueError(f"Rendered plist is not valid plist XML: {exc}") from exc

    if plist_data.get("Label") != SERVICE_LABEL:
        raise ValueError(f"Expected Label '{SERVICE_LABEL}', got '{plist_data.get('Label')}'")
    if plist_data.get("RunAtLoad") is not True:
        raise ValueError("RunAtLoad must be true")
    if plist_data.get("KeepAlive") is not False:
        raise ValueError("KeepAlive must be false")
    if plist_data.get("EnvironmentVariables") != {"HOME": str(Path.home())}:
        raise ValueError("EnvironmentVariables must contain only the current user's HOME")

    args = plist_data.get("ProgramArguments")
    if not isinstance(args, list) or len(args) < 7:
        raise ValueError(f"Invalid ProgramArguments list in plist: {args}")
    if args[0] != ENV_PATH:
        raise ValueError(f"First ProgramArgument must be {ENV_PATH}, got '{args[0]}'")
    if args[1] != python_exe:
        raise ValueError(f"Second ProgramArgument must be python_exe '{python_exe}', got '{args[1]}'")
    if args[2] != str(service_file):
        raise ValueError(f"Third ProgramArgument must be service.py path '{service_file}', got '{args[2]}'")
    if args[3] != "--state-dir" or args[4] != str(state_dir):
        raise ValueError(f"ProgramArguments state-dir mismatch: expected '{state_dir}', got '{args[4]}'")
    if args[5] != "--policy-file" or args[6] != str(policy_path):
        raise ValueError(f"ProgramArguments policy-file mismatch: expected '{policy_path}', got '{args[6]}'")

    stdout_path = Path(plist_data.get("StandardOutPath", ""))
    stderr_path = Path(plist_data.get("StandardErrorPath", ""))
    logs_dir = state_dir / "logs"

    if stdout_path.parent != logs_dir or stderr_path.parent != logs_dir:
        raise ValueError(f"StandardOutPath and StandardErrorPath must reside beneath {logs_dir}")
    if state_dir.resolve() in (Path("/tmp"), Path("/private/tmp")):
        raise ValueError("State directory must not be generic /tmp")
    if stdout_path.parent.resolve() in (Path("/tmp"), Path("/private/tmp")):
        raise ValueError("Standard log paths must never use generic /tmp")

    validate_plist_dict(plist_data)

    return plistlib.dumps(plist_data)


def write_plist_atomic(
    plist_path: Path,
    content: bytes,
    backup_dir: Optional[Path] = None,
) -> Tuple[Path, Optional[Path]]:
    """Write generated plist atomically with temp file plus replace; backup on overwrite."""
    _check_path(plist_path)
    if plist_path.exists() and (plist_path.is_symlink() or not stat.S_ISREG(plist_path.lstat().st_mode)):
        raise ValueError(f"Target plist must be a regular non-symlink file: {plist_path}")
    backup_file_path: Optional[Path] = None
    if plist_path.exists() or plist_path.is_symlink():
        if backup_dir is None:
            raise RuntimeError(
                f"Target plist '{plist_path}' exists, but no backup directory was supplied. "
                "Refusing to overwrite without backup."
            )
        backup_file_path = backup_file(plist_path, backup_dir)

    parent_dir = plist_path.parent
    parent_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

    fd, tmp_path_str = tempfile.mkstemp(prefix=f".{plist_path.name}.", dir=str(parent_dir))
    tmp_path = Path(tmp_path_str)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(content)
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, plist_path)
        os.chmod(plist_path, 0o600)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink()
        raise

    return plist_path, backup_file_path


def format_next_commands(
    plist_path: Path,
    state_dir: Path,
    policy_path: Path,
    backup_dest: Optional[Path],
) -> str:
    """Format safe operator inspection and activation commands without executing them."""
    uid = os.getuid()
    lines = [
        "=== Orchid-1 LaunchAgent Packaging Status ===",
        f"  Status:             READY (packaged, not installed/loaded)",
        f"  LaunchAgent Plist:  {plist_path} (mode 0600)",
        f"  State Directory:    {state_dir} (mode 0700)",
        f"  Policy File:        {policy_path} (mode 0600)",
        f"  Logs Directory:     {state_dir / 'logs'} (mode 0700)",
        f"  Backup Created:     {backup_dest or 'None (initial package)'}",
        "",
        "=== Operator Review & Activation Commands ===",
        "  # 1. Review generated LaunchAgent XML:",
        f"  cat {shlex.quote(str(plist_path))}",
        "",
        "  # 2. Review dispatch policy (defaults to disabled):",
        f"  cat {shlex.quote(str(policy_path))}",
        "",
        "  # 3. Bootstrap LaunchAgent into user GUI domain (when ready):",
        f"  launchctl bootstrap gui/{uid} {shlex.quote(str(plist_path))}",
        f"  launchctl enable gui/{uid}/{SERVICE_LABEL}",
        f"  launchctl kickstart -k gui/{uid}/{SERVICE_LABEL}",
        "  # If bootstrap returns a transient launchd I/O error after plistlint succeeds:",
        f"  launchctl load -w {shlex.quote(str(plist_path))}",
        "",
        "  # 4. Check service status and inspect logs:",
        f"  launchctl print gui/{uid}/{SERVICE_LABEL}",
        f"  tail -n 20 {shlex.quote(str(state_dir / 'logs' / 'stdout.log'))}",
        f"  tail -n 20 {shlex.quote(str(state_dir / 'logs' / 'stderr.log'))}",
        "",
        "Notice: LaunchAgent packaged and written. launchctl was NOT executed.",
    ]
    return "\n".join(lines)


def generate_uninstall_plan(
    plist_path: Path,
    state_dir: Path,
    policy_path: Path,
    backup_dir: Optional[Path],
) -> str:
    """Print dry-run backup, bootout, and removal plan only; never deletes anything."""
    uid = os.getuid()
    bdir = str(backup_dir) if backup_dir else f"{state_dir}/backups"
    lines = [
        "=== Orchid-1 LaunchAgent Uninstall Plan (DRY RUN ONLY) ===",
        f"  Target Plist:       {plist_path} (exists: {plist_path.exists()})",
        f"  State Directory:    {state_dir} (exists: {state_dir.exists()})",
        f"  Policy File:        {policy_path} (exists: {policy_path.exists()})",
        f"  Backup Target:      {bdir}",
        "",
        "Planned Steps (NOT EXECUTED):",
        f"  1. Back up existing configuration to safe storage:",
        f"     mkdir -p {bdir} && chmod 0700 {bdir}",
        f"     cp -p {plist_path} {bdir}/",
        f"     cp -p {policy_path} {bdir}/",
        "",
        f"  2. Boot out and disable LaunchAgent via launchctl:",
        f"     launchctl bootout gui/{uid}/{SERVICE_LABEL}",
        f"     launchctl disable gui/{uid}/{SERVICE_LABEL}",
        "",
        f"  3. Remove LaunchAgent plist definition:",
        f"     rm -f {plist_path}",
        "",
        f"  4. State Directory Decision:",
        f"     State directory {state_dir} contains durable task databases and logs.",
        f"     Keep for audit/evidence or archive before manual removal:",
        f"     # rm -rf {state_dir}",
        "",
        "Notice: Dry run only. No files were removed and launchctl was NOT executed.",
    ]
    return "\n".join(lines)


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Package and stage com.orchid-1.service LaunchAgent for local user."
    )
    parser.add_argument(
        "--source-root",
        type=Path,
        help="Absolute path to directory containing service.py",
    )
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=None,
        help="Target state directory (default: ~/.local/state/orchid-1)",
    )
    parser.add_argument(
        "--plist-path",
        type=Path,
        default=None,
        help="Target LaunchAgent plist path (default: ~/Library/LaunchAgents/com.orchid-1.service.plist)",
    )
    parser.add_argument(
        "--backup-dir",
        type=Path,
        default=None,
        help="Directory to store backup before replacing existing plist/policy",
    )
    parser.add_argument(
        "--template",
        type=Path,
        default=None,
        help="Path to local-service.plist template",
    )
    parser.add_argument(
        "--python-bin",
        type=str,
        default=None,
        help="Python executable path (discovers sys.executable if omitted)",
    )
    parser.add_argument(
        "--policy-file",
        type=Path,
        default=None,
        help="Explicit policy file path (defaults to <state-dir>/policy.json)",
    )
    parser.add_argument(
        "--uninstall-plan",
        action="store_true",
        help="Print dry-run backup, bootout, and removal plan only",
    )
    return parser.parse_args(argv)


def install(
    source_root: Path,
    state_dir: Optional[Path] = None,
    plist_path: Optional[Path] = None,
    backup_dir: Optional[Path] = None,
    template_path: Optional[Path] = None,
    python_bin: Optional[str] = None,
    policy_file: Optional[Path] = None,
) -> Dict[str, Any]:
    """Execute packaging pipeline: validate, ensure state/policy, render plist, atomic write."""
    valid_source_root = validate_source_root(source_root)
    valid_state_dir = ensure_state_dir(state_dir or get_default_state_dir())
    valid_plist_path = plist_path or get_default_plist_path()
    valid_template = template_path or get_default_template_path()
    discovered_python = discover_python(python_bin)

    if not valid_template.exists():
        raise FileNotFoundError(f"Template plist file not found: {valid_template}")

    # Ensure trusted policy (writes default if absent, preserves operator config)
    target_policy, policy_created = ensure_policy(
        valid_state_dir,
        backup_dir=backup_dir,
        policy_path=policy_file,
        replace=False,
    )

    rendered_bytes = render_plist(
        template_path=valid_template,
        source_root=valid_source_root,
        state_dir=valid_state_dir,
        policy_path=target_policy,
        python_exe=discovered_python,
    )

    written_plist, backup_dest = write_plist_atomic(
        plist_path=valid_plist_path,
        content=rendered_bytes,
        backup_dir=backup_dir,
    )

    return {
        "plist_path": written_plist,
        "state_dir": valid_state_dir,
        "policy_path": target_policy,
        "policy_created": policy_created,
        "backup_dest": backup_dest,
        "python_exe": discovered_python,
        "source_root": valid_source_root,
    }


def main(argv=None) -> int:
    args = parse_args(argv)
    target_state_dir = args.state_dir or get_default_state_dir()
    target_plist_path = args.plist_path or get_default_plist_path()
    target_policy_path = args.policy_file or (target_state_dir / "policy.json")

    if args.uninstall_plan:
        plan = generate_uninstall_plan(
            plist_path=target_plist_path,
            state_dir=target_state_dir,
            policy_path=target_policy_path,
            backup_dir=args.backup_dir,
        )
        print(plan)
        return 0

    if not args.source_root:
        sys.stderr.write("Error: --source-root is required for packaging.\n")
        return 2

    try:
        result = install(
            source_root=args.source_root,
            state_dir=args.state_dir,
            plist_path=args.plist_path,
            backup_dir=args.backup_dir,
            template_path=args.template,
            python_bin=args.python_bin,
            policy_file=args.policy_file,
        )
        output = format_next_commands(
            plist_path=result["plist_path"],
            state_dir=result["state_dir"],
            policy_path=result["policy_path"],
            backup_dest=result["backup_dest"],
        )
        print(output)
        return 0
    except Exception as exc:
        sys.stderr.write(f"Packaging error: {exc}\n")
        return 1


if __name__ == "__main__":
    sys.exit(main())
    _check_path(source_root, leaf_may_be_missing=False)
