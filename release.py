#!/usr/bin/env python3
"""Standard-library reproducible release manifest generator and verifier for Orchid-1.

Produces and verifies deterministic release manifests with atomic 0600 file creation
in a 0700 output directory. Strictly enforces safety invariants:
- Reject symlinks (source root, output dir, parent directories, files)
- Reject .git paths and path traversal
- Reject sensitive credential-style filenames
- Reject non-regular and hardlinked files (nlink > 1)
- Refuse output directory inside source root
- Refuse files over max size unless explicitly allowlisted
- Deterministic item sorting and documented timestamp behavior
- Pure informational validation commands without execution
- Standard library only; no zip/tar or archive processing
"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

SCHEMA_VERSION = "orchid-release-manifest-v1"
DEFAULT_MAX_FILE_SIZE = 10 * 1024 * 1024  # 10 MiB
DEFAULT_MANIFEST_FILENAME = "release-manifest.json"

# Reject sensitive credential patterns in path segments
SENSITIVE_NAME_PATTERN = re.compile(
    r"(?:^|[\-_./])(?:.*token.*|.*secret.*|.*password.*|.*credential.*|.*api[\-_]?key.*|.*private[\-_]?key.*|id_rsa.*|id_ed25519.*|\.env(?:\..*)?)$"
    r"|.*\.(?:pem|key|p12|pfx|pkcs12)$",
    re.IGNORECASE,
)

# Standard repository release files for default allowlist
DEFAULT_REPO_ALLOWLIST: Tuple[str, ...] = (
    # Product/runtime source and the complete managed migration history.
    "attempts.py",
    "board.py",
    "board_review.py",
    "capacity.py",
    "cleanup.py",
    "dispatcher.py",
    "fanout.py",
    "health.py",
    "handoff.py",
    "github_lifecycle.py",
    "adapters/antigravity.py",
    "adapters/claude.py",
    "adapters/codex.py",
    "migrations.py",
    "migrations/001_initial.sql",
    "migrations/002_prism.sql",
    "migrations/003_project_conversation.sql",
    "migrations/004_peer_deliberation.sql",
    "migrations/005_reviewed_peer_tasks.sql",
    "migrations/006_worker_usage.sql",
    "monitor.py",
    "native_runtime.py",
    "native_sources.py",
    "native_timeline.py",
    "orchid_contract.py",
    "orchid_mcp.py",
    "prism_cli.py",
    "prism_context.py",
    "prism_conversation.py",
    "prism_contract.py",
    "prism_controller.py",
    "prism_delivery_actions.py",
    "prism_deliberation.py",
    "prism_routes.py",
    "prism_runtime_view.py",
    "prism_resources.py",
    "prism_usage.py",
    "prism_state.py",
    "prism_watchdog.py",
    "projects.py",
    "provider_health.py",
    "review.py",
    "routing.py",
    "runtime_registry.py",
    "service.py",
    "release.py",
    "updater.py",
    "worker_evidence.py",
    "loopback_gateway.py",
    "packaging/install-local-service.py",
    "packaging/install-prism.py",
    "packaging/local-service.plist",
    "packaging/prism-launcher.py",
    # Product docs and manifests are source; runtime state and private context
    # are intentionally absent from this allowlist.
    "README.md",
    "assets/runtime.png",
    "assets/contract-map.png",
    "assets/contract-cli-demo.gif",
    "ui/index.html",
    "ui/favicon.svg",
    "ui/app.js",
    "ui/gateway-client.js",
    "ui/orchid.js",
    "ui/prism.js",
    "ui/styles.css",
    "ui/orchid-widget.html",
    "ui/prism-widget.html",
    "ui/prism-runtime-widget.html",
    "plugins/orchid/.claude-plugin/plugin.json",
    "plugins/orchid/.codex-plugin/plugin.json",
    "plugins/orchid/CHANGELOG.md",
    "plugins/orchid/skills/orchid/SKILL.md",
    "plugins/prism/.claude-plugin/plugin.json",
    "plugins/prism/.codex-plugin/plugin.json",
    "plugins/prism/CHANGELOG.md",
    "plugins/prism/skills/prism/SKILL.md",
)

PRIVATE_COMPONENTS = frozenset({".artifacts", ".omx", ".worktrees", ".superpowers", ".codex", ".claude"})


def validate_roots(source_root: Path, output_dir: Path) -> None:
    """Validate source and output roots, rejecting symlinks and containment."""
    if not source_root.is_absolute():
        raise ValueError(f"source_root must be an absolute path: {source_root}")
    if not output_dir.is_absolute():
        raise ValueError(f"output_dir must be an absolute path: {output_dir}")

    if not source_root.exists():
        raise FileNotFoundError(f"source_root does not exist: {source_root}")
    if not source_root.is_dir():
        raise ValueError(f"source_root is not a directory: {source_root}")
    if os.path.islink(source_root) or source_root.is_symlink():
        raise ValueError(f"source_root cannot be a symlink: {source_root}")

    # Output dir check
    if os.path.islink(output_dir) or output_dir.is_symlink():
        raise ValueError(f"output_dir cannot be a symlink: {output_dir}")

    if output_dir.parent.exists() and (os.path.islink(output_dir.parent) or output_dir.parent.is_symlink()):
        raise ValueError(f"output_dir parent component cannot be a symlink: {output_dir.parent}")
    for root in (source_root, output_dir):
        current = Path(root.anchor)
        for part in root.parts[1:]:
            current /= part
            if current.exists() or current.is_symlink():
                if current.is_symlink():
                    raise ValueError(f"root path component cannot be a symlink: {current}")
            else:
                break

    # Containment check: output_dir must not be inside or equal to source_root
    try:
        output_dir.relative_to(source_root)
        raise ValueError(f"output_dir ({output_dir}) cannot be inside or equal to source_root ({source_root})")
    except ValueError as e:
        if "cannot be inside" in str(e):
            raise

    try:
        output_dir.resolve().relative_to(source_root.resolve())
        raise ValueError(f"output_dir ({output_dir}) cannot be inside or equal to source_root ({source_root})")
    except ValueError as e:
        if "cannot be inside" in str(e):
            raise


def validate_selected_file(
    source_root: Path,
    rel_path: Path,
    max_file_size: int,
    allow_large_set: Set[str],
) -> Tuple[str, int, str]:
    """Validate a single relative file against all release invariants and compute metadata.

    Returns (sha256_hash, file_size_bytes, octal_mode_str).
    """
    if rel_path.is_absolute():
        raise ValueError(f"Relative path required, got absolute: {rel_path}")
    if ".." in rel_path.parts:
        raise ValueError(f"Path traversal refused: {rel_path}")
    if ".git" in rel_path.parts:
        raise ValueError(f".git path refused: {rel_path}")
    if PRIVATE_COMPONENTS.intersection(rel_path.parts):
        raise ValueError(f"Private/runtime artifact path refused: {rel_path}")

    # Reject sensitive credential-style names
    for part in rel_path.parts:
        if SENSITIVE_NAME_PATTERN.search(part):
            raise ValueError(f"Sensitive credential-style name refused: {rel_path} (matched '{part}')")

    # Check intermediate directory components
    curr = source_root
    for part in rel_path.parts[:-1]:
        curr = curr / part
        if not curr.exists():
            raise FileNotFoundError(f"Intermediate directory missing: {curr}")
        if os.path.islink(curr) or curr.is_symlink():
            raise ValueError(f"Symlink directory component refused: {curr}")
        if not curr.is_dir():
            raise ValueError(f"Path component is not a directory: {curr}")

    full_path = source_root / rel_path
    if not full_path.exists():
        raise FileNotFoundError(f"File not found: {full_path}")
    if os.path.islink(full_path) or full_path.is_symlink():
        raise ValueError(f"Symlink file refused: {rel_path}")

    st = full_path.lstat()
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"Non-regular file refused: {rel_path}")
    if st.st_nlink > 1:
        raise ValueError(f"Hardlinked file refused (nlink={st.st_nlink}): {rel_path}")

    posix_path = rel_path.as_posix()
    if st.st_size > max_file_size and posix_path not in allow_large_set:
        raise ValueError(
            f"File size {st.st_size} bytes exceeds max allowed {max_file_size} bytes: {rel_path}"
        )

    # Compute SHA-256
    hasher = hashlib.sha256()
    with open(full_path, "rb") as f:
        while chunk := f.read(65536):
            hasher.update(chunk)

    mode_str = oct(st.st_mode & 0o777)
    return hasher.hexdigest(), st.st_size, mode_str


def discover_plugins(source_root: Path) -> List[Dict[str, Any]]:
    """Discover source-level plugin manifests without installing dependencies."""
    plugins: List[Dict[str, Any]] = []

    plugins_dir = source_root / "plugins"
    if plugins_dir.is_dir() and not (plugins_dir.is_symlink() or os.path.islink(plugins_dir)):
        for item in sorted(plugins_dir.iterdir(), key=lambda p: p.name):
            if not item.is_dir() or item.is_symlink() or os.path.islink(item):
                continue

            # Claude plugin manifest
            claude_manifest = item / ".claude-plugin" / "plugin.json"
            if claude_manifest.is_file() and not (claude_manifest.is_symlink() or os.path.islink(claude_manifest)):
                try:
                    with open(claude_manifest, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    plugins.append({
                        "name": data.get("name", item.name),
                        "version": data.get("version", "unknown"),
                        "manifest_path": claude_manifest.relative_to(source_root).as_posix(),
                        "type": "claude-plugin",
                    })
                except (json.JSONDecodeError, OSError):
                    pass

            # Codex plugin manifest
            codex_manifest = item / ".codex-plugin" / "plugin.json"
            if codex_manifest.is_file() and not (codex_manifest.is_symlink() or os.path.islink(codex_manifest)):
                try:
                    with open(codex_manifest, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    plugins.append({
                        "name": data.get("name", item.name),
                        "version": data.get("version", "unknown"),
                        "manifest_path": codex_manifest.relative_to(source_root).as_posix(),
                        "type": "codex-plugin",
                    })
                except (json.JSONDecodeError, OSError):
                    pass

            # MCP configuration manifest
            mcp_manifest = item / ".mcp.json"
            if mcp_manifest.is_file() and not (mcp_manifest.is_symlink() or os.path.islink(mcp_manifest)):
                try:
                    with open(mcp_manifest, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    plugins.append({
                        "name": item.name,
                        "version": "unknown",
                        "manifest_path": mcp_manifest.relative_to(source_root).as_posix(),
                        "type": "mcp",
                    })
                except (json.JSONDecodeError, OSError):
                    pass

    # Root-level marketplaces
    claude_mkt = source_root / ".claude-plugin" / "marketplace.json"
    if claude_mkt.is_file() and not (claude_mkt.is_symlink() or os.path.islink(claude_mkt)):
        try:
            with open(claude_mkt, "r", encoding="utf-8") as f:
                data = json.load(f)
            plugins.append({
                "name": data.get("name", "marketplace"),
                "version": "unknown",
                "manifest_path": claude_mkt.relative_to(source_root).as_posix(),
                "type": "claude-marketplace",
            })
        except (json.JSONDecodeError, OSError):
            pass

    agents_mkt = source_root / ".agents" / "plugins" / "marketplace.json"
    if agents_mkt.is_file() and not (agents_mkt.is_symlink() or os.path.islink(agents_mkt)):
        try:
            with open(agents_mkt, "r", encoding="utf-8") as f:
                data = json.load(f)
            plugins.append({
                "name": data.get("name", "marketplace"),
                "version": "unknown",
                "manifest_path": agents_mkt.relative_to(source_root).as_posix(),
                "type": "agents-marketplace",
            })
        except (json.JSONDecodeError, OSError):
            pass

    plugins.sort(key=lambda p: p["manifest_path"])
    return plugins


def build(
    source_root: Path,
    output_dir: Path,
    files: Optional[Sequence[str]] = None,
    allowlist_file: Optional[Path] = None,
    allow_large_files: Optional[Sequence[str]] = None,
    max_file_size: int = DEFAULT_MAX_FILE_SIZE,
    timestamp: Optional[str] = None,
    manifest_filename: str = DEFAULT_MANIFEST_FILENAME,
) -> Path:
    """Build a reproducible local release manifest atomically with 0600 mode in a 0700 dir.

    Build strictly gathers file hashes, sizes, runtime information, and source-level plugins.
    It records informational validation commands without running them.
    """
    source_root = Path(source_root)
    output_dir = Path(output_dir)
    validate_roots(source_root, output_dir)

    target_files: List[str] = []
    if files is not None:
        for f in files:
            parts = [p.strip() for p in f.split(",") if p.strip()]
            target_files.extend(parts)
    elif allowlist_file is not None:
        allow_path = Path(allowlist_file)
        if allow_path.is_file():
            with open(allow_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#"):
                        target_files.append(line)
        else:
            # Allow comma-separated string passed via CLI
            parts = [p.strip() for p in str(allowlist_file).split(",") if p.strip()]
            target_files.extend(parts)
    else:
        # Fallback to source root allowlist file or repo defaults
        default_file = source_root / "release_allowlist.txt"
        if default_file.is_file() and not (default_file.is_symlink() or os.path.islink(default_file)):
            with open(default_file, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#"):
                        target_files.append(line)
        else:
            repo_candidates = [f for f in DEFAULT_REPO_ALLOWLIST if (source_root / f).is_file()]
            if repo_candidates:
                target_files.extend(repo_candidates)
            else:
                raise ValueError("No files specified: provide --files or --allowlist")

    if not target_files:
        raise ValueError("File list for release manifest is empty")
    if len(target_files) != len(set(target_files)):
        raise ValueError("Release file list contains duplicate paths")

    allow_large_set = {Path(p).as_posix() for p in (allow_large_files or [])}

    items: List[Dict[str, Any]] = []
    for f_str in target_files:
        rel_path = Path(f_str.strip())
        sha256_hash, size_bytes, mode_str = validate_selected_file(
            source_root=source_root,
            rel_path=rel_path,
            max_file_size=max_file_size,
            allow_large_set=allow_large_set,
        )
        items.append({
            "mode": mode_str,
            "relative_path": rel_path.as_posix(),
            "sha256": sha256_hash,
            "size": size_bytes,
        })

    # Sort items deterministically by relative_path
    items.sort(key=lambda x: x["relative_path"])

    # Gather plugins
    plugins_list = discover_plugins(source_root)

    # Documented timestamp behavior: fixed timestamp yields deterministic manifest bytes;
    # wall-clock timestamp yields fresh generated_at with identical item hashes and ordering.
    if timestamp is None:
        ts_str = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    else:
        ts_str = timestamp

    # Ensure output_dir exists with 0700 mode
    output_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(output_dir, 0o700)

    manifest_path = output_dir / manifest_filename
    validation_commands = [
        "PYTHONDONTWRITEBYTECODE=1 python3 -W error::ResourceWarning -m unittest -q test_release",
        f"python3 release.py verify --manifest {manifest_filename}",
    ]

    manifest_data = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": ts_str,
        "source_root": str(source_root),
        "runtime": {
            "platform": sys.platform,
            "python_version": sys.version,
            "python_version_info": list(sys.version_info[:3]),
        },
        "plugins": plugins_list,
        "allow_large_files": sorted(allow_large_set),
        "items": items,
        "validation_commands": validation_commands,
    }

    # Write manifest atomically with 0600 mode
    tmp_filename = f".tmp_{manifest_filename}_{os.getpid()}_{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S%f')}"
    tmp_path = output_dir / tmp_filename

    content_bytes = json.dumps(manifest_data, indent=2, sort_keys=True).encode("utf-8") + b"\n"
    try:
        fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with open(fd, "wb", closefd=True) as f:
            f.write(content_bytes)
            f.flush()
            os.fsync(fd)
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, manifest_path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass

    return manifest_path


def verify(
    manifest_path: Path,
    source_root: Optional[Path] = None,
) -> Tuple[bool, List[Dict[str, Any]]]:
    """Verify that manifest-listed files exist and match expected hashes, sizes, and modes.

    Only checks manifest-listed files; unlisted source files are not release failures.
    Returns (success_bool, list_of_mismatch_dicts).
    """
    manifest_path = Path(manifest_path)
    if not manifest_path.exists():
        raise FileNotFoundError(f"Manifest file not found: {manifest_path}")
    if os.path.islink(manifest_path) or manifest_path.is_symlink():
        raise ValueError(f"Manifest file cannot be a symlink: {manifest_path}")
    if not manifest_path.is_file():
        raise ValueError(f"Manifest is not a regular file: {manifest_path}")

    with open(manifest_path, "r", encoding="utf-8") as f:
        try:
            data = json.load(f)
        except json.JSONDecodeError as e:
            raise ValueError(f"Corrupted manifest JSON: {e}")

    schema_version = data.get("schema_version")
    if not schema_version or not schema_version.startswith("orchid-release-manifest-"):
        raise ValueError(f"Unsupported schema version: {schema_version}")

    items = data.get("items")
    if not isinstance(items, list):
        raise ValueError("Manifest items must be a list")
    allow_large_set = set(data.get("allow_large_files", []))
    if not all(isinstance(path, str) for path in allow_large_set):
        raise ValueError("Manifest allow_large_files must contain strings")

    if source_root is None:
        src_str = data.get("source_root")
        if not src_str:
            raise ValueError("Manifest missing source_root and none provided")
        source_root = Path(src_str)
    else:
        source_root = Path(source_root)

    if not source_root.exists() or not source_root.is_dir():
        raise FileNotFoundError(f"Source root does not exist or is not a directory: {source_root}")
    if os.path.islink(source_root) or source_root.is_symlink():
        raise ValueError(f"Source root cannot be a symlink: {source_root}")

    mismatches: List[Dict[str, Any]] = []

    for item in items:
        rel_str = item.get("relative_path")
        if not rel_str:
            mismatches.append({"path": None, "error": "invalid_item", "message": "Missing relative_path"})
            continue
        rel_path = Path(rel_str)
        if rel_path.is_absolute() or ".." in rel_path.parts:
            mismatches.append({"path": rel_str, "error": "invalid_path", "message": "Path traversal or absolute path"})
            continue

        full_path = source_root / rel_path
        if not full_path.exists():
            mismatches.append({
                "path": rel_str,
                "error": "missing",
                "message": f"File does not exist: {full_path}",
            })
            continue

        if os.path.islink(full_path) or full_path.is_symlink():
            mismatches.append({
                "path": rel_str,
                "error": "symlink",
                "message": f"File is a symlink: {full_path}",
            })
            continue

        try:
            validate_selected_file(source_root, rel_path, DEFAULT_MAX_FILE_SIZE, allow_large_set)
        except (OSError, ValueError) as error:
            mismatches.append({"path": rel_str, "error": "unsafe_file", "message": str(error)})
            continue

        try:
            st = full_path.lstat()
        except OSError as e:
            mismatches.append({"path": rel_str, "error": "stat_error", "message": str(e)})
            continue

        if not stat.S_ISREG(st.st_mode):
            mismatches.append({
                "path": rel_str,
                "error": "non_regular",
                "message": f"File is not a regular file: {full_path}",
            })
            continue

        # Check byte size
        expected_size = item.get("size")
        if expected_size is not None and st.st_size != expected_size:
            mismatches.append({
                "path": rel_str,
                "error": "size_mismatch",
                "expected": expected_size,
                "actual": st.st_size,
                "message": f"Size mismatch: expected {expected_size}, got {st.st_size}",
            })

        # Check SHA-256 hash
        expected_hash = item.get("sha256")
        hasher = hashlib.sha256()
        try:
            with open(full_path, "rb") as f:
                while chunk := f.read(65536):
                    hasher.update(chunk)
            actual_hash = hasher.hexdigest()
            if expected_hash and actual_hash != expected_hash:
                mismatches.append({
                    "path": rel_str,
                    "error": "hash_mismatch",
                    "expected": expected_hash,
                    "actual": actual_hash,
                    "message": f"SHA-256 mismatch: expected {expected_hash}, got {actual_hash}",
                })
        except OSError as e:
            mismatches.append({"path": rel_str, "error": "read_error", "message": str(e)})

        # Check file mode
        expected_mode = item.get("mode")
        actual_mode = oct(st.st_mode & 0o777)
        if expected_mode and actual_mode != expected_mode:
            mismatches.append({
                "path": rel_str,
                "error": "mode_mismatch",
                "expected": expected_mode,
                "actual": actual_mode,
                "message": f"Mode mismatch: expected {expected_mode}, got {actual_mode}",
            })

    return (len(mismatches) == 0, mismatches)


def main(argv: Optional[Sequence[str]] = None) -> int:
    """CLI entry point for release manifest operations."""
    parser = argparse.ArgumentParser(
        prog="release.py",
        description="Standard-library reproducible release manifest generator and verifier.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # Subcommand: build
    build_parser = subparsers.add_parser("build", help="Build release manifest")
    build_parser.add_argument("--source-root", required=True, help="Absolute path to source directory")
    build_parser.add_argument("--output-dir", required=True, help="Absolute path to output directory")
    build_parser.add_argument("--files", nargs="*", default=None, help="Explicit relative files to include")
    build_parser.add_argument("--allowlist", default=None, help="Path to allowlist file or comma-separated list")
    build_parser.add_argument("--max-file-size", type=int, default=DEFAULT_MAX_FILE_SIZE, help="Max file size in bytes")
    build_parser.add_argument("--allow-large", nargs="*", default=None, help="Files permitted to exceed max size")
    build_parser.add_argument("--timestamp", default=None, help="Fixed ISO-8601 timestamp for deterministic build")
    build_parser.add_argument("--manifest-name", default=DEFAULT_MANIFEST_FILENAME, help="Manifest output filename")

    # Subcommand: verify
    verify_parser = subparsers.add_parser("verify", help="Verify release manifest against source")
    verify_parser.add_argument("--manifest", required=True, help="Path to release manifest JSON")
    verify_parser.add_argument("--source-root", default=None, help="Optional source root override")

    args = parser.parse_args(argv)

    if args.command == "build":
        try:
            manifest_path = build(
                source_root=Path(args.source_root),
                output_dir=Path(args.output_dir),
                files=args.files,
                allowlist_file=Path(args.allowlist) if args.allowlist else None,
                allow_large_files=args.allow_large,
                max_file_size=args.max_file_size,
                timestamp=args.timestamp,
                manifest_filename=args.manifest_name,
            )
            print(f"Release manifest built successfully: {manifest_path}")
            return 0
        except Exception as e:
            print(f"Build error: {e}", file=sys.stderr)
            return 1

    elif args.command == "verify":
        try:
            ok, mismatches = verify(
                manifest_path=Path(args.manifest),
                source_root=Path(args.source_root) if args.source_root else None,
            )
            if ok:
                print("Manifest verification PASSED: all listed items match.")
                return 0
            else:
                print(f"Manifest verification FAILED: {len(mismatches)} mismatch(es) found:", file=sys.stderr)
                for m in mismatches:
                    print(f"  - [{m.get('error')}] {m.get('path')}: {m.get('message')}", file=sys.stderr)
                return 1
        except Exception as e:
            print(f"Verification error: {e}", file=sys.stderr)
            return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
