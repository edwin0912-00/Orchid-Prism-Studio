"""Orchid MCP client and server over private HTTP Unix socket service."""
from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import stat
import sys
from typing import Any, Callable

sys.dont_write_bytecode = True

try:  # The client remains importable outside the optional MCP runtime.
    from typing import Annotated
    from pydantic import Field
    StrictNonNegativeInt = Annotated[int, Field(strict=True, ge=0)]
    StrictNonEmptyStr = Annotated[str, Field(strict=True, min_length=1)]
except ImportError:
    StrictNonNegativeInt = int
    StrictNonEmptyStr = str


MAX_RESPONSE_BYTES = 1024 * 1024  # 1 MiB


def _monitor_snapshot(value: dict[str, Any]) -> dict[str, Any]:
    """Keep the monitor index and selected lane; fetch history only on request."""
    return {**value, 'observations': [], 'history_omitted': True,
            'sessions': [{key: row[key] for key in (
                'id', 'native_session_id', 'runtime', 'route_id', 'state',
                'last_observed_at', 'observed_turn_count') if key in row}
                for row in value.get('sessions', [])]}


class BackendError(RuntimeError):
    """Sanitized fixed backend error without leaking tokens, headers, or raw text."""
    pass


OrchidError = BackendError


def validate_id(value: str, name: str = 'id') -> str:
    """Validate identifier contains no whitespace, slashes, dotdot, ?, #, or NUL."""
    if not isinstance(value, str) or not value:
        raise ValueError(f"invalid {name}: must be non-empty string")
    if '\0' in value:
        raise ValueError(f"invalid {name}: NUL character not permitted")
    if any(ch in value for ch in ('/', '\\', '?', '#')):
        raise ValueError(f"invalid {name}: illegal path characters")
    if '..' in value:
        raise ValueError(f"invalid {name}: dotdot not permitted")
    if re.search(r'\s', value):
        raise ValueError(f"invalid {name}: whitespace not permitted")
    return value


