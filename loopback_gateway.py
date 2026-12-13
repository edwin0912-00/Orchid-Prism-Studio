"""Short-lived browser gateway for the private Prism service.

The gateway deliberately knows nothing about Prism state.  The callback is the
only backend seam, and it receives an opaque, server-side session context after
the browser has completed the one-use bootstrap handshake.
"""
from __future__ import annotations

from dataclasses import dataclass
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import re
import secrets
import stat
import threading
import time
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlencode, urlsplit
import uuid


MAX_BODY_BYTES = 64 * 1024
BOOTSTRAP_TTL = 60.0
SESSION_TTL = 15 * 60.0
MAX_ASSET_BYTES = 1024 * 1024

_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{16,256}$")
_DECIMAL_RE = re.compile(r"^(?:0|[1-9][0-9]*)$")
_LANE_RE = re.compile(r"(?:worker:[0-9a-f]{64}|attempt:[0-9a-f-]{36})\Z")

_ASSET_NAMES = frozenset(
    {
        "index.html",
        "app.js",
        "prism.js",
        "orchid.js",
        "gateway-client.js",
        "styles.css",
        "favicon.svg",
        "favicon.ico",
        "orchid-widget.html",
    }
)
_ASSET_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
}


def _valid_uuid(value: Any) -> bool:
    return isinstance(value, str) and bool(_UUID_RE.fullmatch(value)) and str(uuid.UUID(value)).lower() == value.lower()


