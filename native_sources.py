"""Explicit, read-only imports of native conversation history.

NativeSources keeps provider history where the native runtime owns it.  The
SQLite row is a reference and a bounded integrity observation; it is never a
transcript cache.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import os
from pathlib import Path
import re
import stat
import sqlite3
import time
import uuid
from typing import Any, Iterable, Mapping
from urllib.parse import urlsplit, unquote

from prism_state import PrincipalStore
from native_timeline import NativeTimelineError, parse_record


# ponytail: 256 MiB cap covers current native histories; raise only when observed sources approach it.
MAX_SOURCE_BYTES = 256 * 1024 * 1024
MAX_PAGE_BYTES = 32 * 1024
_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)
_ROUTE_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_ID_KEYS = frozenset({
    "thread_id", "threadid", "session_id", "sessionid", "conversation_id",
    "conversationid", "run_id", "runid", "execution_id", "executionid",
})
_CREDENTIAL_KEYS = (
    "api[_-]?key", "access[_-]?token", "refresh[_-]?token", "id[_-]?token",
    "client[_-]?secret", "private[_-]?key", "authorization", "credential",
    "password", "passwd", "secret", "token",
)
_CREDENTIAL_FIELD_RE = re.compile(
    r"(?i)(?P<prefix>\"?(?:" + "|".join(_CREDENTIAL_KEYS) +
    r")\"?\s*[:=]\s*)\"(?P<quoted>(?:\\.|[^\"\\])*)\""
)
_CREDENTIAL_BARE_RE = re.compile(
    r"(?i)(?P<prefix>\b(?:" + "|".join(_CREDENTIAL_KEYS) +
    r")\b\s*[:=]\s*)(?P<bare>Bearer\s+[^\s,}\]]+|[^\s,}\]]+)"
)
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
_CREDENTIAL_PATH_NAMES = frozenset({
    ".env", "credentials", "credentials.json", "credential.json", "secrets",
    "secrets.json", "auth.json", "id_rsa", "id_ed25519", "private.key", "private.pem",
})

_PROVIDERS = frozenset({"codex", "claude", "antigravity"})
_PROVIDER_ALIASES = {"agy": "antigravity", "antigravity": "antigravity"}
_URI_HOSTS = {
    "codex": "threads",
    "claude": "sessions",
    "antigravity": "conversations",
}


class NativeSourceError(ValueError):
    """A native source was invalid, unavailable, stale, or unauthorized."""


class _Unavailable(Exception):
    def __init__(self, reason: str, availability: str = "missing") -> None:
        self.reason = reason
        self.availability = availability
        super().__init__(reason)


def _uuid(value: Any, name: str = "UUID") -> str:
    if type(value) is not str or not _UUID_RE.fullmatch(value):
        raise NativeSourceError(f"{name} must be a canonical UUID")
    try:
        parsed = uuid.UUID(value)
    except ValueError as error:
        raise NativeSourceError(f"{name} must be a canonical UUID") from error
    if str(parsed) != value:
        raise NativeSourceError(f"{name} must be a canonical UUID")
    return value


def _route_id(value: Any) -> str:
    if type(value) is not str or not _ROUTE_ID_RE.fullmatch(value):
        raise NativeSourceError("invalid route id")
    return value


def _provider(value: Any) -> str:
    if type(value) is not str or not value:
        raise NativeSourceError("invalid native provider")
    normalized = _PROVIDER_ALIASES.get(value.casefold(), value.casefold())
    if normalized not in _PROVIDERS:
        raise NativeSourceError("unsupported native provider")
    return normalized


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False)


def _path_value(value: Any) -> Path | None:
    if isinstance(value, Path):
        path = value
    elif type(value) is str and value:
        path = Path(value)
    else:
        return None
    if not path.is_absolute() or "\0" in str(path):
        return None
    return path


def _check_no_symlink_components(path: Path) -> None:
    # Roots are canonicalized before this check.  Inspecting every ancestor
    # would reject the macOS /var -> /private/var system alias while adding no
    # protection once the resolved path is constrained to an explicit root.
    try:
        if stat.S_ISLNK(os.lstat(path).st_mode):
            raise NativeSourceError("native history path traverses a symlink")
    except FileNotFoundError:
        return


def _canonical_root(value: Any) -> Path | None:
    path = _path_value(value)
    if path is None:
        return None
    _check_no_symlink_components(path)
    try:
        return path.resolve(strict=False)
    except OSError as error:
        raise NativeSourceError("native history root is unavailable") from error


def _inside(path: Path, roots: Iterable[Path]) -> bool:
    candidate = Path(path)
    for root in roots:
        try:
            candidate.relative_to(root)
            return True
        except ValueError:
            continue
    return False


def _stat_signature(value: os.stat_result) -> tuple[int, int, int, int, int]:
    return (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns)


def _secure_open(path: Path, *, allow_growth: bool = False):
    """Open one read-only regular file without following a final symlink."""
    _check_no_symlink_components(path)
    try:
        if path.resolve(strict=False) != path:
            raise NativeSourceError("native history path traverses a symlink")
    except OSError as error:
        raise NativeSourceError("native history path is unavailable") from error
    try:
        before = os.lstat(path)
    except OSError as error:
        raise _Unavailable("native history is unavailable") from error
    if stat.S_ISLNK(before.st_mode):
        raise NativeSourceError("native history symlinks are rejected")
    if not stat.S_ISREG(before.st_mode):
        raise NativeSourceError("native history must be a regular file")
    if before.st_nlink != 1:
        raise NativeSourceError("hard-linked native history is rejected")
    if before.st_size > MAX_SOURCE_BYTES:
        raise NativeSourceError("native history exceeds the bounded read limit")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError as error:
        raise _Unavailable("native history is unavailable") from error
    except OSError as error:
        raise NativeSourceError("native history could not be opened") from error
    try:
        opened = os.fstat(fd)
        if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1 or
                opened.st_size > MAX_SOURCE_BYTES):
            raise NativeSourceError("native history changed while opening")
        same_file = before.st_dev == opened.st_dev and before.st_ino == opened.st_ino
        if (not same_file or (opened.st_size < before.st_size if allow_growth else
                              _stat_signature(before) != _stat_signature(opened))):
            raise NativeSourceError("native history changed while opening")
        return os.fdopen(fd, "rb", buffering=0), opened if allow_growth else before
    except BaseException:
        os.close(fd)
        raise


def _collect_ids(value: Any, found: set[str], keys: set[str]) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if type(key) is str:
                lowered = key.casefold().replace("-", "_")
                if lowered in _ID_KEYS:
                    keys.add(lowered)
                    if type(item) is str:
                        found.add(item)
            _collect_ids(item, found, keys)
    elif isinstance(value, list):
        for item in value:
            _collect_ids(item, found, keys)


def _inspect(path: Path, native_id: str, native_metadata=None) -> dict[str, Any]:
    """Hash and minimally inspect JSONL metadata without retaining transcript text."""
    stream, before = _secure_open(path, allow_growth=True)
    digest = hashlib.sha256()
    total = 0
    found: set[str] = set()
    metadata_keys: set[str] = set()
    workspaces = set()
    if isinstance(native_metadata, dict) and native_metadata.get('conversation_id') == native_id:
        found.add(native_id)
        metadata_keys.add('native_summary_db')
        workspaces.update(native_metadata.get('workspaces', []))
    malformed = False
    try:
        remaining = before.st_size
        while remaining > 0:
            raw = stream.readline(remaining + 1)
            if len(raw) > remaining or not raw.endswith(b'\n'):
                break  # A writer has not finished the final JSONL record yet.
            total += len(raw)
            remaining -= len(raw)
            if total > MAX_SOURCE_BYTES:
                raise NativeSourceError("native history exceeds the bounded read limit")
            digest.update(raw)
            if not raw.strip():
                continue
            try:
                record = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError, TypeError):
                malformed = True
                continue
            if not isinstance(record, dict):
                malformed = True
                continue
            # IDs inside arbitrary tool arguments or user text aren't native identity.
            metadata = record.get('payload') if record.get('type') == 'session_meta' else record
            if isinstance(metadata, dict):
                for key, value in metadata.items():
                    if key.casefold().replace('-', '_') in _ID_KEYS or (record.get('type') == 'session_meta' and key == 'id'):
                        if isinstance(value, str):
                            found.add(value)
                            metadata_keys.add(key)
                if isinstance(metadata.get('cwd'), str):
                    native_workspace = Path(metadata['cwd'])
                    if native_workspace.is_absolute():
                        workspaces.add(str(native_workspace.resolve()))
        after_fd = os.fstat(stream.fileno())
    except OSError as error:
        raise _Unavailable("native history could not be read") from error
    finally:
        stream.close()
    try:
        after_path = os.lstat(path)
    except OSError as error:
        raise _Unavailable("native history disappeared during read") from error
    if (before.st_dev != after_fd.st_dev or before.st_ino != after_fd.st_ino or
            before.st_dev != after_path.st_dev or before.st_ino != after_path.st_ino or
            after_fd.st_size < before.st_size or after_path.st_size < before.st_size):
        raise NativeSourceError("native history changed during read")
    if (_stat_signature(before) != _stat_signature(after_fd) or
            _stat_signature(before) != _stat_signature(after_path)):
        verify, verified = _secure_open(path, allow_growth=True)
        try:
            if (verified.st_dev != before.st_dev or verified.st_ino != before.st_ino or
                    verified.st_size < before.st_size or
                    _hash_prefix(verify, total).hexdigest() != digest.hexdigest()):
                raise NativeSourceError("native history changed during read")
        finally:
            verify.close()
    if malformed:
        raise _Unavailable("native history metadata is not valid JSONL", "denied")
    if native_id not in found:
        raise _Unavailable("native metadata session ID does not match", "denied")
    revision = f"{before.st_mtime_ns}:{total}:{before.st_ctime_ns}:{before.st_ino}"
    if native_metadata:
        revision += ':' + hashlib.sha256(_json(native_metadata).encode()).hexdigest()
    return {
        "sha256": digest.hexdigest(),
        "size": total,
        "revision": revision,
        "metadata_keys": sorted(metadata_keys),
        'workspaces': sorted(workspaces),
        "stat": before,
    }


def _redact(text: str) -> tuple[str, int]:
    """Redact recognized credential fields; this is deliberately not universal."""
    count = 0

    def quoted(match: re.Match[str]) -> str:
        nonlocal count
        count += 1
        return f'{match.group("prefix")}"[REDACTED]"'

    def bare(match: re.Match[str]) -> str:
        nonlocal count
        count += 1
        return f'{match.group("prefix")}[REDACTED]'

    text = _CREDENTIAL_FIELD_RE.sub(quoted, text)
    text = _CREDENTIAL_BARE_RE.sub(bare, text)
    text, bearer_count = _BEARER_RE.subn("Bearer [REDACTED]", text)
    return text, count + bearer_count


def _row_value(row: Any, key: str, default=None):
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return default


def _hash_prefix(stream, size: int):
    digest = hashlib.sha256()
    stream.seek(0)
    remaining = size
    while remaining:
        chunk = stream.read(min(64 * 1024, remaining))
        if not chunk:
            raise NativeSourceError("native history changed while hashing")
        digest.update(chunk)
        remaining -= len(chunk)
    return digest


class NativeSources:
    """Attach and page selected Codex, Claude, or bridge-owned histories."""

    def __init__(self, store, routes, *, transcript_locator=None):
        if not hasattr(store, "connect"):
            raise TypeError("store must provide connect()")
        if transcript_locator is not None and not callable(transcript_locator):
            raise TypeError("transcript_locator must be callable")
        self.store = store
        self.principals = PrincipalStore(store)
        self.transcript_locator = transcript_locator
        self.routes = self._normalize_routes(routes)

    @staticmethod
    def _normalize_routes(routes) -> dict[str, dict[str, Any]]:
        if isinstance(routes, Mapping):
            entries = []
            for key, value in routes.items():
                if not isinstance(value, Mapping):
                    raise NativeSourceError("route must be an object")
                item = dict(value)
                item.setdefault("id", key)
                entries.append(item)
        elif isinstance(routes, (list, tuple, set, frozenset)):
            entries = list(routes)
        else:
            raise NativeSourceError("routes must be a collection")
        result = {}
        for entry in entries:
            if not isinstance(entry, Mapping):
                raise NativeSourceError("route must be an object")
            identifier = _route_id(entry.get("id"))
            if identifier in result:
                raise NativeSourceError("duplicate route id")
            result[identifier] = {
                "id": identifier,
                "provider": _provider(entry.get("provider")),
                "profile": entry.get("profile"),
                "history_root": entry.get("history_root"),
            }
        return result

    def _route(self, route_id: Any) -> dict[str, Any]:
        route_id = _route_id(route_id)
        try:
            return self.routes[route_id]
        except KeyError as error:
            raise NativeSourceError("route not found") from error

    def resolve_route(self, uri, preferred=None):
        provider = str(uri).split(':', 1)[0]
        if preferred and preferred != 'auto':
            route = self._route(preferred)
            self._parse_target(uri, route['provider'])
            if route['provider'] != provider:
                raise NativeSourceError('source route provider mismatch')
            return route['id']
        routes, seen = [], set()
        for route in self.routes.values():
            key = (route['provider'], route.get('profile'), route.get('history_root'))
            if route['provider'] == provider and key not in seen:
                routes.append(route)
                seen.add(key)
        if not routes:
            raise NativeSourceError('no trusted source profile is configured')
        found = []
        for route in routes:
            native_id, _ = self._parse_target(uri, provider)
            try:
                path, _ = self._resolve(route, native_id)
                if path:
                    found.append(route['id'])
            except _Unavailable:
                pass
        if len(found) > 1:
            raise NativeSourceError('conversation exists in multiple profiles; select route_id')
        return found[0] if found else routes[0]['id']

    @staticmethod
    def _parse_target(value: Any, provider: str) -> tuple[str, str]:
        if type(value) is not str or not value or "\0" in value:
            raise NativeSourceError("conversation URI or session ID required")
        if _UUID_RE.fullmatch(value):
            native_id = _uuid(value, "session ID")
            return native_id, f"{provider}://{_URI_HOSTS[provider]}/{native_id}"
        try:
            parsed = urlsplit(value)
            has_port = parsed.port is not None
            has_userinfo = parsed.username is not None or parsed.password is not None
        except ValueError as error:
            raise NativeSourceError("unsupported native conversation URI") from error
        if (parsed.scheme != provider or parsed.query or parsed.fragment or
                has_userinfo or has_port or "@" in parsed.netloc or
                parsed.path.count("/") != 1 or ";" in parsed.path):
            raise NativeSourceError("unsupported native conversation URI")
        if parsed.netloc != _URI_HOSTS[provider]:
            raise NativeSourceError("unsupported native conversation URI")
        native_id = _uuid(parsed.path[1:], "session ID")
        canonical = f"{provider}://{_URI_HOSTS[provider]}/{native_id}"
        if value != canonical:
            raise NativeSourceError("native conversation URI must be canonical")
        return native_id, canonical

    @staticmethod
    def _project(db, project_id: str):
        row = db.execute("SELECT * FROM prism_projects WHERE id=?", (project_id,)).fetchone()
        if row is None:
            raise NativeSourceError("project not found")
        return row

    @staticmethod
    def _project_roots(db, project) -> tuple[Path, ...]:
        roots = []
        for value in [project["workspace"]]:
            try:
                root = _canonical_root(value)
            except NativeSourceError:
                root = None
            if root is not None:
                roots.append(root)
        try:
            rows = db.execute(
                "SELECT workspace FROM prism_repositories WHERE project_id=?",
                (project["id"],),
            ).fetchall()
        except Exception:
            rows = []
        for row in rows:
            try:
                root = _canonical_root(row["workspace"])
            except NativeSourceError:
                root = None
            if root is not None:
                roots.append(root)
        return tuple(dict.fromkeys(roots))

    def _authorize_attach(self, db, token: str, project_id: str) -> dict[str, Any]:
        principal = self.principals.authorize(token, "source.attach", project_id, db=db)
        if principal["role"] not in {"operator", "owner"}:
            raise NativeSourceError("native history import requires operator or owner authority")
        if principal["role"] == "operator" and principal["project_id"] is not None:
            raise NativeSourceError("native history import requires a global operator")
        return principal

    def _authorize_read(self, db, token: str, project_id: str) -> dict[str, Any]:
        last_error = None
        for action in ("source.read", "project.read"):
            try:
                return self.principals.authorize(token, action, project_id, db=db)
            except ValueError as error:
                last_error = error
        raise NativeSourceError("native history read is not authorized") from last_error

    @staticmethod
    def _route_base(route: Mapping[str, Any]) -> Path | None:
        value = route.get("history_root")
        if value is None:
            value = route.get("profile")
        base = _canonical_root(value)
        if base is not None and (base.name.casefold() in _CREDENTIAL_PATH_NAMES or
                                 base.suffix.casefold() in {".pem", ".key", ".p12", ".pfx"}):
            raise NativeSourceError("credential-bearing history root is not importable")
        if base is not None and base.exists() and not base.is_dir():
            raise NativeSourceError("native history root must be a directory")
        return base

    @classmethod
    def _history_roots(cls, route: Mapping[str, Any]) -> tuple[Path, ...]:
        base = cls._route_base(route)
        if base is None:
            return ()
        if route["provider"] == "codex":
            return (base,) if base.name == "sessions" else (base / "sessions",)
        if route["provider"] == "claude":
            return (base,) if base.name == "projects" else (base / "projects",)
        return (base,)

    @staticmethod
    def _walk_matches(root: Path, predicate) -> list[Path]:
        if not root.exists():
            return []
        if not root.is_dir():
            raise NativeSourceError("native history root is not a directory")
        _check_no_symlink_components(root)
        pending = [root]
        matches: list[Path] = []
        while pending:
            current = pending.pop()
            try:
                with os.scandir(current) as scan:
                    entries = sorted(scan, key=lambda item: item.name)
            except OSError as error:
                raise _Unavailable("native history is unavailable") from error
            for entry in entries:
                candidate = Path(entry.path)
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError as error:
                    raise _Unavailable("native history is unavailable") from error
                if stat.S_ISLNK(info.st_mode):
                    if predicate(entry.name):
                        raise NativeSourceError("native history symlinks are rejected")
                    continue
                if stat.S_ISDIR(info.st_mode):
                    pending.append(candidate)
                    continue
                if predicate(entry.name):
                    if not stat.S_ISREG(info.st_mode):
                        raise NativeSourceError("native history must be a regular file")
                    if info.st_nlink != 1:
                        raise NativeSourceError("hard-linked native history is rejected")
                    matches.append(candidate)
                    if len(matches) > 1:
                        return matches
        return matches

    def _call_locator(self, route: Mapping[str, Any], native_id: str):
        locator = self.transcript_locator
        if locator is None:
            raise _Unavailable("bridge transcript locator is not configured")
        try:
            signature = inspect.signature(locator)
            positional = [parameter for parameter in signature.parameters.values()
                          if parameter.kind in (parameter.POSITIONAL_ONLY,
                                                parameter.POSITIONAL_OR_KEYWORD)]
            varargs = any(parameter.kind == parameter.VAR_POSITIONAL
                          for parameter in signature.parameters.values())
        except (TypeError, ValueError):
            positional, varargs = [], True
        if varargs or len(positional) >= 2:
            first_name = positional[0].name.casefold() if positional else ""
            first = route
            if "provider" in first_name:
                first = route["provider"]
            elif "route_id" in first_name or first_name in {"id", "rid"}:
                first = route["id"]
            try:
                result = locator(first, native_id)
            except (AttributeError, TypeError):
                if first is route:
                    return locator(route["id"], native_id)
                raise
            if result is None and first is route and first_name not in {"route", "route_record", "config"}:
                return locator(route["id"], native_id)
            return result
        if len(positional) == 1:
            return locator(native_id)
        return locator()

    def _resolve_agy(self, route: Mapping[str, Any], native_id: str) -> tuple[Path, dict[str, Any]]:
        result = self._call_locator(route, native_id) if self.transcript_locator else self._agy_metadata(route, native_id)
        if result is None:
            raise _Unavailable("bridge transcript is unavailable")
        locator_id = None
        if isinstance(result, Mapping):
            locator_id = (result.get("native_session_id") or result.get("session_id") or
                          result.get("conversation_id") or result.get("run_id"))
            raw_path = result.get("path") or result.get("location")
        else:
            raw_path = result
        if locator_id is not None and locator_id != native_id:
            raise _Unavailable("bridge transcript identity does not match", "denied")
        path = _canonical_root(raw_path)
        if path is None:
            raise NativeSourceError("bridge transcript locator returned no safe path")
        if (path.name.casefold() in _CREDENTIAL_PATH_NAMES or
                path.suffix.casefold() in {".pem", ".key", ".p12", ".pfx"}):
            raise NativeSourceError("credential-bearing history is not importable")
        base = self._route_base(route)
        if base is not None and not _inside(path, (base,)):
            raise NativeSourceError("bridge transcript escaped its configured history root")
        resolver = {"resolver": "transcript_locator", "path": str(path)}
        if isinstance(result, Mapping) and result.get('native_metadata'):
            resolver['native_metadata'] = result['native_metadata']
        return path, resolver

    def _agy_metadata(self, route, native_id):
        root = self._route_base(route)
        if root is None:
            raise _Unavailable('native AGY history root is not configured')
        database = root / 'conversation_summaries.db'
        _check_no_symlink_components(database)
        try:
            with sqlite3.connect(database.as_uri() + '?mode=ro', uri=True) as db:
                row = db.execute('SELECT conversation_id,workspace_uris,step_count,last_modified_time '
                                 'FROM conversation_summaries WHERE conversation_id=?', (native_id,)).fetchone()
        except sqlite3.Error as error:
            raise _Unavailable('native AGY summary metadata is unavailable') from error
        if not row:
            raise _Unavailable('native AGY conversation is missing')
        uris = json.loads(row[1])
        workspaces = []
        for uri in uris:
            parsed = urlsplit(uri)
            if parsed.scheme != 'file' or parsed.netloc not in {'', 'localhost'}:
                raise NativeSourceError('native AGY workspace metadata is invalid')
            workspaces.append(str(Path(unquote(parsed.path))))
        # Existing bridge transcript.transcript_path() native layout, no derived transcript.
        path = root / 'brain' / native_id / '.system_generated/logs/transcript.jsonl'
        return {'path': str(path), 'conversation_id': native_id, 'native_metadata': {
            'conversation_id': row[0], 'workspaces': workspaces, 'step_count': row[2], 'modified_at': row[3]}}

    def _resolve(self, route: Mapping[str, Any], native_id: str) -> tuple[Path | None, dict[str, Any]]:
        provider = route["provider"]
        if provider == "antigravity":
            return self._resolve_agy(route, native_id)
        roots = self._history_roots(route)
        if not roots:
            raise _Unavailable("native history root is not configured")
        if provider == "codex":
            predicate = lambda name: name.startswith("rollout-") and name.endswith(f"{native_id}.jsonl")
        else:
            predicate = lambda name: name == f"{native_id}.jsonl"
        matches: list[Path] = []
        for root in roots:
            matches.extend(self._walk_matches(root, predicate))
            if len(matches) > 1:
                break
        if len(matches) > 1:
            raise _Unavailable("native history has ambiguous matches", "denied")
        if not matches:
            raise _Unavailable("native history is unavailable")
        path = matches[0]
        _check_no_symlink_components(path)
        return path, {"resolver": "profile_history", "path": str(path)}

    @staticmethod
    def _native_identity(route: Mapping[str, Any], route_id: str, native_id: str) -> dict[str, str]:
        return {
            "provider": route["provider"],
            "route_id": route_id,
            "session_id": native_id,
            "native_session_id": native_id,
        }

    @staticmethod
    def _public_row(row) -> dict[str, Any]:
        try:
            summary = json.loads(row["summary_json"] or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            summary = {}
        if not isinstance(summary, dict):
            summary = {}
        identity = summary.get("native_identity")
        if not isinstance(identity, dict):
            identity = {}
        identity = {key: value for key, value in identity.items()
                    if key in {"provider", "route_id", "session_id", "native_session_id"}}
        safe_summary = {key: value for key, value in summary.items()
                        if key in {"format", "size", "metadata_keys", "read_only", "reason"}}
        return {
            "id": row["id"],
            "project_id": row["project_id"],
            "kind": row["kind"],
            "location": row["location"],
            "uri": row["location"],
            "availability": row["availability"],
            "sha256": row["sha256"],
            "revision": row["revision"],
            "observed_at": row["observed_at"],
            "native_identity": identity,
            "summary": safe_summary,
        }

    @staticmethod
    def _private_handle(route: Mapping[str, Any], route_id: str, native_id: str,
                        uri: str, resolver: Mapping[str, Any]) -> dict[str, Any]:
        handle = {
            "provider": route["provider"],
            "route_id": route_id,
            "native_session_id": native_id,
            "source_uri": uri,
            "resolver": dict(resolver),
        }
        return handle

    def _persist(self, db, project_id: str, route: Mapping[str, Any], route_id: str,
                 native_id: str, uri: str, *, inspection: dict[str, Any] | None,
                 resolver: Mapping[str, Any], unavailable: _Unavailable | None = None):
        source_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"prism:{project_id}:conversation:{uri}"))
        old = db.execute(
            "SELECT * FROM prism_context_sources WHERE project_id=? AND kind='conversation' AND location=?",
            (project_id, uri),
        ).fetchone()
        if old is not None and old["native_handle_json"]:
            try:
                old_handle = json.loads(old["native_handle_json"])
            except (TypeError, ValueError, json.JSONDecodeError):
                old_handle = {}
            if (isinstance(old_handle, dict) and old_handle.get("route_id") not in (None, route_id)
                    and old["availability"] == "available"):
                raise NativeSourceError("native source is already attached through another route")
        identity = self._native_identity(route, route_id, native_id)
        if inspection is not None:
            availability = "available"
            digest = inspection["sha256"]
            revision = inspection["revision"]
            summary = {
                "format": "jsonl", "size": inspection["size"],
                "metadata_keys": inspection["metadata_keys"], "read_only": True,
                "native_identity": identity,
            }
        else:
            availability = unavailable.availability if unavailable else "missing"
            digest = old["sha256"] if old is not None else None
            revision = old["revision"] if old is not None else None
            summary = {"format": "jsonl", "read_only": True,
                       "native_identity": identity,
                       "reason": unavailable.reason if unavailable else "native history is unavailable"}
        handle = self._private_handle(route, route_id, native_id, uri, resolver)
        if inspection is not None:
            handle["attached_workspaces"] = list(inspection.get("workspaces", ()))
        db.execute(
            "INSERT INTO prism_context_sources "
            "(id,project_id,kind,location,native_handle_json,sha256,revision,availability,summary_json,observed_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(project_id,kind,location) DO UPDATE SET "
            "native_handle_json=excluded.native_handle_json,sha256=excluded.sha256,revision=excluded.revision,"
            "availability=excluded.availability,summary_json=excluded.summary_json,observed_at=excluded.observed_at",
            (source_id, project_id, "conversation", uri, _json(handle), digest, revision,
             availability, _json(summary), time.time()),
        )
        row = db.execute(
            "SELECT * FROM prism_context_sources WHERE project_id=? AND kind='conversation' AND location=?",
            (project_id, uri),
        ).fetchone()
        return self._public_row(row)

    def attach(self, project_id, uri_or_session_id, route_id, token):
        project_id = _uuid(project_id, "project ID")
        route = self._route(route_id)
        native_id, uri = self._parse_target(uri_or_session_id, route["provider"])
        route_id = route["id"]
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            principal = self._authorize_attach(db, token, project_id)
            project = self._project(db, project_id)
            roots = self._project_roots(db, project)
            base = self._route_base(route)
            resolver = {"resolver": "profile_history"}
            try:
                path, resolver = self._resolve(route, native_id)
                inspection = _inspect(path, native_id, resolver.get('native_metadata'))
                if principal['role'] == 'owner' and not _inside(path, roots):
                    workspaces = inspection.get('workspaces', [])
                    if not workspaces or not all(_inside(Path(value), roots) for value in workspaces):
                        raise NativeSourceError('owner may attach only native history for this project workspace')
            except _Unavailable as unavailable:
                inspection = None
                if principal["role"] == "owner" and route["provider"] == "antigravity":
                    # A bridge path is only known after the locator resolves it.
                    if base is None or not _inside(base, roots):
                        raise NativeSourceError("owner may attach only history within project roots")
                return self._persist(db, project_id, route, route_id, native_id, uri,
                                    inspection=None, resolver=resolver,
                                    unavailable=unavailable)
            return self._persist(db, project_id, route, route_id, native_id, uri,
                                 inspection=inspection, resolver=resolver)

    def _row(self, db, project_id: str, source_id: str):
        source_id = _uuid(source_id, "source ID")
        row = db.execute(
            "SELECT * FROM prism_context_sources WHERE project_id=? AND id=? AND kind='conversation'",
            (project_id, source_id),
        ).fetchone()
        if row is None:
            raise NativeSourceError("native source not found")
        return row

    @staticmethod
    def _handle(row) -> dict[str, Any]:
        try:
            value = json.loads(row["native_handle_json"] or "{}")
        except (TypeError, ValueError, json.JSONDecodeError) as error:
            raise NativeSourceError("native source resolver metadata is invalid") from error
        if not isinstance(value, dict):
            raise NativeSourceError("native source resolver metadata is invalid")
        return value

    def _refresh(self, db, row, *, for_read: bool) -> tuple[Any, Path | None, dict[str, Any] | None]:
        handle = self._handle(row)
        route_id = handle.get("route_id")
        native_id = handle.get("native_session_id")
        route = self._route(route_id)
        if route["provider"] != handle.get("provider"):
            raise NativeSourceError("native source route identity changed")
        try:
            path, resolver = self._resolve(route, native_id)
            old_path = (handle.get("resolver") or {}).get("path")
            if old_path and str(path) != old_path:
                raise _Unavailable("native history resolver location changed", "stale")
            inspection = _inspect(path, native_id, resolver.get('native_metadata'))
        except _Unavailable as unavailable:
            db.execute(
                "UPDATE prism_context_sources SET availability=?,summary_json=?,observed_at=? WHERE id=? AND project_id=?",
                (unavailable.availability,
                 _json({"format": "jsonl", "read_only": True,
                        "native_identity": {"provider": route["provider"], "route_id": route_id,
                                            "session_id": native_id, "native_session_id": native_id},
                        "reason": unavailable.reason}),
                 time.time(), row["id"], row["project_id"]),
            )
            if for_read:
                raise NativeSourceError(f"native source unavailable: {unavailable.reason}")
            return db.execute("SELECT * FROM prism_context_sources WHERE id=?", (row["id"],)).fetchone(), None, None
        if (row["sha256"] and inspection["sha256"] != row["sha256"]) or (
                row["revision"] and inspection["revision"] != row["revision"]):
            db.execute(
                "UPDATE prism_context_sources SET availability='stale',summary_json=?,observed_at=? WHERE id=? AND project_id=?",
                (_json({"format": "jsonl", "read_only": True,
                        "native_identity": {"provider": route["provider"], "route_id": route_id,
                                            "session_id": native_id, "native_session_id": native_id},
                        "reason": "native history changed"}),
                 time.time(), row["id"], row["project_id"]),
            )
            if for_read:
                raise NativeSourceError("native source is stale")
            return db.execute("SELECT * FROM prism_context_sources WHERE id=?", (row["id"],)).fetchone(), None, None
        if row["availability"] != "available":
            summary = {
                "format": "jsonl", "size": inspection["size"],
                "metadata_keys": inspection["metadata_keys"], "read_only": True,
                "native_identity": {"provider": route["provider"], "route_id": route_id,
                                    "session_id": native_id, "native_session_id": native_id},
            }
            handle["resolver"] = resolver
            db.execute(
                "UPDATE prism_context_sources SET native_handle_json=?,sha256=?,revision=?,availability='available',summary_json=?,observed_at=? WHERE id=? AND project_id=?",
                (_json(handle), inspection["sha256"], inspection["revision"], _json(summary),
                 time.time(), row["id"], row["project_id"]),
            )
            row = db.execute("SELECT * FROM prism_context_sources WHERE id=?", (row["id"],)).fetchone()
        if for_read and row["availability"] != "available":
            raise NativeSourceError("native source is unavailable")
        return row, path, inspection

    def metadata(self, project_id, source_id, token):
        project_id = _uuid(project_id, "project ID")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._authorize_read(db, token, project_id)
            row = self._row(db, project_id, source_id)
            row, _, _ = self._refresh(db, row, for_read=False)
            return self._public_row(row)

    def inspect_append(self, source, cursor, max_bytes=MAX_PAGE_BYTES, *, binding=None):
        """Project complete appended JSONL records without changing the store.

        ``cursor`` is the persisted ``prism_native_cursors`` row. An integer
        offset is accepted for a first scan; later scans should pass the row so
        its inode and committed-prefix digest can be checked.
        """
        if type(max_bytes) is not int or isinstance(max_bytes, bool) or not 1 <= max_bytes <= MAX_SOURCE_BYTES:
            raise NativeSourceError("max_bytes must be between 1 and the native history limit")
        source_id = _row_value(source, "id")
        project_id = _row_value(source, "project_id")
        if type(source_id) is not str or not source_id or type(project_id) is not str:
            raise NativeSourceError("native source row is invalid")

        if type(cursor) is int and not isinstance(cursor, bool):
            offset = cursor
            cursor_identity = {}
        elif cursor is None:
            offset = 0
            cursor_identity = {}
        else:
            offset = _row_value(cursor, "committed_byte_offset",
                                _row_value(cursor, "offset", None))
            cursor_identity = _row_value(cursor, "source_identity", {})
            if not isinstance(cursor_identity, Mapping):
                cursor_identity = {}
            cursor_identity = dict(cursor_identity)
            for target, names in {
                "device": ("source_device", "device"),
                "inode": ("source_inode", "inode"),
                "committed_prefix_sha256": ("committed_prefix_sha256",),
            }.items():
                for name in names:
                    value = _row_value(cursor, name)
                    if value is not None:
                        cursor_identity[target] = value
                        break
        if type(offset) is not int or isinstance(offset, bool) or offset < 0:
            raise NativeSourceError("native cursor offset is invalid")

        def result(state, *, items=(), next_cursor=offset, source_identity=None, **extra):
            value = {
                "items": list(items), "next_cursor": next_cursor,
                "source_identity": source_identity or {}, "state": state,
            }
            value.update(extra)
            return value

        try:
            handle = self._handle(source)
            route_id = _route_id(handle.get("route_id"))
            native_id = _uuid(handle.get("native_session_id"), "session ID")
            route = self._route(route_id)
            provider = route["provider"]
            if handle.get("provider") != provider:
                return result("stale", reason="route_identity_changed")
            if _row_value(source, "kind") not in (None, "conversation"):
                return result("stale", reason="source_kind_changed")
            if binding is not None:
                if (_row_value(binding, "project_id") != project_id or
                        _row_value(binding, "source_id") != source_id or
                        _row_value(binding, "route_id") != route_id or
                        _provider(_row_value(binding, "runtime")) != provider or
                        _row_value(binding, "native_session_id") != native_id):
                    return result("stale", reason="binding_identity_changed")
                if _row_value(binding, "state") == "stale":
                    return result("stale", reason="binding_stale")

            with self.store.connect() as db:
                project = self._project(db, project_id)
                project_roots = self._project_roots(db, project)
            if not project_roots:
                return result("unknown", reason="project_workspace_unavailable")

            workspace = None
            if binding is not None:
                raw_workspace = _row_value(binding, "workspace")
                workspace_path = _canonical_root(raw_workspace)
                if workspace_path is None or not _inside(workspace_path, project_roots):
                    return result("stale", reason="binding_workspace_changed")
                workspace = str(workspace_path)
                profile_scope = _row_value(binding, "profile_scope")
                if type(profile_scope) is not str or not profile_scope:
                    return result("stale", reason="binding_profile_missing")
                configured_profile = route.get("profile") or route.get("history_root")
                if type(configured_profile) is str and Path(configured_profile).is_absolute():
                    try:
                        configured_path = _canonical_root(configured_profile)
                        scope_path = _canonical_root(profile_scope)
                    except NativeSourceError:
                        configured_path = scope_path = None
                    if configured_path is None or scope_path != configured_path:
                        return result("stale", reason="binding_profile_changed")
                elif profile_scope not in {route_id, str(configured_profile)}:
                    return result("stale", reason="binding_profile_changed")
            else:
                workspace = None

            path, resolver = self._resolve(route, native_id)
            old_resolver = handle.get("resolver")
            old_path = old_resolver.get("path") if isinstance(old_resolver, Mapping) else None
            if path is None or not old_path or str(path) != old_path:
                return result("stale", reason="native_resolver_changed")
            if not _inside(path, project_roots) and provider == "antigravity" and self._route_base(route) is None:
                return result("stale", reason="native_workspace_changed")
            native_metadata = resolver.get("native_metadata")
            metadata_workspaces = []
            if isinstance(native_metadata, Mapping):
                workspaces = native_metadata.get("workspaces", [])
                if isinstance(workspaces, list):
                    if any(type(value) is not str or not Path(value).is_absolute()
                           for value in workspaces):
                        return result("stale", reason="native_workspace_changed")
                    metadata_workspaces = list(workspaces)
            attached_workspaces = handle.get("attached_workspaces")
            if isinstance(attached_workspaces, list):
                if any(type(value) is not str or not Path(value).is_absolute()
                       for value in attached_workspaces):
                    return result("stale", reason="attached_workspace_metadata_invalid")
            else:
                attached_workspaces = []
            if binding is not None:
                trusted_workspaces = [workspace]
                if any(not _inside(Path(value).resolve(strict=False), (Path(workspace),))
                       for value in metadata_workspaces):
                    return result("stale", reason="native_workspace_changed")
            else:
                trusted_workspaces = attached_workspaces or metadata_workspaces
                if attached_workspaces and any(
                        not _inside(Path(value).resolve(strict=False), tuple(map(Path, attached_workspaces)))
                        for value in metadata_workspaces):
                    return result("stale", reason="native_workspace_changed")
            if trusted_workspaces:
                workspace = tuple(str(_canonical_root(value)) for value in trusted_workspaces)

            stream, before = _secure_open(path, allow_growth=True)
            items = []
            position = offset
            parse_state = "current"
            reason = None
            try:
                if offset > before.st_size:
                    return result("stale", reason="native_history_truncated")
                if cursor_identity:
                    expected_device = cursor_identity.get("device")
                    expected_inode = cursor_identity.get("inode")
                    if ((expected_device is not None and expected_device != before.st_dev) or
                            (expected_inode is not None and expected_inode != before.st_ino)):
                        return result("stale", source_identity={"device": before.st_dev,
                                      "inode": before.st_ino}, reason="native_file_replaced")
                revision = _row_value(source, "revision") or ""
                revision_parts = str(revision).split(":")
                attached_inode = None
                if len(revision_parts) >= 4 and revision_parts[3].isdigit():
                    attached_inode = int(revision_parts[3])
                if attached_inode is not None and before.st_ino != attached_inode:
                    return result("stale", source_identity={"device": before.st_dev,
                                  "inode": before.st_ino}, reason="native_file_replaced")

                digest = hashlib.sha256()
                if offset:
                    expected_prefix = cursor_identity.get("committed_prefix_sha256")
                    if type(expected_prefix) is not str or not re.fullmatch(r"[0-9a-f]{64}", expected_prefix):
                        return result("unknown", source_identity={"device": before.st_dev,
                                      "inode": before.st_ino}, reason="cursor_prefix_unverified")
                    # ponytail: rehash the committed prefix per poll; persist chunk hashes if large histories make this slow.
                    digest = _hash_prefix(stream, offset)
                    if digest.hexdigest() != expected_prefix:
                        return result("stale", source_identity={"device": before.st_dev,
                                      "inode": before.st_ino}, reason="committed_prefix_changed")
                else:
                    summary = _row_value(source, "summary_json") or "{}"
                    try:
                        summary = json.loads(summary) if isinstance(summary, str) else summary
                    except (TypeError, ValueError, json.JSONDecodeError):
                        summary = {}
                    baseline_size = summary.get("size") if isinstance(summary, Mapping) else None
                    if type(baseline_size) is not int and len(revision_parts) >= 2 and revision_parts[1].isdigit():
                        baseline_size = int(revision_parts[1])
                    source_hash = _row_value(source, "sha256")
                    if (type(baseline_size) is not int or baseline_size < 0 or
                            type(source_hash) is not str or not re.fullmatch(r"[0-9a-f]{64}", source_hash) or
                            baseline_size > before.st_size):
                        return result("unknown", source_identity={"device": before.st_dev,
                                      "inode": before.st_ino}, reason="source_baseline_unverified")
                    baseline_digest = _hash_prefix(stream, baseline_size)
                    if baseline_digest.hexdigest() != source_hash:
                        return result("stale", source_identity={"device": before.st_dev,
                                      "inode": before.st_ino}, reason="attached_history_changed")
                    expected_prefix = cursor_identity.get("committed_prefix_sha256")
                    if expected_prefix is not None and expected_prefix != hashlib.sha256().hexdigest():
                        return result("stale", source_identity={"device": before.st_dev,
                                      "inode": before.st_ino}, reason="committed_prefix_changed")
                    digest = hashlib.sha256()

                stream.seek(offset)
                consumed = 0
                while position < before.st_size and consumed < max_bytes:
                    remaining = min(max_bytes - consumed, before.st_size - position)
                    line_offset = position
                    raw = stream.readline(remaining + 1)
                    if len(raw) > remaining:
                        parse_state, reason = (("current", "read_budget_reached") if consumed else
                                               ("unknown", "record_exceeds_read_limit"))
                        break
                    if not raw.endswith(b"\n"):
                        parse_state, reason = "current", "partial_record"
                        break
                    if raw.strip():
                        try:
                            record = json.loads(raw.decode("utf-8"))
                        except (UnicodeDecodeError, json.JSONDecodeError):
                            parse_state, reason = "unknown", "malformed_native_record"
                            break
                        if not isinstance(record, Mapping):
                            parse_state, reason = "unknown", "malformed_native_record"
                            break
                        try:
                            projected = parse_record(
                                provider, record, native_id, line_offset, raw, _redact,
                                workspace=workspace,
                            )
                        except NativeTimelineError:
                            parse_state, reason = "stale", "native_record_identity_changed"
                            break
                        items.extend(projected)
                    digest.update(raw)
                    position += len(raw)
                    consumed += len(raw)

                after_fd = os.fstat(stream.fileno())
            except OSError as error:
                raise NativeSourceError("native history could not be read") from error
            finally:
                stream.close()

            try:
                after_path = os.lstat(path)
            except OSError:
                return result("stale", reason="native_history_disappeared")
            same_open_file = (before.st_dev == after_fd.st_dev == after_path.st_dev and
                              before.st_ino == after_fd.st_ino == after_path.st_ino)
            if (not same_open_file or not stat.S_ISREG(after_fd.st_mode) or
                    not stat.S_ISREG(after_path.st_mode) or after_fd.st_nlink != 1 or
                    after_path.st_nlink != 1 or after_fd.st_size < before.st_size or
                    after_path.st_size < before.st_size or after_path.st_size < position):
                return result("stale", reason="native_history_replaced_or_shrunk")
            if (_stat_signature(before) != _stat_signature(after_fd) or
                    _stat_signature(before) != _stat_signature(after_path)):
                verify, verify_before = _secure_open(path, allow_growth=True)
                try:
                    if (verify_before.st_dev != before.st_dev or verify_before.st_ino != before.st_ino or
                            verify_before.st_size < before.st_size or verify_before.st_size < position):
                        return result("stale", reason="native_history_replaced_or_shrunk")
                    verified_prefix = _hash_prefix(verify, position).hexdigest()
                    verify_fd = os.fstat(verify.fileno())
                finally:
                    verify.close()
                verify_path = os.lstat(path)
                if (verify_fd.st_dev != before.st_dev or verify_fd.st_ino != before.st_ino or
                        verify_path.st_dev != before.st_dev or verify_path.st_ino != before.st_ino or
                        verify_fd.st_size < before.st_size or verify_path.st_size < before.st_size or
                        verify_path.st_size < position):
                    return result("stale", reason="native_history_replaced_or_shrunk")
                if verified_prefix != digest.hexdigest():
                    return result("stale", reason="committed_prefix_changed")
            source_identity = {
                "device": before.st_dev, "inode": before.st_ino,
                "committed_prefix_sha256": digest.hexdigest(),
            }
            return result(parse_state, items=items, next_cursor=position,
                          source_identity=source_identity, reason=reason,
                          has_more=position < before.st_size)
        except (_Unavailable, NativeSourceError, OSError):
            return result("stale", reason="native_source_unavailable")

    @staticmethod
    def _read_redacted_page(path: Path, cursor: int, limit: int) -> tuple[str, int, bool, int]:
        """Stream redacted lines so a credential cannot straddle two pages.

        Cursor values are offsets in the redacted UTF-8 stream.  This keeps a
        page bounded even when a replacement is longer than the original
        value, and avoids retaining a complete transcript in memory.
        """
        if type(cursor) is not int or isinstance(cursor, bool) or cursor < 0:
            raise NativeSourceError("cursor must be a non-negative integer")
        if type(limit) is not int or isinstance(limit, bool) or not 1 <= limit <= MAX_PAGE_BYTES:
            raise NativeSourceError("limit must be between 1 and 32768")
        stream, before = _secure_open(path)
        output = bytearray()
        position = 0
        redactions = 0
        has_more = False
        try:
            while True:
                raw = stream.readline()
                if not raw:
                    break
                try:
                    line = raw.decode("utf-8")
                except UnicodeDecodeError as error:
                    raise NativeSourceError("native source is not valid UTF-8") from error
                redacted, count = _redact(line)
                encoded = redacted.encode("utf-8")
                line_start = position
                position += len(encoded)
                if cursor >= position:
                    continue
                start = max(0, cursor - line_start)
                if start >= len(encoded):
                    continue
                if count:
                    redactions += count
                available = encoded[start:]
                remaining = limit - len(output)
                if len(available) > remaining:
                    piece = available[:remaining]
                    end = len(piece)
                    while end:
                        try:
                            piece[:end].decode("utf-8")
                            break
                        except UnicodeDecodeError as error:
                            if error.start == 0:
                                raise NativeSourceError("native source is not valid UTF-8") from error
                            end = error.start
                    if not end:
                        raise NativeSourceError("native source is not valid UTF-8")
                    output.extend(piece[:end])
                    has_more = True
                    break
                output.extend(available)
                if len(output) >= limit:
                    has_more = stream.tell() < before.st_size or cursor + len(output) < position
                    break
            after_fd = os.fstat(stream.fileno())
        except OSError as error:
            raise NativeSourceError("native source could not be read") from error
        finally:
            stream.close()
        try:
            after_path = os.lstat(path)
        except OSError as error:
            raise NativeSourceError("native source disappeared during read") from error
        if (_stat_signature(before) != _stat_signature(after_fd) or
                _stat_signature(before) != _stat_signature(after_path)):
            raise NativeSourceError("native source changed during read")
        if cursor > position:
            raise NativeSourceError("cursor is past the source")
        try:
            text = output.decode("utf-8")
        except UnicodeDecodeError as error:
            raise NativeSourceError("cursor is not a UTF-8 boundary") from error
        next_cursor = cursor + len(output)
        return text, next_cursor, has_more, redactions

    def read(self, project_id, source_id, token, cursor=0, limit=MAX_PAGE_BYTES):
        project_id = _uuid(project_id, "project ID")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._authorize_read(db, token, project_id)
            row = self._row(db, project_id, source_id)
            row, path, inspection = self._refresh(db, row, for_read=True)
            if path is None or inspection is None or row["availability"] != "available":
                raise NativeSourceError("native source is unavailable")
            text, next_cursor, has_more, redaction_count = self._read_redacted_page(path, cursor, limit)
            return {
                "source_id": row["id"],
                "cursor": cursor,
                "next_cursor": next_cursor if has_more else None,
                "source_hash": inspection["sha256"],
                "sha256": inspection["sha256"],
                "text": text,
                "content": text,
                "redacted": bool(redaction_count),
                "redactions": redaction_count,
                "truncated": has_more,
                "complete": not has_more,
            }


__all__ = ["NativeSources", "NativeSourceError", "MAX_SOURCE_BYTES", "MAX_PAGE_BYTES"]
