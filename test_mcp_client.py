"""Unit tests for Orchid MCP client and server."""
from __future__ import annotations

import http.client
import io
import json
import os
from pathlib import Path
import shutil
import socket
import stat
import sys
import tempfile
from typing import Any
import unittest

from orchid_mcp import BackendClient, BackendError, OrchidError, _panel_task_attempt, validate_id


class FakeResponse:
    """Mock HTTP response for testing."""

    def __init__(self, status: int = 200, body: bytes = b'{"status": "ok"}', headers: dict[str, str] | None = None):
        self.status = status
        self._body = body
        self._headers = headers or {}
        self._pos = 0

    def getheader(self, name: str, default: Any = None) -> Any:
        for k, v in self._headers.items():
            if k.lower() == name.lower():
                return v
        return default

    def read(self, amt: int | None = None) -> bytes:
        if amt is None:
            chunk = self._body[self._pos:]
            self._pos = len(self._body)
            return chunk
        chunk = self._body[self._pos:self._pos + amt]
        self._pos += len(chunk)
        return chunk


class FakeConnection:
    """Mock HTTPConnection recording exact arguments, headers, and body."""

    def __init__(self, address: str, timeout: int = 180):
        self.address = address
        self.timeout = timeout
        self.closed = False
        self.recorded_requests: list[dict[str, Any]] = []
        self.response = FakeResponse(200, b'{"ok": true}')
        self.fail_on_request: Exception | None = None
        self.fail_on_getresponse: Exception | None = None

    def request(self, method: str, path: str, body: bytes | None = None, headers: dict[str, str] | None = None) -> None:
        if self.fail_on_request:
            raise self.fail_on_request
        self.recorded_requests.append({
            'method': method,
            'path': path,
            'body': body,
            'headers': dict(headers) if headers else {},
        })
        if hasattr(self.response, '_pos'):
            self.response._pos = 0

    def getresponse(self) -> FakeResponse:
        if self.fail_on_getresponse:
            raise self.fail_on_getresponse
        return self.response

    def close(self) -> None:
        self.closed = True