def _safe_json(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


def _reject_constant(_value: str) -> None:
    raise ValueError("non-finite JSON number")


def _finite_float(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError("non-finite JSON number")
    return parsed


@dataclass(frozen=True)
class _Bootstrap:
    expires_at: float
    project_id: str | None


@dataclass(frozen=True)
class _Session:
    expires_at: float
    csrf: str
    context: Any
    project_id: str | None


class LoopbackGateway:
    """Serve a minimal authenticated browser surface on IPv4 loopback only."""

    def __init__(
        self,
        api: Callable[[str, str, Any, Any], dict[str, Any]],
        ui_dir: str | Path,
        session_factory: Callable[[str, float], Any] | None = None,
        session_closed: Callable[[Any], None] | None = None,
        clock: Callable[[], float] = time.time,
        port: int = 0,
    ) -> None:
        if not callable(api):
            raise TypeError("api must be callable")
        if not isinstance(port, int) or not 0 <= port <= 65535:
            raise ValueError("invalid gateway port")
        root = Path(ui_dir)
        if not root.is_absolute() or root.is_symlink() or not root.exists() or not root.is_dir():
            raise ValueError("ui_dir must be an existing canonical directory")
        root = root.resolve()

        self.api = api
        self.ui_dir = root
        self.session_factory = session_factory
        self.session_closed = session_closed
        self.clock = clock
        self.port = port
        self._lock = threading.RLock()
        self._bootstraps: dict[str, _Bootstrap] = {}
        self._sessions: dict[str, _Session] = {}
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._serving = threading.Event()
        self._closed = False

    @property
    def origin(self) -> str:
        server = self._server
        if server is None:
            raise RuntimeError("gateway has not started")
        return f"http://127.0.0.1:{server.server_address[1]}"

    @property
    def host(self) -> str:
        return self.origin.removeprefix("http://")

    def start(self) -> str:
        """Bind and start the owned server thread, returning its origin."""
        with self._lock:
            if self._closed:
                raise RuntimeError("gateway is closed")
            if self._server is not None:
                return self.origin

            handler = self._make_handler()
            # The explicit IPv4 address is part of the security boundary.
            server = ThreadingHTTPServer(("127.0.0.1", self.port), handler)
            server.daemon_threads = True
            server.block_on_close = True
            self._server = server
            self._thread = threading.Thread(
                target=self._serve,
                args=(server,),
                name="prism-loopback-gateway",
                daemon=True,
            )
            self._thread.start()
            self._serving.wait(timeout=1)
            return self.origin

    def _serve(self, server: ThreadingHTTPServer) -> None:  # pragma: no cover - exercised by HTTP tests
        self._serving.set()
        try:
            server.serve_forever(poll_interval=0.1)
        finally:
            self._serving.clear()

    def open(self, project_id: str | None = None) -> str:
        """Return a one-use bootstrap URL for the local panel."""
        if project_id is not None and not _valid_uuid(project_id):
            raise ValueError("project_id must be a UUID")
        self._purge_expired()
        self.start()
        nonce = secrets.token_hex(16)
        with self._lock:
            if self._closed:
                raise RuntimeError("gateway is closed")
            self._bootstraps[nonce] = _Bootstrap(float(self.clock()) + BOOTSTRAP_TTL, project_id)
        query = f"?{urlencode({'project_id': project_id})}" if project_id else ""
        return f"{self.origin}/index.html{query}#bootstrap={nonce}"

    def close(self) -> None:
        """Stop the server and revoke every active browser session."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            server = self._server
            thread = self._thread
            self._bootstraps.clear()
            sessions = list(self._sessions.values())
            self._sessions.clear()

        for session in sessions:
            self._notify_closed(session.context)
        if server is not None:
            if thread is not None:
                if self._serving.is_set():
                    server.shutdown()
                thread.join(timeout=5)
            server.server_close()
        with self._lock:
            self._server = None
            self._thread = None

    def _purge_expired(self) -> None:
        now = float(self.clock())
        with self._lock:
            for nonce, bootstrap in tuple(self._bootstraps.items()):
                if now >= bootstrap.expires_at:
                    self._bootstraps.pop(nonce, None)
            expired = [
                session
                for session_id, session in tuple(self._sessions.items())
                if now >= session.expires_at and self._sessions.pop(session_id, None) is not None
            ]
        for session in expired:
            self._notify_closed(session.context)

    def _notify_closed(self, context: Any) -> None:
        callback = self.session_closed
        if callback is None:
            return
        try:
            callback(context)
        except Exception:
            # Revocation is best effort at the callback boundary.  Never leak
            # callback details into an HTTP response or a server log.
            pass

    def _new_session(self, project_id: str | None) -> tuple[str, _Session]:
        session_id = secrets.token_urlsafe(32)
        expires_at = float(self.clock()) + SESSION_TTL
        context = session_id if self.session_factory is None else self.session_factory(session_id, expires_at)
        return session_id, _Session(expires_at, secrets.token_urlsafe(32), context, project_id)

    def _revoke(self, session_id: str) -> _Session | None:
        with self._lock:
            session = self._sessions.pop(session_id, None)
        if session is not None:
            self._notify_closed(session.context)
        return session

    def _session_for(self, request: BaseHTTPRequestHandler) -> tuple[str, _Session] | None:
        values = request.headers.get_all("Cookie", [])
        if len(values) != 1:
            return None
        session_id: str | None = None
        for part in values[0].split(";"):
            name, separator, value = part.strip().partition("=")
            if not separator:
                return None
            if name == "prism_session":
                if session_id is not None or not _TOKEN_RE.fullmatch(value):
                    return None
                session_id = value
        if session_id is None:
            return None
        with self._lock:
            session = self._sessions.get(session_id)
        return (session_id, session) if session is not None else None

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        gateway = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self) -> None:
                super().setup()
                self.connection.settimeout(10)

            def handle_one_request(self) -> None:
                gateway._purge_expired()
                super().handle_one_request()

            def log_message(self, *_args: Any) -> None:
                pass

            def log_error(self, *_args: Any) -> None:
                pass

            def send_error(self, code: int, *_args: Any) -> None:
                self._json(code, {"error": _ERRORS.get(code, "request rejected")})

            def _json(self, status: int, payload: dict[str, Any], extra: dict[str, str] | None = None) -> None:
                try:
                    body = _safe_json(payload)
                except (TypeError, ValueError, OverflowError, RecursionError):
                    status = 502
                    body = b'{"error":"invalid backend response"}'
                    payload = {}
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self._security_headers()
                if extra:
                    for key, value in extra.items():
                        self.send_header(key, value)
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    self.wfile.write(body)
                except OSError:
                    pass
                self.close_connection = True

            def _security_headers(self) -> None:
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Cross-Origin-Opener-Policy", "same-origin")
                self.send_header("Cross-Origin-Resource-Policy", "same-origin")
                self.send_header(
                    "Content-Security-Policy",
                    "default-src 'self'; script-src 'self'; style-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'",
                )

            def _asset(self, body: bytes, content_type: str) -> None:
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self._security_headers()
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    self.wfile.write(body)
                except OSError:
                    pass
                self.close_connection = True

            def _valid_headers(self, *, post: bool) -> bool:
                hosts = self.headers.get_all("Host", [])
                origins = self.headers.get_all("Origin", [])
                if len(hosts) != 1 or hosts[0] != gateway.host:
                    self._json(403, {"error": "forbidden"})
                    return False
                if len(origins) > 1 or (origins and origins[0] != gateway.origin):
                    self._json(403, {"error": "forbidden"})
                    return False
                if post and (not origins or origins[0] != gateway.origin):
                    self._json(403, {"error": "forbidden"})
                    return False
                transfer = self.headers.get_all("Transfer-Encoding", [])
                lengths = self.headers.get_all("Content-Length", [])
                if transfer or len(lengths) > 1 or any("," in value for value in lengths):
                    self._json(400, {"error": "invalid request"})
                    return False
                if not post and lengths:
                    if not _DECIMAL_RE.fullmatch(lengths[0].strip()) or int(lengths[0]) != 0:
                        self._json(400, {"error": "invalid request"})
                        return False
                return True

            def _body(self) -> tuple[bool, Any]:
                values = self.headers.get_all("Content-Length", [])
                if len(values) != 1 or not _DECIMAL_RE.fullmatch(values[0].strip()):
                    self._json(400, {"error": "invalid request"})
                    return False, None
                length = int(values[0])
                if length > MAX_BODY_BYTES:
                    self._json(413, {"error": "request body too large"})
                    return False, None
                try:
                    raw = self.rfile.read(length)
                except (OSError, TimeoutError):
                    self._json(400, {"error": "invalid request"})
                    return False, None
                if len(raw) != length:
                    self._json(400, {"error": "invalid request"})
                    return False, None
                if length == 0:
                    return True, None
                try:
                    return True, json.loads(
                        raw.decode("utf-8"), parse_constant=_reject_constant, parse_float=_finite_float
                    )
                except (UnicodeDecodeError, json.JSONDecodeError, ValueError, TypeError, RecursionError):
                    self._json(400, {"error": "invalid JSON"})
                    return False, None

            def _csrf(self, session: _Session) -> bool:
                values = self.headers.get_all("X-CSRF-Token", [])
                if len(values) != 1 or not hmac.compare_digest(values[0], session.csrf):
                    self._json(403, {"error": "forbidden"})
                    return False
                return True

            def _session_required(self) -> tuple[str, _Session] | None:
                session = gateway._session_for(self)
                if session is None:
                    self._json(401, {"error": "unauthorized"})
                return session

            def _call_api(self, method: str, target: str, data: Any, context: Any) -> None:
                try:
                    result = gateway.api(method, target, data, context)
                    if not isinstance(result, dict):
                        raise ValueError
                    self._json(200, result)
                except PermissionError:
                    self._json(403, {"error": "forbidden"})
                except ValueError:
                    self._json(400, {"error": "invalid or conflicting request"})
                except Exception:
                    self._json(502, {"error": "backend unavailable"})

            def _query(self, target: str, required: set[str], optional: set[str] = set()) -> dict[str, str] | None:
                parsed = urlsplit(target)
                if parsed.fragment:
                    self._json(400, {"error": "invalid request"})
                    return None
                values = parse_qs(parsed.query, keep_blank_values=True, strict_parsing=False)
                if set(values) - required - optional or any(len(items) != 1 for items in values.values()):
                    self._json(400, {"error": "invalid request"})
                    return None
                if not required.issubset(values):
                    self._json(400, {"error": "invalid request"})
                    return None
                result = {key: values[key][0] for key in values}
                for key, value in result.items():
                    if key == "project_id" and not _valid_uuid(value):
                        self._json(400, {"error": "invalid project"})
                        return None
                    if key == "operation_id" and not _valid_uuid(value):
                        self._json(400, {"error": "invalid operation"})
                        return None
                    if key == "after" and not _DECIMAL_RE.fullmatch(value):
                        self._json(400, {"error": "invalid cursor"})
                        return None
                return result

            def _handshake(self, body: Any) -> None:
                if not isinstance(body, dict) or set(body) not in ({"nonce"}, {"nonce", "project_id"}):
                    self._json(400, {"error": "invalid handshake"})
                    return
                nonce = body.get("nonce")
                if not isinstance(nonce, str) or not _TOKEN_RE.fullmatch(nonce):
                    self._json(403, {"error": "invalid bootstrap"})
                    return
                supplied_project = body.get("project_id")
                if supplied_project is not None and not _valid_uuid(supplied_project):
                    self._json(400, {"error": "invalid project"})
                    return
                gateway._purge_expired()
                with gateway._lock:
                    bootstrap = gateway._bootstraps.pop(nonce, None)
                if bootstrap is None or float(gateway.clock()) >= bootstrap.expires_at:
                    self._json(403, {"error": "invalid bootstrap"})
                    return
                if supplied_project is not None and supplied_project != bootstrap.project_id:
                    self._json(403, {"error": "invalid bootstrap"})
                    return
                try:
                    session_id, session = gateway._new_session(bootstrap.project_id)
                except Exception:
                    self._json(502, {"error": "session unavailable"})
                    return
                with gateway._lock:
                    closed = gateway._closed
                    if not closed:
                        gateway._sessions[session_id] = session
                if closed:
                    gateway._notify_closed(session.context)
                    self._json(503, {"error": "gateway unavailable"})
                    return
                cookie = (
                    f"prism_session={session_id}; Path=/; HttpOnly; SameSite=Strict; Max-Age={int(SESSION_TTL)}"
                )
                self._json(
                    200,
                    {"csrf": session.csrf, "expires_at": session.expires_at, "project_id": session.project_id},
                    {"Set-Cookie": cookie},
                )

            def do_GET(self) -> None:  # noqa: N802 - stdlib handler API
                if not self._valid_headers(post=False):
                    return
                parsed = urlsplit(self.path)
                if gateway._serve_asset(self, parsed):
                    return
                target = self.path
                session = self._session_required()
                if session is None:
                    return
                if parsed.path == "/descriptor":
                    if parsed.query:
                        self._json(404, {"error": "unknown endpoint"})
                        return
                elif parsed.path == "/snapshot":
                    if not parsed.query:
                        pass
                    elif self._query(target, set(), {"project_id"}) is None:
                        return
                elif parsed.path == "/session":
                    if parsed.query:
                        self._json(404, {"error": "unknown endpoint"})
                        return
                    self._json(
                        200,
                        {
                            "csrf": session[1].csrf,
                            "expires_at": session[1].expires_at,
                            "project_id": session[1].project_id,
                        },
                    )
                    return
                elif parsed.path == "/events":
                    if self._query(target, {"project_id", "after"}) is None:
                        return
                elif parsed.path == "/timeline":
                    query = self._query(target, {"project_id", "after", "limit"}, {"before"})
                    if query is None:
                        return
                    after, limit = query["after"], query["limit"]
                    before = query.get("before")
                    if (len(after) > 18 or len(limit) > 3 or not 1 <= int(limit) <= 100 or
                            (before is not None and (not _DECIMAL_RE.fullmatch(before) or
                                                     len(before) > 18 or int(before) < 1 or int(after) != 0))):
                        self._json(400, {"error": "invalid timeline cursor or limit"})
                        return
                elif parsed.path == "/runtime":
                    query = self._query(target, {"project_id", "after_message", "after_event"},
                                        {"selected_lane_id"})
                    if query is None:
                        return
                    if (any(not _DECIMAL_RE.fullmatch(query[key]) or len(query[key]) > 18
                            for key in ("after_message", "after_event")) or
                            ("selected_lane_id" in query and
                             not _LANE_RE.fullmatch(query["selected_lane_id"]))):
                        self._json(400, {"error": "invalid runtime cursor or lane"})
                        return
                elif parsed.path == "/result":
                    if self._query(target, {"operation_id"}) is None:
                        return
                else:
                    self._json(404, {"error": "unknown endpoint"})
                    return
                self._call_api("GET", target, None, session[1].context)

            def do_POST(self) -> None:  # noqa: N802 - stdlib handler API
                if not self._valid_headers(post=True):
                    return
                parsed = urlsplit(self.path)
                ok, body = self._body()
                if not ok:
                    return
                if parsed.path == "/handshake" and not parsed.query:
                    self._handshake(body)
                    return
                if parsed.path not in {"/actions", "/close"} or parsed.query:
                    self._json(404, {"error": "unknown endpoint"})
                    return
                session = self._session_required()
                if session is None:
                    return
                if not self._csrf(session[1]):
                    return
                if parsed.path == "/actions" and not isinstance(body, dict):
                    self._json(400, {"error": "action must be an object"})
                    return
                if parsed.path == "/close":
                    if body not in (None, {}):
                        self._json(400, {"error": "invalid close request"})
                        return
                    gateway._revoke(session[0])
                    self._json(200, {"closed": True})
                    return
                self._call_api("POST", "/actions", body, session[1].context)

            def do_HEAD(self) -> None:  # noqa: N802 - stdlib handler API
                self._json(405, {"error": "method not allowed"})

            def do_PUT(self) -> None:  # noqa: N802 - stdlib handler API
                self._json(405, {"error": "method not allowed"})

            def do_DELETE(self) -> None:  # noqa: N802 - stdlib handler API
                self._json(405, {"error": "method not allowed"})

        return Handler

    def _serve_asset(self, handler: BaseHTTPRequestHandler, parsed: Any) -> bool:
        path = unquote(parsed.path)
        if path == "/":
            path = "/index.html"
        if path.startswith("/assets/"):
            name = path.removeprefix("/assets/")
        elif path.startswith("/"):
            name = path[1:]
        else:
            return False
        if not name or "/" in name or "\\" in name or "\x00" in name or name in {".", ".."}:
            if path == "/" or path.startswith("/assets/") or path.endswith((".html", ".js", ".css", ".svg", ".ico")):
                handler._json(404, {"error": "asset unavailable"})  # type: ignore[attr-defined]
                return True
            return False
        if name not in _ASSET_NAMES or Path(name).suffix.lower() not in _ASSET_TYPES:
            if path.startswith("/assets/") or name in {"loopback_gateway.py", "service.py", "state.sqlite", "access-token"}:
                handler._json(404, {"error": "asset unavailable"})  # type: ignore[attr-defined]
                return True
            return False
        candidate = self.ui_dir / name
        fd = -1
        try:
            fd = os.open(candidate, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_ASSET_BYTES:
                raise OSError("asset rejected")
            data = os.read(fd, MAX_ASSET_BYTES + 1)
            if len(data) > MAX_ASSET_BYTES:
                raise OSError("asset too large")
        except (OSError, RuntimeError):
            handler._json(404, {"error": "asset unavailable"})  # type: ignore[attr-defined]
            return True
        finally:
            if fd >= 0:
                os.close(fd)
        handler._asset(data, _ASSET_TYPES[candidate.suffix.lower()])  # type: ignore[attr-defined]
        return True


_ERRORS = {
    400: "bad request",
    401: "unauthorized",
    403: "forbidden",
    404: "not found",
    405: "method not allowed",
    413: "request body too large",
    502: "backend unavailable",
    503: "gateway unavailable",
}


__all__ = ["BOOTSTRAP_TTL", "MAX_ASSET_BYTES", "MAX_BODY_BYTES", "SESSION_TTL", "LoopbackGateway"]
