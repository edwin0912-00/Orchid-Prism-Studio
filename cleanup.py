"""Health policy and safe file-only cleanup for Orchid-1.

Boundary invariant: Operations require exclusive terminal run ownership.
No claim is made that post-stat unlinking protects against malicious concurrent
same-user writers modifying files after final stat checks.
"""
import hashlib
import os
from pathlib import Path
import stat
from typing import Any, Dict, List, Optional

# ``source``, ``result``, ``dirty_worktree``, ``active_process`` and ``report``
# are explicit non-disposable classes used by delivery/recovery callers.
_VALID_RETENTIONS = frozenset({
    "disposable", "final", "evidence", "source", "result", "dirty_worktree",
    "active_process", "report",
})
_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
_FILE_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)


def _validate_run_root(run_root: Any) -> str:
    if not isinstance(run_root, (str, Path)):
        raise ValueError("run_root must be a string or Path")
    root_str = str(run_root)
    if not root_str.strip() or not os.path.isabs(root_str) or os.path.normpath(root_str) != root_str:
        raise ValueError("run_root must be non-empty absolute canonical path")
    parts = Path(root_str).parts
    if '.git' in parts:
        raise ValueError('Git metadata cannot be a cleanup root')
    curr = parts[0]
    for part in parts[1:]:
        curr = os.path.join(curr, part)
        if os.path.islink(curr):
            raise ValueError(f"Symlink in run_root or ancestor forbidden: {curr}")
    home = str(Path.home())
    if root_str in ("/", home, os.path.realpath(home)) or not os.path.isdir(root_str):
        raise ValueError("run_root must be an existing non-root, non-home directory")
    return root_str


def _read_hash_fd(fd: int) -> Optional[str]:
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        h = hashlib.sha256()
        with open(fd, "rb", closefd=False) as fp:
            while chunk := fp.read(65536):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _stat_match(s1: Any, s2: Any) -> bool:
    return (s1.st_ino == s2.st_ino and s1.st_dev == s2.st_dev and
            s1.st_size == s2.st_size and s1.st_mtime_ns == s2.st_mtime_ns and
            s1.st_nlink == s2.st_nlink and s1.st_nlink == 1)


def _open_parent_dir(canonical_root: str, rel_parts: tuple, open_fds: List[int]) -> int:
    curr_fd = os.open(canonical_root, _DIR_FLAGS)
    open_fds.append(curr_fd)
    for comp in rel_parts[:-1]:
        curr_fd = os.open(comp, _DIR_FLAGS, dir_fd=curr_fd)
        open_fds.append(curr_fd)
    return curr_fd