class TestOrchidMCPClient(unittest.TestCase):
    """Test suite covering all Orchid MCP client invariants and requirements."""

    def setUp(self) -> None:
        self.temp_root = Path(tempfile.mkdtemp()).resolve()
        os.chmod(self.temp_root, 0o700)
        self.state_dir = self.temp_root / "state"
        self.state_dir.mkdir(mode=0o700)
        self.valid_token = "a" * 64
        self.token_file = self.state_dir / "access-token"
        self._write_token(self.valid_token)
        self.socket_path = self.state_dir / "orchid.sock"

    def tearDown(self) -> None:
        shutil.rmtree(self.temp_root, ignore_errors=True)

    def _write_token(self, token: str, mode: int = 0o600) -> None:
        if self.token_file.exists():
            self.token_file.unlink()
        fd = os.open(self.token_file, os.O_CREAT | os.O_WRONLY, mode)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(token + "\n")
        os.chmod(self.token_file, mode)

    # -------------------------------------------------------------------------
    # 1. FakeConnection exact argv, headers, and body
    # -------------------------------------------------------------------------
    def test_fake_connection_exact_argv_headers_body_get(self) -> None:
        fake_conn = FakeConnection(str(self.socket_path), timeout=180)
        client = BackendClient(self.state_dir, connection_factory=lambda addr, timeout=180: fake_conn)

        res = client.request('GET', '/health')
        self.assertEqual(res, {"ok": True})
        self.assertEqual(fake_conn.address, str(self.socket_path))
        self.assertEqual(fake_conn.timeout, 180)
        self.assertEqual(len(fake_conn.recorded_requests), 1)

        req = fake_conn.recorded_requests[0]
        self.assertEqual(req['method'], 'GET')
        self.assertEqual(req['path'], '/health')
        self.assertIsNone(req['body'])
        self.assertEqual(req['headers'], {'Authorization': f'Bearer {self.valid_token}'})
        self.assertTrue(fake_conn.closed)

    def test_fake_connection_exact_argv_headers_body_post(self) -> None:
        fake_conn = FakeConnection(str(self.socket_path), timeout=180)
        client = BackendClient(self.state_dir, connection_factory=lambda addr, timeout=180: fake_conn)

        payload = {'key': 'test-key', 'task': 'run-tests', 'workspace': '/ws/test'}
        res = client.request('POST', '/jobs', payload)
        self.assertEqual(res, {"ok": True})

        req = fake_conn.recorded_requests[0]
        expected_body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        self.assertEqual(req['method'], 'POST')
        self.assertEqual(req['path'], '/jobs')
        self.assertEqual(req['body'], expected_body)
        self.assertEqual(req['headers'], {
            'Authorization': f'Bearer {self.valid_token}',
            'Content-Type': 'application/json',
            'Content-Length': str(len(expected_body)),
        })
        self.assertTrue(fake_conn.closed)

    # -------------------------------------------------------------------------
    # 2. validate_id and input validation
    # -------------------------------------------------------------------------
    def test_validate_id_valid(self) -> None:
        self.assertEqual(validate_id("job-123"), "job-123")
        self.assertEqual(validate_id("attempt_456"), "attempt_456")
        self.assertEqual(validate_id("abc.def"), "abc.def")

    def test_validate_id_invalid(self) -> None:
        invalid_cases = [
            "",  # empty
            "job 1",  # whitespace space
            "job\t1",  # whitespace tab
            "job\n1",  # whitespace newline
            "job/1",  # slash
            "job\\1",  # backslash
            "../job",  # dotdot
            "job/../1",  # dotdot inside
            "..",  # just dotdot
            "job?query=1",  # question mark
            "job#fragment",  # hash
            "job\0null",  # NUL byte
        ]
        for val in invalid_cases:
            with self.subTest(val=val):
                with self.assertRaises(ValueError):
                    validate_id(val)

        with self.assertRaises(ValueError):
            validate_id(None)  # type: ignore

    # -------------------------------------------------------------------------
    # 3. Missing, symlink, hardlink, and public credentials
    # -------------------------------------------------------------------------
    def test_state_dir_validation(self) -> None:
        # Relative path
        with self.assertRaises(ValueError):
            BackendClient("relative/path")

        # Non-existent path
        with self.assertRaises(ValueError):
            BackendClient(self.temp_root / "nonexistent")

        # Symlinked state directory
        symlink_dir = self.temp_root / "sym_state"
        symlink_dir.symlink_to(self.state_dir)
        with self.assertRaises(ValueError):
            BackendClient(symlink_dir)

        # Public/group permissions on state directory
        public_dir = self.temp_root / "public_dir"
        public_dir.mkdir(mode=0o755)
        with self.assertRaises(ValueError):
            BackendClient(public_dir)

    def test_revalidate_state_dir_on_every_token_read(self) -> None:
        fake_conn = FakeConnection(str(self.socket_path), timeout=180)
        client = BackendClient(self.state_dir, connection_factory=lambda addr, timeout=180: fake_conn)
        self.assertEqual(client.request('GET', '/health'), {"ok": True})

        # Change state_dir permissions to public (0755)
        os.chmod(self.state_dir, 0o755)
        with self.assertRaises(BackendError) as ctx:
            client.request('GET', '/health')
        self.assertEqual(str(ctx.exception), "invalid auth")
        self.assertIsNone(ctx.exception.__cause__)

        # Restore permissions
        os.chmod(self.state_dir, 0o700)
        self.assertEqual(client.request('GET', '/health'), {"ok": True})

    def test_credentials_missing_token(self) -> None:
        self.token_file.unlink()
        fake_conn = FakeConnection(str(self.socket_path), timeout=180)
        client = BackendClient(self.state_dir, connection_factory=lambda addr, timeout=180: fake_conn)
        with self.assertRaises(BackendError) as ctx:
            client.request('GET', '/health')
        self.assertEqual(str(ctx.exception), "invalid auth")
        self.assertIsNone(ctx.exception.__cause__)

    def test_credentials_symlink_token(self) -> None:
        real_token = self.temp_root / "outside_token"
        fd = os.open(real_token, os.O_CREAT | os.O_WRONLY, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write("a" * 64 + "\n")
        self.token_file.unlink()
        self.token_file.symlink_to(real_token)

        fake_conn = FakeConnection(str(self.socket_path), timeout=180)
        client = BackendClient(self.state_dir, connection_factory=lambda addr, timeout=180: fake_conn)
        with self.assertRaises(BackendError) as ctx:
            client.request('GET', '/health')
        self.assertEqual(str(ctx.exception), "invalid auth")
        self.assertIsNone(ctx.exception.__cause__)

    def test_credentials_hardlink_token(self) -> None:
        hardlink_path = self.temp_root / "hardlink_token"
        os.link(self.token_file, hardlink_path)

        fake_conn = FakeConnection(str(self.socket_path), timeout=180)
        client = BackendClient(self.state_dir, connection_factory=lambda addr, timeout=180: fake_conn)
        with self.assertRaises(BackendError) as ctx:
            client.request('GET', '/health')
        self.assertEqual(str(ctx.exception), "invalid auth")
        self.assertIsNone(ctx.exception.__cause__)
        hardlink_path.unlink()

    def test_credentials_public_token_mode(self) -> None:
        self._write_token(self.valid_token, mode=0o644)
        fake_conn = FakeConnection(str(self.socket_path), timeout=180)
        client = BackendClient(self.state_dir, connection_factory=lambda addr, timeout=180: fake_conn)
        with self.assertRaises(BackendError) as ctx:
            client.request('GET', '/health')
        self.assertEqual(str(ctx.exception), "invalid auth")
        self.assertIsNone(ctx.exception.__cause__)

    def test_credentials_token_length_bounds(self) -> None:
        # Too short (< 32 chars)
        self._write_token("a" * 31)
        fake_conn = FakeConnection(str(self.socket_path), timeout=180)
        client = BackendClient(self.state_dir, connection_factory=lambda addr, timeout=180: fake_conn)
        with self.assertRaises(BackendError) as ctx:
            client.request('GET', '/health')
        self.assertEqual(str(ctx.exception), "invalid auth")

        # Too long (> 128 chars)
        self._write_token("a" * 129)
        with self.assertRaises(BackendError) as ctx:
            client.request('GET', '/health')
        self.assertEqual(str(ctx.exception), "invalid auth")

        # Exactly 32 chars (allowed)
        self._write_token("b" * 32)
        self.assertEqual(client.request('GET', '/health'), {"ok": True})

        # Exactly 128 chars (allowed)
        self._write_token("c" * 128)
        self.assertEqual(client.request('GET', '/health'), {"ok": True})

    def test_credentials_reject_whitespace_control_and_non_ascii(self) -> None:
        invalid_tokens = [
            "a" * 20 + " " + "b" * 20,  # internal space
            "a" * 20 + "\t" + "b" * 20,  # internal tab
            "a" * 20 + "\r" + "b" * 20,  # carriage return
            "a" * 20 + "\0" + "b" * 20,  # NUL character
            "a" * 20 + "\x1b" + "b" * 20,  # escape/control character
            "a" * 20 + "\x7f" + "b" * 20,  # DEL character
            "a" * 20 + "€" + "b" * 20,  # non-ASCII unicode
        ]
        for token in invalid_tokens:
            with self.subTest(token=token):
                self._write_token(token)
                fake_conn = FakeConnection(str(self.socket_path), timeout=180)
                client = BackendClient(self.state_dir, connection_factory=lambda addr, timeout=180: fake_conn)
                with self.assertRaises(BackendError) as ctx:
                    client.request('GET', '/health')
                self.assertEqual(str(ctx.exception), "invalid auth")
                self.assertNotIn("Authorization", str(ctx.exception))
                self.assertNotIn(token, str(ctx.exception))
                self.assertIsNone(ctx.exception.__cause__)

    def test_credentials_never_reads_reviewer_token(self) -> None:
        self.token_file.unlink()
        reviewer_token_file = self.state_dir / "reviewer-token"
        fd = os.open(reviewer_token_file, os.O_CREAT | os.O_WRONLY, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write("r" * 64 + "\n")

        fake_conn = FakeConnection(str(self.socket_path), timeout=180)
        client = BackendClient(self.state_dir, connection_factory=lambda addr, timeout=180: fake_conn)
        with self.assertRaises(BackendError) as ctx:
            client.request('GET', '/health')
        self.assertEqual(str(ctx.exception), "invalid auth")
        reviewer_token_file.unlink()

    # -------------------------------------------------------------------------
    # 4. Token rotation
    # -------------------------------------------------------------------------
    def test_token_rotation(self) -> None:
        fake_conn1 = FakeConnection(str(self.socket_path), timeout=180)
        fake_conn2 = FakeConnection(str(self.socket_path), timeout=180)
        conns = [fake_conn1, fake_conn2]

        client = BackendClient(self.state_dir, connection_factory=lambda addr, timeout=180: conns.pop(0))

        token1 = "1" * 64
        self._write_token(token1)
        client.request('GET', '/health')
        self.assertEqual(fake_conn1.recorded_requests[0]['headers']['Authorization'], f'Bearer {token1}')

        token2 = "2" * 64
        self._write_token(token2)
        client.request('GET', '/health')
        self.assertEqual(fake_conn2.recorded_requests[0]['headers']['Authorization'], f'Bearer {token2}')

    # -------------------------------------------------------------------------
    # 5. Sanitization of 403, 500, malformed, oversize, and no leak
    # -------------------------------------------------------------------------
    def test_sanitization_403(self) -> None:
        fake_conn = FakeConnection(str(self.socket_path), timeout=180)
        fake_conn.response = FakeResponse(403, b'{"error": "forbidden"}')
        client = BackendClient(self.state_dir, connection_factory=lambda addr, timeout=180: fake_conn)

        with self.assertRaises(BackendError) as ctx:
            client.request('GET', '/health')
        self.assertEqual(str(ctx.exception), "invalid auth")
        self.assertNotIn("forbidden", str(ctx.exception))
        self.assertNotIn(self.valid_token, str(ctx.exception))
        self.assertIsNone(ctx.exception.__cause__)
        self.assertTrue(fake_conn.closed)

    def test_sanitization_500(self) -> None:
        fake_conn = FakeConnection(str(self.socket_path), timeout=180)
        fake_conn.response = FakeResponse(500, b'{"error": "internal crash with database password"}')
        client = BackendClient(self.state_dir, connection_factory=lambda addr, timeout=180: fake_conn)

        with self.assertRaises(BackendError) as ctx:
            client.request('GET', '/health')
        self.assertEqual(str(ctx.exception), "transport error")
        self.assertNotIn("internal crash", str(ctx.exception))
        self.assertNotIn("password", str(ctx.exception))
        self.assertIsNone(ctx.exception.__cause__)
        self.assertTrue(fake_conn.closed)

    def test_sanitization_malformed_json(self) -> None:
        fake_conn = FakeConnection(str(self.socket_path), timeout=180)
        fake_conn.response = FakeResponse(200, b'Not valid JSON {')
        client = BackendClient(self.state_dir, connection_factory=lambda addr, timeout=180: fake_conn)

        with self.assertRaises(BackendError) as ctx:
            client.request('GET', '/health')
        self.assertEqual(str(ctx.exception), "invalid body")
        self.assertNotIn("Not valid JSON", str(ctx.exception))
        self.assertIsNone(ctx.exception.__cause__)
        self.assertTrue(fake_conn.closed)

    def test_sanitization_non_dict_json(self) -> None:
        for non_dict in [b'[1, 2, 3]', b'"just a string"', b'12345', b'true']:
            with self.subTest(body=non_dict):
                fake_conn = FakeConnection(str(self.socket_path), timeout=180)
                fake_conn.response = FakeResponse(200, non_dict)
                client = BackendClient(self.state_dir, connection_factory=lambda addr, timeout=180: fake_conn)

                with self.assertRaises(BackendError) as ctx:
                    client.request('GET', '/health')
                self.assertEqual(str(ctx.exception), "invalid body")
                self.assertIsNone(ctx.exception.__cause__)
                self.assertTrue(fake_conn.closed)

    def test_sanitization_oversize_response_via_content_length(self) -> None:
        fake_conn = FakeConnection(str(self.socket_path), timeout=180)
        fake_conn.response = FakeResponse(200, b'{"ok": true}', headers={'Content-Length': str(1024 * 1024 + 1)})
        client = BackendClient(self.state_dir, connection_factory=lambda addr, timeout=180: fake_conn)

        with self.assertRaises(BackendError) as ctx:
            client.request('GET', '/health')
        self.assertEqual(str(ctx.exception), "invalid body")
        self.assertIsNone(ctx.exception.__cause__)
        self.assertTrue(fake_conn.closed)

    def test_sanitization_oversize_response_via_stream(self) -> None:
        fake_conn = FakeConnection(str(self.socket_path), timeout=180)
        oversized_data = b'{"k": "' + b'x' * (1024 * 1024) + b'"}'
        fake_conn.response = FakeResponse(200, oversized_data)
        client = BackendClient(self.state_dir, connection_factory=lambda addr, timeout=180: fake_conn)

        with self.assertRaises(BackendError) as ctx:
            client.request('GET', '/health')
        self.assertEqual(str(ctx.exception), "invalid body")
        self.assertIsNone(ctx.exception.__cause__)
        self.assertTrue(fake_conn.closed)

    # -------------------------------------------------------------------------
    # 6. Closure on errors
    # -------------------------------------------------------------------------
    def test_closure_on_request_transport_exception(self) -> None:
        fake_conn = FakeConnection(str(self.socket_path), timeout=180)
        fake_conn.fail_on_request = socket.timeout("timed out")
        client = BackendClient(self.state_dir, connection_factory=lambda addr, timeout=180: fake_conn)

        with self.assertRaises(BackendError) as ctx:
            client.request('GET', '/health')
        self.assertEqual(str(ctx.exception), "transport error")
        self.assertNotIn("timed out", str(ctx.exception))
        self.assertIsNone(ctx.exception.__cause__)
        self.assertTrue(fake_conn.closed)

    def test_closure_on_getresponse_transport_exception(self) -> None:
        fake_conn = FakeConnection(str(self.socket_path), timeout=180)
        fake_conn.fail_on_getresponse = http.client.RemoteDisconnected("disconnected")
        client = BackendClient(self.state_dir, connection_factory=lambda addr, timeout=180: fake_conn)

        with self.assertRaises(BackendError) as ctx:
            client.request('GET', '/health')
        self.assertEqual(str(ctx.exception), "transport error")
        self.assertNotIn("disconnected", str(ctx.exception))
        self.assertIsNone(ctx.exception.__cause__)
        self.assertTrue(fake_conn.closed)

    def test_closure_on_connection_refused(self) -> None:
        fake_conn = FakeConnection(str(self.socket_path), timeout=180)
        fake_conn.fail_on_request = ConnectionRefusedError("connection refused")
        client = BackendClient(self.state_dir, connection_factory=lambda addr, timeout=180: fake_conn)

        with self.assertRaises(BackendError) as ctx:
            client.request('GET', '/health')
        self.assertEqual(str(ctx.exception), "missing backend")
        self.assertNotIn("connection refused", str(ctx.exception))
        self.assertIsNone(ctx.exception.__cause__)
        self.assertTrue(fake_conn.closed)

    # -------------------------------------------------------------------------
    # 7. No fallback transport without injected factory
    # -------------------------------------------------------------------------
    def test_no_fallback_transport_without_factory(self) -> None:
        client = BackendClient(self.state_dir, connection_factory=None)
        # Without service module available / without live socket, must raise missing backend
        with self.assertRaises(BackendError) as ctx:
            client.request('GET', '/health')
        self.assertEqual(str(ctx.exception), "missing backend")
        self.assertIsNone(ctx.exception.__cause__)

    # -------------------------------------------------------------------------
    # 8. Server & Tool creation and structural properties
    # -------------------------------------------------------------------------
    def test_server_tools_structure_and_behavior(self) -> None:
        # Mock minimal MCP SDK classes to test create_server without requiring SDK at import time
        fake_tools: dict[str, Any] = {}
        fake_annotations: dict[str, Any] = {}

        class MockToolAnnotations:
            def __init__(self, readOnlyHint: bool = False, destructiveHint: bool = False):
                self.readOnlyHint = readOnlyHint
                self.destructiveHint = destructiveHint

        class MockFastMCP:
            def __init__(self, name: str = "", log_level: str = ""):
                self.name = name
                self.log_level = log_level

            def tool(self, name: str | None = None, annotations: Any = None, structured_output: bool | None = None):
                def decorator(fn: Any) -> Any:
                    tool_name = name or fn.__name__
                    fake_tools[tool_name] = fn
                    fake_annotations[tool_name] = annotations
                    return fn
                return decorator

        # Inject mock mcp modules
        mock_mcp = type(sys)('mcp')
        mock_mcp_server = type(sys)('mcp.server')
        mock_mcp_fastmcp = type(sys)('mcp.server.fastmcp')
        mock_mcp_fastmcp.FastMCP = MockFastMCP
        mock_mcp_types = type(sys)('mcp.types')
        mock_mcp_types.ToolAnnotations = MockToolAnnotations

        sys.modules['mcp'] = mock_mcp
        sys.modules['mcp.server'] = mock_mcp_server
        sys.modules['mcp.server.fastmcp'] = mock_mcp_fastmcp
        sys.modules['mcp.types'] = mock_mcp_types

        try:
            from orchid_mcp import create_server

            recorded_client_calls: list[tuple[str, str, Any]] = []

            class MockClient(BackendClient):
                def __init__(self, state_dir: Any):
                    super().__init__(state_dir, connection_factory=lambda *a, **kw: None)

                def request(self, method: str, path: str, data: Any = None) -> dict[str, Any]:
                    recorded_client_calls.append((method, path, data))
                    if path == '/health':
                        return {'service': 'orchid-1', 'schema_version': 1}
                    if path == '/monitor':
                        return {'monitor': {'running': False}}
                    if path == '/jobs':
                        if method == 'POST':
                            return {'job_id': 'job-abc'}
                        return {'jobs': []}
                    if path.startswith('/events'):
                        return {'events': []}
                    if path == '/providers':
                        return {'providers': ['codex', 'claude', 'antigravity']}
                    if '/start' in path:
                        return {'attempt': 'att-1'}
                    if '/observe' in path:
                        return {'attempt': 'att-1-obs'}
                    if '/cancel' in path:
                        return {'attempt': 'att-1-cancelled'}
                    return {'ok': True}

            client = MockClient(self.state_dir)
            server = create_server(client)
            self.assertIsNotNone(server)

            # Check all 8 tools are registered
            expected_tools = {
                'orchid_status',
                'orchid_jobs',
                'orchid_events',
                'orchid_providers',
                'orchid_submit',
                'orchid_start',
                'orchid_observe',
                'orchid_cancel',
            }
            self.assertEqual(set(fake_tools.keys()), expected_tools)

            # Check read-only annotations
            self.assertTrue(fake_annotations['orchid_status'].readOnlyHint)
            self.assertTrue(fake_annotations['orchid_jobs'].readOnlyHint)
            self.assertTrue(fake_annotations['orchid_events'].readOnlyHint)
            self.assertTrue(fake_annotations['orchid_providers'].readOnlyHint)

            # Check mutating tools
            self.assertFalse(fake_annotations['orchid_submit'].readOnlyHint)
            self.assertFalse(fake_annotations['orchid_start'].readOnlyHint)
            self.assertFalse(fake_annotations['orchid_observe'].readOnlyHint)  # observe mutates ledger
            self.assertFalse(fake_annotations['orchid_cancel'].readOnlyHint)
            self.assertTrue(fake_annotations['orchid_cancel'].destructiveHint)

            # Test tool executions
            # 1. orchid_status
            status_res = fake_tools['orchid_status']()
            self.assertIn('service', status_res)
            self.assertIn('monitor', status_res)

            # 2. orchid_jobs
            jobs_res = fake_tools['orchid_jobs']()
            self.assertEqual(jobs_res, {'jobs': []})

            # 3. orchid_events
            events_res = fake_tools['orchid_events'](after=10)
            self.assertEqual(events_res, {'events': []})
            with self.assertRaises(ValueError):
                fake_tools['orchid_events'](after=-1)
            with self.assertRaises(ValueError):
                fake_tools['orchid_events'](after=True)  # strict int: bool rejected
            with self.assertRaises(ValueError):
                fake_tools['orchid_events'](after="10")  # strict int: string rejected

            # 4. orchid_providers
            providers_res = fake_tools['orchid_providers']()
            self.assertIn('providers', providers_res)

            # 5. orchid_submit
            submit_res = fake_tools['orchid_submit'](key="k1", task="t1", workspace="/ws")
            self.assertEqual(submit_res, {'job_id': 'job-abc'})
            with self.assertRaises(ValueError):
                fake_tools['orchid_submit'](key=123, task="t1", workspace="/ws")  # type: ignore

            # 6. orchid_start
            start_res = fake_tools['orchid_start'](job_id="job-abc")
            self.assertEqual(start_res, {'attempt': 'att-1'})
            with self.assertRaises(ValueError):
                fake_tools['orchid_start'](job_id="invalid/id")

            # 7. orchid_observe
            observe_res = fake_tools['orchid_observe'](attempt_id="att-1")
            self.assertEqual(observe_res, {'attempt': 'att-1-obs'})
            with self.assertRaises(ValueError):
                fake_tools['orchid_observe'](attempt_id="invalid id")

            # 8. orchid_cancel
            cancel_res = fake_tools['orchid_cancel'](attempt_id="att-1")
            self.assertEqual(cancel_res, {'attempt': 'att-1-cancelled'})
            with self.assertRaises(ValueError):
                fake_tools['orchid_cancel'](attempt_id="../att")

        finally:
            # Clean up mock modules
            for mod in ['mcp', 'mcp.server', 'mcp.server.fastmcp', 'mcp.types']:
                sys.modules.pop(mod, None)

    def test_pydantic_strict_validation_on_tool_annotations(self) -> None:
        try:
            from pydantic import BaseModel, Field, ValidationError
        except ImportError:
            return

        from typing import Annotated

        StrictNonNegativeInt = Annotated[int, Field(strict=True, ge=0)]
        StrictNonEmptyStr = Annotated[str, Field(strict=True, min_length=1)]

        class EventsModel(BaseModel):
            after: StrictNonNegativeInt = 0

        self.assertEqual(EventsModel(after=0).after, 0)
        self.assertEqual(EventsModel(after=10).after, 10)

        with self.assertRaises(ValidationError):
            EventsModel(after=True)
        with self.assertRaises(ValidationError):
            EventsModel(after=False)
        with self.assertRaises(ValidationError):
            EventsModel(after="10")
        with self.assertRaises(ValidationError):
            EventsModel(after=-1)

        class JobModel(BaseModel):
            job_id: StrictNonEmptyStr

        self.assertEqual(JobModel(job_id="valid-id").job_id, "valid-id")
        with self.assertRaises(ValidationError):
            JobModel(job_id="")


class PrismPanelTaskTests(unittest.TestCase):
    def test_task_card_uses_latest_attempt_for_provider(self):
        attempts = [
            {'job_id': 'task-1', 'route_id': 'old', 'created_at': 100},
            {'job_id': 'task-other', 'route_id': 'other', 'created_at': 300},
            {'job_id': 'task-1', 'route_id': 'new', 'created_at': 200},
        ]
        self.assertEqual(_panel_task_attempt('task-1', attempts)['route_id'], 'new')
        self.assertIsNone(_panel_task_attempt('missing', attempts))

if __name__ == '__main__':
    unittest.main()