class BackendClient:
    """Client for Orchid private Unix-socket HTTP service."""

    def __init__(self, state_dir: str | Path, connection_factory: Callable[..., Any] | None = None,
                 *, principal_file: str | Path | None = None):
        root = Path(state_dir)
        if not root.is_absolute() or root.is_symlink():
            raise ValueError("private canonical absolute service directory required")
        if not root.is_dir():
            raise ValueError("state directory must exist and be a directory")
        if root.resolve() != root:
            raise ValueError("private canonical absolute service directory required")
        info = root.stat()
        if info.st_mode & 0o077:
            raise ValueError("service directory must be private (0700)")

        self.state_dir = root
        self.socket_path = root / 'orchid.sock'
        scoped_file = principal_file or os.environ.get('PRISM_PRINCIPAL_FILE')
        self.missing_required_scope = os.environ.get('PRISM_REQUIRE_PRINCIPAL') == '1' and not scoped_file
        self.token_path = Path(scoped_file) if scoped_file else root / 'access-token'
        if not self.token_path.is_absolute():
            raise ValueError('absolute principal credential path required')
        self.connection_factory = connection_factory

    def _read_token(self) -> str:
        """Read fresh access token per request adhering to strict safety rules.

        Revalidates canonical private state directory on every read.
        """
        root = self.state_dir
        if self.missing_required_scope:
            raise BackendError('a Prism project-scoped principal is required')
        if not root.is_absolute() or root.is_symlink():
            raise BackendError("invalid auth") from None
        if not root.is_dir():
            raise BackendError("invalid auth") from None
        try:
            if root.resolve() != root:
                raise BackendError("invalid auth") from None
            info_dir = root.stat()
            if info_dir.st_mode & 0o077:
                raise BackendError("invalid auth") from None
        except Exception:
            raise BackendError("invalid auth") from None

        path = self.token_path
        try:
            if path.resolve() != path or path.parent.stat().st_mode & 0o077:
                raise BackendError('invalid auth')
            flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
            fd = os.open(path, flags)
        except (FileNotFoundError, OSError):
            raise BackendError("invalid auth") from None

        try:
            with os.fdopen(fd, 'r', encoding='utf-8') as src:
                info = os.fstat(src.fileno())
                if not stat.S_ISREG(info.st_mode):
                    raise BackendError("invalid auth") from None
                if info.st_nlink != 1:
                    raise BackendError("invalid auth") from None
                if info.st_mode & 0o077:
                    raise BackendError("invalid auth") from None
                raw = src.read(130)
                token = raw.rstrip('\r\n')
                if not (32 <= len(token) <= 128):
                    raise BackendError("invalid auth") from None
                # Reject internal whitespace, control characters, and non-ASCII.
                # Strictly printable non-whitespace ASCII (ord 33..126).
                if not all(33 <= ord(c) <= 126 for c in token):
                    raise BackendError("invalid auth") from None
                return token
        except BackendError:
            raise
        except Exception:
            raise BackendError("invalid auth") from None

    def request(self, method: str, path: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        """Perform HTTP request over Unix socket with Bearer authentication."""
        token = self._read_token()

        headers: dict[str, str] = {
            'Authorization': f'Bearer {token}',
        }
        encoded_body: bytes | None = None
        if data is not None:
            try:
                encoded_body = json.dumps(data, ensure_ascii=False).encode('utf-8')
            except Exception:
                raise BackendError("invalid body") from None
            headers['Content-Type'] = 'application/json'
            headers['Content-Length'] = str(len(encoded_body))

        conn = None
        try:
            if self.connection_factory is not None:
                try:
                    conn = self.connection_factory(str(self.socket_path), timeout=180)
                except Exception:
                    raise BackendError("missing backend") from None
            else:
                try:
                    import service
                    conn_cls = getattr(service, 'Connection', None)
                    if conn_cls is None:
                        raise BackendError("missing backend") from None
                except Exception:
                    raise BackendError("missing backend") from None

                if not self.socket_path.exists() or self.socket_path.is_symlink():
                    raise BackendError("missing backend") from None

                try:
                    conn = conn_cls(str(self.socket_path), timeout=180)
                except Exception:
                    raise BackendError("missing backend") from None

            try:
                conn.request(method, path, body=encoded_body, headers=headers)
                response = conn.getresponse()
            except (FileNotFoundError, ConnectionRefusedError):
                raise BackendError("missing backend") from None
            except Exception:
                raise BackendError("transport error") from None

            status = getattr(response, 'status', None)
            if status in (401, 403):
                raise BackendError("invalid auth") from None
            if status is None or status >= 500 or status < 200 or status >= 300:
                raise BackendError("transport error") from None

            try:
                cl_header = response.getheader('Content-Length')
            except Exception:
                raise BackendError("invalid body") from None
            if cl_header is not None:
                try:
                    if int(cl_header) > MAX_RESPONSE_BYTES:
                        raise BackendError("invalid body") from None
                except Exception:
                    raise BackendError("invalid body") from None

            try:
                raw_bytes = response.read(MAX_RESPONSE_BYTES + 1)
            except Exception:
                raise BackendError("transport error") from None

            if len(raw_bytes) > MAX_RESPONSE_BYTES:
                raise BackendError("invalid body") from None

            try:
                decoded = raw_bytes.decode('utf-8')
                parsed = json.loads(decoded)
            except Exception:
                raise BackendError("invalid body") from None

            if not isinstance(parsed, dict):
                raise BackendError("invalid body") from None

            return parsed

        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass


PANEL_RESOURCE_URI = "ui://orchid-1/panel-v1.html"
PRISM_PANEL_RESOURCE_URI = "ui://prism/monitor-v2.html"
PANEL_MIME_TYPE = "text/html;profile=mcp-app"


def _panel_task_attempt(task_id: str, attempts: list[dict[str, Any]]) -> dict[str, Any] | None:
    return max((item for item in attempts if item.get('job_id') == task_id or item.get('task_id') == task_id),
               key=lambda item: (item.get('created_at') or 0, item.get('updated_at') or 0), default=None)


def create_server(client: BackendClient, *, product: str = 'legacy') -> Any:
    """Create and configure FastMCP server with Orchid tools."""
    from mcp.server.fastmcp import FastMCP
    from mcp.types import ToolAnnotations

    if product not in {'legacy', 'prism'}:
        raise ValueError('unknown product')
    server = FastMCP(name="prism" if product == 'prism' else "orchid", log_level="ERROR")

    read_only_annotations = ToolAnnotations(readOnlyHint=True)
    mutating_annotations = ToolAnnotations(readOnlyHint=False)
    destructive_annotations = ToolAnnotations(readOnlyHint=False, destructiveHint=True)

    if product == 'prism':
        from prism_contract import project_id as checked_project_id

        @server.tool(name='prism_status', annotations=read_only_annotations, structured_output=True)
        def prism_status() -> dict[str, Any]:
            """Read product versions and capabilities; embedded UI is separately verified."""
            return client.request('GET', '/prism/status')

        @server.tool(name='prism_descriptor', annotations=read_only_annotations, structured_output=True)
        def prism_descriptor() -> dict[str, Any]:
            """Read Orchid contract version, Prism views and action parameter schemas."""
            return client.request('GET', '/prism/descriptor')

        @server.tool(name='prism_catalog', annotations=read_only_annotations, structured_output=True)
        def prism_catalog() -> dict[str, Any]:
            """Read persistent projects and their stable prism:// links."""
            return client.request('GET', '/prism/snapshot')

        @server.tool(name='prism_project', annotations=read_only_annotations, structured_output=True)
        def prism_project(project_id: StrictNonEmptyStr, include_evidence: bool = False) -> dict[str, Any]:
            """Read current project work, context and actions. Full task bodies, results and bulk evidence are opt-in; fetch individual outputs with prism_result."""
            value = client.request('GET', '/prism/snapshot?project_id=' + checked_project_id(project_id))
            if not include_evidence:
                data = value['data']
                data['evidence_counts'] = {key: len(data.pop(key, [])) for key in ('events', 'worker_evidence')}
                for task in data.get('tasks', []):
                    task.pop('description', None)
                    task.pop('task', None)
                    if isinstance(task.get('latest_result'), dict):
                        task['latest_result'].pop('output', None)
            return value

        @server.tool(name='prism_context', annotations=read_only_annotations, structured_output=True)
        def prism_context(project_id: StrictNonEmptyStr) -> dict[str, Any]:
            """Read compact current context and original-source references for continuation."""
            value = prism_project(project_id)
            return {'ref': value['ref'], 'revision': value['revision'], 'observed_at': value['observed_at'],
                    'project': value['data']['project'], 'context': value['data']['context']}

        @server.tool(name='prism_events', annotations=read_only_annotations, structured_output=True)
        def prism_events(project_id: StrictNonEmptyStr, after: StrictNonNegativeInt = 0) -> dict[str, Any]:
            """Read project-scoped events after a durable cursor."""
            if type(after) is not int or after < 0:
                raise ValueError('non-negative event cursor required')
            return client.request('GET', f'/prism/events?project_id={checked_project_id(project_id)}&after={after}')

        @server.tool(name='prism_timeline', annotations=read_only_annotations, structured_output=True)
        def prism_timeline(project_id: StrictNonEmptyStr, after: StrictNonNegativeInt = 0,
                           limit: StrictNonNegativeInt = 50,
                           before: StrictNonNegativeInt | None = None) -> dict[str, Any]:
            """Read a bounded page of actual project replies and observed statuses."""
            if (type(after) is not int or after < 0 or type(limit) is not int or not 1 <= limit <= 100 or
                    (before is not None and (type(before) is not int or before < 1 or after != 0))):
                raise ValueError('invalid timeline cursor or limit')
            return client.request('GET', f'/prism/timeline?project_id={checked_project_id(project_id)}'
                                  f'&after={after}&limit={limit}' + (f'&before={before}' if before is not None else ''))

        @server.tool(name='prism_runtime_snapshot', annotations=read_only_annotations,
                     structured_output=True)
        def prism_runtime_snapshot(project_id: StrictNonEmptyStr,
                                   after_message: StrictNonNegativeInt = 0,
                                   after_event: StrictNonNegativeInt = 0,
                                   session_offset: StrictNonNegativeInt = 0,
                                   selected_lane_id: StrictNonEmptyStr | None = None,
                                   include_history: bool = False) -> dict[str, Any]:
            """Read a compact lane monitor and selected lane detail. Set include_history=true for full session history; starts no agent."""
            if (type(after_message) is not int or not 0 <= after_message < 10 ** 18 or
                    type(after_event) is not int or not 0 <= after_event < 10 ** 18 or
                    type(session_offset) is not int or not 0 <= session_offset <= 255):
                raise ValueError('invalid runtime cursor')
            if selected_lane_id is not None and not re.fullmatch(
                    r'(?:worker:[0-9a-f]{64}|attempt:[0-9a-f-]{36})', selected_lane_id):
                raise ValueError('invalid selected lane')
            value = client.request('GET', f'/prism/runtime?project_id={checked_project_id(project_id)}'
                                  f'&after_message={after_message}&after_event={after_event}'
                                  f'&session_offset={session_offset}' +
                                  (f'&selected_lane_id={selected_lane_id}' if selected_lane_id else ''))
            return value if include_history else _monitor_snapshot(value)

        @server.tool(name='prism_source', annotations=read_only_annotations, structured_output=True)
        def prism_source(project_id: StrictNonEmptyStr, source_id: StrictNonEmptyStr,
                         cursor: StrictNonNegativeInt = 0, limit: StrictNonNegativeInt = 16384) -> dict[str, Any]:
            """Read a bounded redacted page from an explicitly attached original conversation."""
            if type(cursor) is not int or type(limit) is not int or cursor < 0 or not 1 <= limit <= 65536:
                raise ValueError('invalid page bounds')
            return client.request('GET', f'/prism/source?project_id={checked_project_id(project_id)}'
                                  f'&source_id={checked_project_id(source_id)}&cursor={cursor}&limit={limit}')

        @server.tool(name='prism_action', annotations=mutating_annotations, structured_output=True)
        def prism_action(request: dict[str, Any]) -> dict[str, Any]:
            """Call an advertised action with request_id, ref, params and expected_revision. Never retry an unknown outcome with a new ID."""
            return client.request('POST', '/prism/actions', request)

        @server.tool(name='prism_recommend', annotations=read_only_annotations, structured_output=True)
        def prism_recommend(project_id: StrictNonEmptyStr, task_id: StrictNonEmptyStr) -> dict[str, Any]:
            """Explain eligible workers using fresh account usage, scope, shared pools and evidence; starts no task."""
            return client.request('GET', f'/prism/recommendation?project_id={checked_project_id(project_id)}&task_id={checked_project_id(task_id)}')

        @server.tool(name='prism_result', annotations=read_only_annotations, structured_output=True)
        def prism_result(operation_id: StrictNonEmptyStr) -> dict[str, Any]:
            """Read the saved outcome of the exact operation, without relaunching it."""
            return client.request('GET', '/prism/result?operation_id=' + checked_project_id(operation_id))

        @server.tool(name='prism_open', annotations=read_only_annotations, structured_output=True)
        def prism_open(project_id: str | None = None) -> dict[str, Any]:
            """Issue a short-lived local browser-panel link for the user; starts no agent."""
            if project_id is not None:
                checked_project_id(project_id)
            return client.request('POST', '/prism/open', {'project_id': project_id})

        @server.tool(name='prism_monitor_open', annotations=mutating_annotations,
                     structured_output=True)
        def prism_monitor_open(project_id: StrictNonEmptyStr) -> dict[str, Any]:
            """Open this exact project's local monitor without returning its bootstrap secret."""
            from prism_cli import monitor_url, open_browser
            selected = checked_project_id(project_id)
            issued = client.request('POST', '/prism/open', {'project_id': selected})
            open_browser(monitor_url(issued.get('url'), selected))
            return {'opened': True, 'project_id': selected, 'surface': 'local-browser-monitor'}

        @server.resource('prism://catalog', mime_type='application/json')
        def prism_catalog_resource() -> str:
            return json.dumps(prism_catalog(), ensure_ascii=False)

        @server.resource('prism://project/{project_id}', mime_type='application/json')
        def prism_project_resource(project_id: str) -> str:
            return json.dumps(prism_project(project_id, include_evidence=True), ensure_ascii=False)

        @server.resource('orchid://contract/v1', mime_type='application/json')
        def orchid_contract_resource() -> str:
            return json.dumps({'product_id': 'orchid', 'product_version': '0.0.1', 'orchid_contract_version': 1,
                'records': ['ProductDescriptor', 'ObjectRef', 'Snapshot', 'ActionDescriptor', 'ActionRequest',
                            'ActionResult', 'HostCapabilities'],
                'action_results': ['completed', 'accepted', 'rejected', 'unknown'],
                'presentation': 'Consumer data is text; domain authority stays in the consumer backend.'})

        @server.tool(name='prism_panel', annotations=read_only_annotations, structured_output=True,
                     meta={'ui': {'resourceUri': PRISM_PANEL_RESOURCE_URI}})
        def prism_panel(project_id: str | None = None) -> dict[str, Any]:
            """Show the project monitor in a compatible MCP Apps host; return structured data elsewhere."""
            if project_id is not None:
                checked_project_id(project_id)
            suffix = '?project_id=' + project_id if project_id else ''
            snapshot = client.request('GET', '/prism/snapshot' + suffix)
            data = snapshot.get('data', {})
            project = data.get('project') if project_id else None
            timeline = (client.request('GET', f'/prism/timeline?project_id={checked_project_id(project_id)}'
                                       '&after=0&limit=1') if project else {})
            latest = timeline.get('latest_message') if isinstance(timeline, dict) else None
            latest_message = None
            if isinstance(latest, dict):
                text = str(latest.get('text') or '')
                latest_message = {
                    'author': str(latest.get('author_display') or 'Prism')[:120],
                    'text': text[:400].rstrip() + ('…' if len(text) > 400 else ''),
                    'status': str(latest.get('observed_state') or 'unknown'),
                    'created_at': latest.get('created_at'),
                }
            projects = data.get('projects', [])
            if project:
                try:
                    projects = client.request('GET', '/prism/snapshot')['data']['projects']
                except BackendError:
                    # A project-scoped principal may read its project but not the catalog.
                    pass
            visible_projects = list(projects[:20])
            if project and not any(item.get('id') == project['id'] for item in visible_projects):
                visible_projects.append(project)
            tasks = data.get('tasks', []) if project else []
            attempts = data.get('attempts', []) if project else []
            routes = {route.get('id'): route for route in data.get('routes', []) if isinstance(route, dict)}
            priority = {'needs_reconcile': 0, 'awaiting_review': 1, 'blocked': 2, 'failed': 3,
                        'running': 4, 'dispatching': 4, 'queued': 5, 'planned': 5}
            visible_tasks = sorted(tasks, key=lambda task: priority.get(task.get('state'), 6))[:3]
            task_rows = []
            for task in visible_tasks:
                attempt = _panel_task_attempt(task.get('id'), attempts)
                route = routes.get(attempt.get('route_id')) if attempt else None
                native = attempt.get('native_handle') if isinstance(attempt, dict) else None
                task_rows.append({'id': task.get('id'),
                                  'title': str(task.get('title') or 'Untitled task')[:160],
                                  'state': task.get('state') or 'unknown',
                                  'provider': route.get('provider') if route else None,
                                  'model': route.get('model') if route else None,
                                  'native_session_id': native.get('native_session_id') if isinstance(native, dict) else None,
                                  'review': task.get('latest_review') if isinstance(task.get('latest_review'), dict) else None})

            provider_rows = []
            route_rows = data.get('routes', [])
            health_by_route = {item.get('route_id'): item for item in data.get('providers', [])
                               if isinstance(item, dict) and item.get('route_id')}
            for route in route_rows[:30]:
                if not isinstance(route, dict) or route.get('provider') not in {'codex', 'claude', 'antigravity'}:
                    continue
                health = health_by_route.get(route.get('id'), {})
                profile = str(health.get('profile_id') or route.get('profile_id') or '')
                verified_pool = (str(health.get('account_pool_id'))[:120]
                                 if health.get('identity_verified') is True and
                                 health.get('account_pool_id') else None)
                observed_windows = health.get('windows') if isinstance(health.get('windows'), list) else []
                windows = [{key: row.get(key) for key in ('window_id', 'kind', 'model_scope',
                            'remaining', 'limit', 'unit', 'reset_at', 'checked_at',
                            'source', 'confidence')}
                           for row in observed_windows[:8] if isinstance(row, dict)]
                provider_rows.append({'provider': route['provider'], 'route_id': route.get('id'),
                    'state': health.get('state') or route.get('state') or 'unknown',
                    'availability': health.get('availability') or route.get('availability') or 'unknown',
                    'identity_verified': health.get('identity_verified') is True,
                    'account_pool_id': verified_pool,
                    'profile_key': hashlib.sha256(profile.encode()).hexdigest()[:16] if profile else None,
                    'profile_label': Path(profile).name[:64] if profile else None,
                    'quota': health.get('quota') if isinstance(health.get('quota'), dict) else None,
                    'windows': windows, 'checked_at': health.get('checked_at'),
                    'source': str(health.get('source') or '')[:120]})

            incidents = []
            seen_commands = set()
            for event in reversed(data.get('events', [])[-50:] if project else []):
                if (not isinstance(event, dict) or event.get('event_type') != 'external_command.rejected'
                        or event.get('object_type') != 'external_command'):
                    continue
                command_id = event.get('object_id')
                if not isinstance(command_id, str) or command_id in seen_commands:
                    continue
                seen_commands.add(command_id)
                try:
                    receipt = client.request('GET', '/prism/result?operation_id=' +
                                             checked_project_id(command_id))
                except (BackendError, ValueError):
                    continue
                if receipt.get('project_id') != project['id'] or receipt.get('state') != 'rejected':
                    continue
                reason = receipt.get('result') if isinstance(receipt.get('result'), dict) else {}
                incidents.append({'operation_id': command_id, 'action': receipt.get('action'),
                                  'state': 'rejected', 'reason': str(reason.get('safe_reason') or
                                  receipt.get('safe_reason') or 'Причина недоступна')[:240],
                                  'observed_at': event.get('at')})
                if len(incidents) == 3:
                    break

            runtime = (client.request('GET', f'/prism/runtime?project_id={checked_project_id(project_id)}'
                                      '&after_message=0&after_event=0') if project else None)
            if runtime is not None:
                runtime = _monitor_snapshot(runtime)
            peer_rounds = []
            for peer in data.get('peer_rounds', [])[:3]:
                if not isinstance(peer, dict):
                    continue
                peer_rounds.append({'id': peer.get('id'), 'question': str(peer.get('question') or '')[:500],
                    'state': peer.get('state'), 'entry_count': peer.get('entry_count', 0),
                    'choice': str(peer.get('choice') or '')[:240],
                    'rationale': str(peer.get('rationale') or '')[:500],
                    'reviewed_tasks': peer.get('reviewed_tasks') or [],
                    'entries': [{'actor': entry.get('actor'), 'kind': entry.get('kind'),
                                 'text': str(entry.get('text') or '')[:500],
                                 'route_receipt': entry.get('route_receipt'),
                                 'source_refs': entry.get('source_refs') or []}
                                for entry in peer.get('entries', [])[:6]]})
            actions = {item.get('action_id'): bool(item.get('available'))
                       for item in snapshot.get('actions', []) if isinstance(item, dict)}
            return {
                'project': ({'id': project['id'], 'name': project['name'], 'goal': str(project.get('goal') or '')[:240],
                             'uri': project['uri'], 'queue_paused': bool(project.get('queue_paused')),
                             'owner_session_id': project.get('owner_session_id'),
                             'autonomy': project.get('autonomy') or {}} if project else None),
                'projects': [{'id': item['id'], 'name': str(item.get('name') or 'Untitled project')[:120]}
                             for item in visible_projects],
                'revision': snapshot.get('revision'),
                'conversation': data.get('conversation') if project else None,
                'goal_manager': data.get('goal_manager') if project else None,
                'actions': actions,
                'handoffs': [{'id': item.get('id'), 'state': item.get('state'),
                              'target_route_id': item.get('target_route_id'),
                              'candidate_native_id': item.get('candidate_native_id'),
                              'observed_at': item.get('observed_at')}
                             for item in (data.get('handoffs') if isinstance(data.get('handoffs'), list) else [])[-8:]
                             if isinstance(item, dict)] if project else [],
                'peer_rounds': peer_rounds,
                'waves': data.get('waves', [])[:8] if project else [],
                'routes': [{'id': route.get('id'), 'provider': route.get('provider'),
                            'model': route.get('model'), 'state': route.get('state'),
                            'availability': route.get('availability'), 'reason': route.get('reason'),
                            'enabled': route.get('enabled'), 'trusted': route.get('trusted')}
                           for route in route_rows[:30] if isinstance(route, dict)],
                'incidents': incidents,
                'project_count': len(projects),
                'tasks': task_rows,
                'task_count': len(tasks),
                'latest_message': latest_message,
                'running_count': sum(task.get('state') in {'running', 'dispatching'} for task in tasks),
                'attention_count': sum(task.get('state') in {'awaiting_review', 'needs_reconcile', 'blocked', 'failed'}
                                       for task in tasks),
                'providers': provider_rows,
                'runtime': runtime,
                'observed_at': snapshot.get('observed_at'),
                'connection_state': snapshot.get('connection_state') or 'unknown',
            }

        @server.resource(PRISM_PANEL_RESOURCE_URI, mime_type=PANEL_MIME_TYPE)
        def prism_panel_resource() -> str:
            """Self-contained Prism runtime view for hosts that render MCP Apps resources."""
            return (Path(__file__).resolve().parent / 'ui' / 'prism-runtime-widget.html').read_text(encoding='utf-8')

        return server

    @server.tool(name="orchid_status", annotations=read_only_annotations, structured_output=True)
    def orchid_status() -> dict[str, Any]:
        """Return health and monitor status of Orchid service."""
        service_info = client.request('GET', '/health')
        monitor_info = client.request('GET', '/monitor')
        return {'service': service_info, 'monitor': monitor_info}

    @server.tool(name="orchid_jobs", annotations=read_only_annotations, structured_output=True)
    def orchid_jobs() -> dict[str, Any]:
        """Return list of existing jobs in Orchid ledger."""
        return client.request('GET', '/jobs')

    @server.tool(name="orchid_events", annotations=read_only_annotations, structured_output=True)
    def orchid_events(after: StrictNonNegativeInt = 0) -> dict[str, Any]:
        """Return events after the specified cursor (non-negative integer)."""
        if type(after) is not int or after < 0:
            raise ValueError("after must be a non-negative integer")
        return client.request('GET', f'/events?after={after}')

    @server.tool(name="orchid_providers", annotations=read_only_annotations, structured_output=True)
    def orchid_providers() -> dict[str, Any]:
        """Return provider health and usage status."""
        return client.request('GET', '/providers')

    @server.tool(name="orchid_submit", annotations=mutating_annotations, structured_output=True)
    def orchid_submit(key: StrictNonEmptyStr, task: StrictNonEmptyStr, workspace: StrictNonEmptyStr) -> dict[str, Any]:
        """Submit a new task to Orchid ledger."""
        if not isinstance(key, str) or not isinstance(task, str) or not isinstance(workspace, str):
            raise ValueError("key, task, and workspace must be strings")
        payload = {'key': key, 'task': task, 'workspace': workspace}
        return client.request('POST', '/jobs', payload)

    @server.tool(name="orchid_start", annotations=mutating_annotations, structured_output=True)
    def orchid_start(job_id: StrictNonEmptyStr) -> dict[str, Any]:
        """Start execution for a submitted job."""
        valid_id = validate_id(job_id, 'job_id')
        return client.request('POST', f'/jobs/{valid_id}/start', {})

    @server.tool(name="orchid_observe", annotations=mutating_annotations, structured_output=True)
    def orchid_observe(attempt_id: StrictNonEmptyStr) -> dict[str, Any]:
        """Trigger observation step for an attempt (mutates ledger)."""
        valid_id = validate_id(attempt_id, 'attempt_id')
        return client.request('POST', f'/attempts/{valid_id}/observe', {})

    @server.tool(name="orchid_cancel", annotations=destructive_annotations, structured_output=True)
    def orchid_cancel(attempt_id: StrictNonEmptyStr) -> dict[str, Any]:
        """Cancel an attempt execution."""
        valid_id = validate_id(attempt_id, 'attempt_id')
        return client.request('POST', f'/attempts/{valid_id}/cancel', {})

    # If invoked with legacy test MockFastMCP lacking resource support, preserve legacy 8-tool view
    if server.__class__.__name__ == 'MockFastMCP' and not hasattr(server, 'resource'):
        return server

    # P09 Widget Adapter: orchid_panel tool & ui://orchid-1/panel-v1.html resource
    tool_meta = {"ui": {"resourceUri": PANEL_RESOURCE_URI}}
    tool_kwargs: dict[str, Any] = {
        "name": "orchid_panel",
        "annotations": read_only_annotations,
        "structured_output": True,
    }
    try:
        import inspect
        sig = inspect.signature(server.tool)
        if "meta" in sig.parameters or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
            tool_kwargs["meta"] = tool_meta
        elif "_meta" in sig.parameters:
            tool_kwargs["_meta"] = tool_meta
    except Exception:
        pass

    @server.tool(**tool_kwargs)
    def orchid_panel() -> dict[str, Any]:
        """Return read-only structured snapshot composition of status, jobs, providers, attempts, and monitor."""
        health = client.request('GET', '/health')
        monitor = client.request('GET', '/monitor')
        jobs = client.request('GET', '/jobs')
        providers = client.request('GET', '/providers')
        attempts = client.request('GET', '/attempts')

        def _sanitize(item: Any) -> Any:
            if isinstance(item, dict):
                sanitized = {}
                for k, v in item.items():
                    k_lower = str(k).lower()
                    if any(bad in k_lower for bad in (
                        'token', 'secret', 'password', 'auth', 'credential',
                        'reviewer', 'endpoint', 'socket', 'retry'
                    )):
                        continue
                    sanitized[k] = _sanitize(v)
                return sanitized
            elif isinstance(item, list):
                return [_sanitize(x) for x in item]
            elif isinstance(item, str):
                if any(item.startswith(p) for p in ('http://', 'https://', 'ws://', 'unix://')):
                    return '[sanitized endpoint]'
                return item
            return item

        sanitized_health = _sanitize(health)
        sanitized_monitor = _sanitize(monitor.get('monitor', monitor) if isinstance(monitor, dict) else monitor)
        raw_jobs = jobs.get('jobs', jobs) if isinstance(jobs, dict) else jobs
        sanitized_jobs = _sanitize(raw_jobs) if isinstance(raw_jobs, list) else []
        raw_providers = providers.get('providers', providers) if isinstance(providers, dict) else providers
        sanitized_providers = _sanitize(raw_providers) if isinstance(raw_providers, list) else []
        raw_attempts = attempts.get('attempts', attempts) if isinstance(attempts, dict) else attempts
        sanitized_attempts = _sanitize(raw_attempts) if isinstance(raw_attempts, list) else []

        status_comp = dict(sanitized_health) if isinstance(sanitized_health, dict) else {'service': sanitized_health}
        status_comp['service'] = sanitized_health.get('service', 'orchid-1') if isinstance(sanitized_health, dict) else 'orchid-1'
        status_comp['monitor'] = sanitized_monitor

        return {
            'status': status_comp,
            'jobs': sanitized_jobs,
            'providers': sanitized_providers,
            'attempts': sanitized_attempts,
            'monitor': sanitized_monitor,
        }

    # Function attributes support lightweight test harnesses; FastMCP receives meta above.
    setattr(orchid_panel, '_meta', tool_meta)
    setattr(orchid_panel, 'meta', tool_meta)

    # Register resource if supported on server
    widget_path = Path(__file__).resolve().parent / "ui" / "orchid-widget.html"

    if hasattr(server, 'resource') and callable(server.resource):
        res_kwargs: dict[str, Any] = {}
        try:
            import inspect
            sig = inspect.signature(server.resource)
            if "mime_type" in sig.parameters:
                res_kwargs["mime_type"] = PANEL_MIME_TYPE
            elif "mimeType" in sig.parameters:
                res_kwargs["mimeType"] = PANEL_MIME_TYPE
        except Exception:
            res_kwargs["mime_type"] = PANEL_MIME_TYPE

        @server.resource(PANEL_RESOURCE_URI, **res_kwargs)
        def orchid_panel_resource() -> str:
            """Return self-contained widget HTML for Orchid panel."""
            if not widget_path.exists():
                return "<!-- orchid widget missing -->"
            return widget_path.read_text(encoding="utf-8")

    return server


def main() -> None:
    """Entry point for Orchid MCP stdio server."""
    parser = argparse.ArgumentParser(description="Orchid MCP server")
    parser.add_argument(
        '--state-dir',
        type=Path,
        default=Path(os.environ.get('PRISM_SERVICE_STATE_DIR') or Path.home() / '.local/state/orchid-1'),
        help="Path to private 0700 Orchid service directory",
    )
    parser.add_argument('--product', choices=['legacy', 'prism'], default='legacy')
    args = parser.parse_args()

    client = BackendClient(args.state_dir)
    server = create_server(client, product=args.product)
    server.run(transport="stdio")


if __name__ == '__main__':
    main()