def register_file(run_root: Any, run_id: str, path: Any, retention: str = "disposable") -> Dict[str, Any]:
    if not isinstance(run_id, str) or not run_id.strip():
        raise ValueError("run_id must be a non-empty string")
    if retention not in _VALID_RETENTIONS:
        raise ValueError(f"Invalid retention: {retention}")
    canonical_root = _validate_run_root(run_root)
    path_str = str(path)
    if not path_str.strip():
        raise ValueError("path cannot be empty")
    rel = os.path.relpath(path_str, canonical_root) if os.path.isabs(path_str) else path_str
    rel_parts = Path(rel).parts
    if rel == "." or rel.startswith("..") or ".." in rel_parts or ".git" in rel_parts:
        raise ValueError("path must be strictly below run_root and not contain .. or .git")
    full_path = os.path.normpath(os.path.join(canonical_root, rel))
    if not full_path.startswith(canonical_root.rstrip(os.sep) + os.sep):
        raise ValueError("path must be strictly below run_root")

    open_fds: List[int] = []
    try:
        try:
            parent_fd = _open_parent_dir(canonical_root, rel_parts, open_fds)
            root_st = os.fstat(open_fds[0])
            file_fd = os.open(rel_parts[-1], _FILE_FLAGS, dir_fd=parent_fd)
            open_fds.append(file_fd)
        except OSError as e:
            raise ValueError(f"Forbidden component or unable to open path: {e}")
        st = os.fstat(file_fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("path must be an existing regular file")
        digest = _read_hash_fd(file_fd)
        if digest is None or not _stat_match(st, os.fstat(file_fd)):
            raise ValueError("file changed or unreadable during registration")
    finally:
        for fd in reversed(open_fds):
            try:
                os.close(fd)
            except OSError:
                pass

    return {
        "run_id": run_id, "run_root": canonical_root, "root_device": root_st.st_dev,
        "root_inode": root_st.st_ino, "path": full_path, "retention": retention,
        "device": st.st_dev, "inode": st.st_ino, "size": st.st_size,
        "mtime_ns": st.st_mtime_ns, "nlink": st.st_nlink, "sha256": digest,
    }


def cleanup_files(
    run_root: Any,
    run_id: str,
    receipts: List[Any],
    terminal: bool = False,
    accepted: bool = False,
    dry_run: bool = True,
) -> Dict[str, Any]:
    canonical_root = _validate_run_root(run_root)
    if not (terminal and accepted):
        retained = [{"path": r.get("path", "") if isinstance(r, dict) else str(r), "reason": "unaccepted_or_active"} for r in receipts]
        return {"removed": [], "planned": [], "retained": retained, "preserved": [item["path"] for item in retained],
                "recoverable_bytes": 0, "removed_bytes": 0,
                "preserved_bytes": _retained_bytes(retained, canonical_root)}

    removed, planned, retained = [], [], []
    recoverable_bytes = removed_bytes = preserved_bytes = 0

    root_fd = os.open(canonical_root, _DIR_FLAGS)
    try:
        root_st = os.fstat(root_fd)
        for receipt in receipts:
            if not isinstance(receipt, dict):
                retained.append({"path": str(receipt), "reason": "invalid_or_escape_path"})
                continue
            path_str = str(receipt.get("path", ""))
            if receipt.get("run_id") != run_id or receipt.get("run_root") != canonical_root:
                retained.append({"path": path_str, "reason": "foreign_run"})
                continue
            if receipt.get("retention") in ("final", "evidence") or receipt.get("retention") != "disposable":
                retained.append({"path": path_str, "reason": "retention_policy"})
                continue
            if receipt.get("root_inode") != root_st.st_ino or receipt.get("root_device") != root_st.st_dev:
                retained.append({"path": path_str, "reason": "foreign_run"})
                continue

            try:
                rel = os.path.relpath(path_str, canonical_root)
            except ValueError:
                retained.append({"path": path_str, "reason": "invalid_or_escape_path"})
                continue
            rel_parts = Path(rel).parts
            if rel == "." or rel.startswith("..") or ".." in rel_parts or ".git" in rel_parts:
                retained.append({"path": path_str, "reason": "invalid_or_escape_path"})
                continue

            target_name = rel_parts[-1]
            open_fds: List[int] = []
            try:
                parent_fd = _open_parent_dir(canonical_root, rel_parts, open_fds)
                file_fd = os.open(target_name, _FILE_FLAGS, dir_fd=parent_fd)
                open_fds.append(file_fd)
                st = os.fstat(file_fd)
                if not stat.S_ISREG(st.st_mode):
                    retained.append({"path": path_str, "reason": "not_regular_file"})
                    continue
                if st.st_ino != receipt.get("inode") or st.st_dev != receipt.get("device"):
                    retained.append({"path": path_str, "reason": "inode_changed"})
                    continue
                if st.st_nlink > 1:
                    retained.append({"path": path_str, "reason": "hardlink"})
                    continue
                if st.st_size != receipt.get("size") or st.st_mtime_ns != receipt.get("mtime_ns"):
                    retained.append({"path": path_str, "reason": "content_changed"})
                    continue
                cur_hash = _read_hash_fd(file_fd)
                if cur_hash is None or cur_hash != receipt.get("sha256") or not _stat_match(st, os.fstat(file_fd)):
                    retained.append({"path": path_str, "reason": "content_changed"})
                    continue

                open_fds.pop()
                os.close(file_fd)
                final_st = os.stat(target_name, dir_fd=parent_fd, follow_symlinks=False)
                if not _stat_match(st, final_st):
                    retained.append({"path": path_str, "reason": "content_changed"})
                    continue

                file_size = int(receipt.get("size", 0))
                if dry_run:
                    planned.append(path_str)
                    recoverable_bytes += file_size
                else:
                    os.unlink(target_name, dir_fd=parent_fd)
                    removed.append(path_str)
                    removed_bytes += file_size
                    recoverable_bytes += file_size
            except FileNotFoundError:
                retained.append({"path": path_str, "reason": "missing_file"})
            except OSError:
                retained.append({"path": path_str, "reason": "symlink"})
            finally:
                for fd in reversed(open_fds):
                    try:
                        os.close(fd)
                    except OSError:
                        pass
    finally:
        os.close(root_fd)

    preserved_bytes = max(preserved_bytes, _retained_bytes(retained, canonical_root))
    return {
        "removed": removed, "planned": planned, "retained": retained,
        "preserved": [item["path"] for item in retained],
        "recoverable_bytes": recoverable_bytes, "removed_bytes": removed_bytes,
        "preserved_bytes": preserved_bytes,
    }


def _retained_bytes(entries: List[Dict[str, Any]], root: Optional[str] = None) -> int:
    """Measure retained regular files without following symlinks."""
    total = 0
    for entry in entries:
        try:
            path = Path(entry["path"])
            if root is not None:
                path.relative_to(root)
            st = path.lstat()
            if stat.S_ISREG(st.st_mode):
                total += st.st_size
        except (KeyError, OSError, TypeError, ValueError):
            continue
    return total


# Named aliases keep delivery/recovery call sites explicit without adding a
# second cleanup implementation.
cleanup_receipt = cleanup_files
