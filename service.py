"""Private Unix-socket API over Orchid's ledger and existing native runtimes."""
import argparse
import errno
import fcntl
import hmac
import http.client
from http.server import BaseHTTPRequestHandler
import json
import math
import os
from pathlib import Path
import re
import secrets
import socket
import socketserver
import stat
import sys
import threading
import time
from urllib.parse import parse_qs, urlsplit

sys.dont_write_bytecode = True

from board import Store
from attempts import Attempts
from provider_health import HealthCache

DEFAULT_MCP_PYTHON = str(Path.home() / '.local/share/orchid-prism/mcp-runtime/bin/python')


def _reject_json_constant(_value):
    raise ValueError('non-finite JSON')


class LocalServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

    def serve_forever(self, poll_interval=0.5):
        monitor = getattr(self, 'monitor', None)
        if monitor is not None:
            monitor.start()
        discovery = getattr(self, 'runtime_discovery', None)
        if discovery is not None:
            discovery.start()
        return super().serve_forever(poll_interval=poll_interval)

    def server_close(self):
        monitor = getattr(self, 'monitor', None)
        # One observation can include both native status and result reads (30s each).
        if monitor is not None and not monitor.stop(timeout=90):
            raise RuntimeError('monitor still active; service ownership lock retained')
        discovery = getattr(self, 'runtime_discovery', None)
        if discovery is not None and not discovery.stop(timeout=10):
            raise RuntimeError('runtime discovery still active; service ownership lock retained')
        prism_api = getattr(self, 'prism_api', None)
        if prism_api is not None:
            prism_api.close()
        super().server_close()
        path = getattr(self, 'socket_path', None)
        if path and path.exists() and not path.is_symlink():
            info = path.stat()
            if (info.st_dev, info.st_ino) == getattr(self, 'socket_identity', None):
                path.unlink()
        lock_fd = getattr(self, 'lock_fd', None)
        if lock_fd is not None:
            os.close(lock_fd)
            self.lock_fd = None


def private_credential(root, name):
    path = root / name
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd) as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & 0o077:
                raise ValueError('unsafe credential file')
            token = source.read(129).strip()
            if not 32 <= len(token) <= 128:
                raise ValueError('invalid service credential')
            return token
    token = secrets.token_hex(32)
    with os.fdopen(fd, 'w') as output:
        output.write(token)
    return token


class PrismAPI:
    """Trusted local entrypoints over one project controller and short-lived principals."""

    def __init__(self, store, root, access_token, dispatcher, *, controller_factory=None,
                 runtime_factory=None, routes=(), policy=None, discovery=None, configured_route_ids=None):
        from prism_state import PrincipalStore
        from loopback_gateway import LoopbackGateway
        if controller_factory is None:
            from prism_controller import PrismController
            controller_factory = PrismController
        self.store = store
        self.root = root
        self.access_token = access_token
        self.principals = PrincipalStore(store)
        self.routes = routes if isinstance(routes, dict) else {route['id']: route for route in routes}
        self.runtime_factory = runtime_factory
        self.policy = policy or {}
        self.discovery = discovery
        self._configured_routes = (set(configured_route_ids) if configured_route_ids is not None else
                                   {route['id'] for route in self.policy.get('routes', [])})
        self.dispatcher = dispatcher
        self._lock = threading.RLock()
        # ponytail: serialize launch admission through native acknowledgement;
        # use per-pool locks if launch throughput becomes a bottleneck.
        self._launch_lock = threading.Lock()
        self._operator = None
        self._health = {}
        self._probing = set()
        self._closed = False
        from provider_health import UsageStore
        from native_sources import NativeSources
        from prism_delivery_actions import PrismDeliveryActions
        # Health reads are bounded native probes. No model task is started by polling the UI.
        self.usage = UsageStore(store)
        self.health_cache = HealthCache(collector=self._collect_route)
        self.controller = controller_factory(store, state_dir=root, dispatcher=dispatcher,
                                             runtime_factory=runtime_factory, health_probe=self.health,
                                             routes=self.route_records,
                                             route_selector=self.select_route,
                                             native_sources=NativeSources(store, [*self.routes.values(),
                                                 {'id': 'codex-desktop-context', 'provider': 'codex', 'profile': str(Path.home() / '.codex')}]),
                                             delivery_helper=PrismDeliveryActions(store, root,
                                                 private_credential(root, 'reviewer-token'), policy))
        self.watchdog = None
        watchdog_policy = self.policy.get('watchdog') if isinstance(self.policy.get('watchdog'), dict) else {}
        if dispatcher is not None and watchdog_policy.get('enabled', True) is not False:
            from prism_watchdog import SILENCE_SECONDS, Watchdog
            minutes = watchdog_policy.get('silence_minutes')
            silence = (minutes * 60 if type(minutes) in (int, float) and math.isfinite(minutes) and minutes > 0
                       else SILENCE_SECONDS)
            self.watchdog = Watchdog(store, self.controller, dispatcher,
                                     silence_seconds=silence, launch_lock=self._launch_lock)
        self.gateway = LoopbackGateway(self.browser_request, Path(__file__).parent / 'ui',
                                       session_factory=self.browser_session, session_closed=self.browser_closed)

    def _native_probe(self, provider):
        route = self.routes.get(provider) or next((r for r in self.routes.values() if r['provider'] == provider), None)
        if route is None or self.runtime_factory is None:
            raise ValueError('native route unavailable')
        return self.runtime_factory(route['id']).probe()

    def _collect_route(self, key):
        from provider_health import collect
        route = self.routes.get(key) or next((r for r in self.routes.values() if r['provider'] == key), None)
        provider = route['provider'] if route else key
        result = collect(provider, native_probe=lambda _provider: self._native_probe(key))
        if route:
            result['route_id'] = route['id']
        if result.get('windows'):
            self.usage.record(result)
        return result

    def route_records(self):
        found = self.discovery.snapshot()['records'] if self.discovery else []
        with self._lock:
            if self.policy.get('allow_auto_discovery', not self._configured_routes):
                for route in found:
                    route_id = route.get('id')
                    if (route_id in self._configured_routes or not route_id or
                            route.get('provider') not in {'codex', 'claude', 'antigravity'} or
                            not route.get('executable') or route.get('trusted') is not True):
                        continue
                    configured = {**route, 'state_dir': str(self.root), 'mcp_server': {
                        'command': self.policy.get('mcp_python', DEFAULT_MCP_PYTHON),
                        'args': [str(Path(__file__).parent / 'orchid_mcp.py'), '--state-dir', str(self.root), '--product', 'prism']}}
                    self.routes[route_id] = configured
                    if self.dispatcher is not None:
                        self.dispatcher.routes[route_id] = dict(configured)
                    self.controller.native_sources.routes[route_id] = dict(configured)
            configured = list(self.routes.values())
        result = [{**route, **self.health(route['id'])} for route in configured]
        for route in found:
            if route.get('id') not in self.routes:
                result.append({**route, 'enabled': False, 'autostart_allowed': False,
                               'state': 'adapter_unverified', 'availability': 'unknown',
                               'reason': 'No enabled native adapter policy for this discovered executable'})
        return result

    def select_route(self, project_id, task_id=None):
        from prism_routes import RouteCatalog, OpenRouterDecisionAdapter
        self.route_records()
        conversation = task_id is None
        if task_id is None:
            with self.store.connect() as db:
                if db.execute('SELECT 1 FROM prism_projects WHERE id=?', (project_id,)).fetchone() is None:
                    raise ValueError('project not found')
            writable = False
        else:
            with self.store.connect() as db:
                task = db.execute('SELECT * FROM prism_tasks WHERE job_id=? AND project_id=?', (task_id, project_id)).fetchone()
            if task is None:
                raise ValueError('task is not in project')
            writable = bool(json.loads(task['paths_json']))
        configured = [{**route, 'project_scopes': [project_id],
                       'permissions': route.get('permissions', ['read', 'write']),
                       'data_scopes': route.get('data_scopes', ['project'])}
                      for route in self.routes.values() if route.get('enabled') is True]
        catalog = RouteCatalog(self.store, configured,
                               native_probe=lambda route: self.health_cache.get(route['id']), policy=self.policy)
        return catalog.recommend({'project_id': project_id, 'capability': 'code' if conversation or writable else 'read',
                                  'required_permissions': ['write'] if writable else ['read'], 'data_scope': 'project'},
                                 jev=OpenRouterDecisionAdapter(self.policy.get('jev', {})))

    def poll_manager(self):
        def observed(callback):
            try:
                return callback()
            except Exception as error:
                return {'state': 'error', 'reason': type(error).__name__}

        handoffs = observed(self.controller.poll_handoffs)
        goal = observed(lambda: self.controller.poll_goal_reviews(limit=2,
                                                                  launch_lock=self._launch_lock))
        watchdog = observed(self.watchdog.tick) if self.watchdog is not None else None
        errors = any(isinstance(value, dict) and value.get('state') == 'error'
                     for value in (handoffs, goal, watchdog))
        return {'state': 'partial' if errors else 'completed', 'handoffs': handoffs, 'goal': goal,
                'watchdog': watchdog}

    def health(self, provider):
        if provider not in self.routes and provider not in {'codex', 'claude', 'antigravity'}:
            raise ValueError('unknown provider')
        with self._lock:
            record = self._health.get(provider)
            stamp = record.get('checked_at') if record else None
            stale = type(stamp) not in (int, float) or not math.isfinite(stamp) or not 0 <= time.time() - stamp <= 60
            if not self._closed and provider not in self._probing and (
                    record is None or stale):
                self._probing.add(provider)
                # ponytail: at most one read-only probe per known provider, no task scheduler.
                threading.Thread(target=self._refresh_health, args=(provider,), daemon=True,
                                 name='prism-health-' + provider).start()
            if record is None:
                return {'provider': self.routes.get(provider, {}).get('provider', provider), 'state': 'unknown', 'availability': 'unknown',
                        'identity_verified': None, 'quota': None, 'windows': [], 'checked_at': None}
            from copy import deepcopy
            result = deepcopy(record)
        if stale:
            result['state'] = 'stale'
        return result

    def _refresh_health(self, provider):
        value = None
        try:
            value = self.health_cache.get(provider)
        except Exception:
            value = {'provider': provider, 'state': 'unknown', 'availability': 'unknown',
                     'identity_verified': None, 'quota': None, 'windows': [],
                     'checked_at': time.time(), 'probe_error': 'native probe unavailable'}
        finally:
            with self._lock:
                self._probing.discard(provider)
                if not self._closed and value is not None:
                    self._health[provider] = value

    def authenticate(self, authorization):
        if not isinstance(authorization, str) or not authorization.startswith('Bearer '):
            raise PermissionError('unauthorized')
        token = authorization[7:]
        if hmac.compare_digest(token, self.access_token):
            # The private IPC credential represents the local user, never a worker credential.
            with self._lock:
                if self._operator is None or self._operator['principal']['expires_at'] <= time.time():
                    self._operator = self.principals.issue('operator', allowed_actions=['*'], ttl=900)
                return self._operator['token']
        try:
            self.principals.authenticate(token)
        except ValueError as error:
            raise PermissionError('unauthorized') from error
        return token

    def browser_session(self, _session_id, expires_at):
        return self.principals.issue('operator', allowed_actions=['*'], ttl=max(1, expires_at - time.time()))

    def browser_closed(self, context):
        self.principals.revoke(context['principal']['id'])

    def browser_request(self, method, path, data, context):
        return self.request(method, path, data, context['token'])

    def request(self, method, path, data, token):
        from prism_contract import descriptor, project_id
        parsed = urlsplit(path)
        values = parse_qs(parsed.query, keep_blank_values=True)
        if any(len(v) != 1 for v in values.values()) or parsed.fragment or parsed.scheme or parsed.netloc:
            raise ValueError('invalid query')
        query = {key: value[0] for key, value in values.items()}
        if parsed.path == '/status' and method == 'GET' and not query:
            self.principals.authenticate(token)
            return {'products': {'orchid': '0.0.1', 'prism': '0.0.1'}, 'schema_version': self.store.schema['version'],
                    'dispatch_configured': self.dispatcher is not None, 'local_panel': True,
                    'embedded_ui': 'unverified'}
        if parsed.path == '/descriptor' and method == 'GET' and not query:
            self.principals.authenticate(token)
            return descriptor()
        if parsed.path == '/snapshot' and method == 'GET' and set(query) <= {'project_id'}:
            return (self.controller.project_snapshot(project_id(query['project_id']), token)
                    if query else self.controller.catalog(token))
        if parsed.path == '/events' and method == 'GET' and set(query) == {'project_id', 'after'}:
            if not query['after'].isdigit() or len(query['after']) > 18:
                raise ValueError('invalid cursor')
            return self.controller.read_events(project_id(query['project_id']), int(query['after']), token)
        if (parsed.path == '/timeline' and method == 'GET' and
                {'project_id', 'after', 'limit'} <= set(query) <= {'project_id', 'after', 'limit', 'before'}):
            after, limit = query['after'], query['limit']
            before = query.get('before')
            if (not after.isascii() or not after.isdigit() or len(after) > 18 or
                    not limit.isascii() or not limit.isdigit() or len(limit) > 3 or
                    not 1 <= int(limit) <= 100 or
                    (before is not None and (not before.isascii() or not before.isdigit() or
                                             len(before) > 18 or int(before) < 1 or int(after) != 0))):
                raise ValueError('invalid timeline cursor or limit')
            return self.controller.read_timeline(project_id(query['project_id']),
                                                 after=int(after), limit=int(limit), token=token,
                                                 before=int(before) if before is not None else None)
        if (parsed.path == '/runtime' and method == 'GET' and
                {'project_id', 'after_message', 'after_event'} <= set(query) <=
                {'project_id', 'after_message', 'after_event', 'session_offset', 'selected_lane_id'}):
            cursors = (query['after_message'], query['after_event'])
            offset = query.get('session_offset', '0')
            selected_lane = query.get('selected_lane_id')
            if any(not value.isascii() or not value.isdigit() or len(value) > 18
                   for value in cursors) or not offset.isascii() or not offset.isdigit() or len(offset) > 3 or int(offset) > 255:
                raise ValueError('invalid runtime cursor')
            if selected_lane is not None and not re.fullmatch(
                    r'(?:worker:[0-9a-f]{64}|attempt:[0-9a-f-]{36})', selected_lane):
                raise ValueError('invalid selected lane')
            return self.controller.read_runtime(project_id(query['project_id']), token,
                                                after_message=int(cursors[0]),
                                                after_event=int(cursors[1]),
                                                session_offset=int(offset),
                                                selected_lane_id=selected_lane)
        if parsed.path == '/result' and method == 'GET' and set(query) == {'operation_id'}:
            return self.controller.result(project_id(query['operation_id']), token)
        if parsed.path == '/recommendation' and method == 'GET' and set(query) == {'project_id', 'task_id'}:
            selected = project_id(query['project_id'])
            self.principals.authorize(token, 'project.read', selected)
            return self.select_route(selected, project_id(query['task_id']))
        if parsed.path == '/source' and method == 'GET' and set(query) <= {'project_id', 'source_id', 'cursor', 'limit'}:
            cursor, limit = query.get('cursor', '0'), query.get('limit', '16384')
            if not cursor.isdigit() or not limit.isdigit() or len(cursor) > 18 or len(limit) > 8:
                raise ValueError('invalid source cursor or limit')
            return self.controller.read_source(token, project_id(query['project_id']),
                                               query['source_id'], cursor=int(cursor), limit=int(limit))
        if parsed.path == '/actions' and method == 'POST' and not query:
            if isinstance(data, dict) and data.get('action_id') in {'task.start', 'task.resume', 'wave.dispatch', 'autonomy.configure'}:
                with self._launch_lock:
                    return self.controller.submit_action(data, token)
            return self.controller.submit_action(data, token)
        if parsed.path == '/open' and method == 'POST' and not query:
            principal = self.principals.authenticate(token)
            if principal['role'] != 'operator' or principal['project_id'] is not None:
                raise PermissionError('local user required for panel bootstrap')
            if type(data) is not dict or set(data) - {'project_id'}:
                raise ValueError('invalid panel request')
            selected = data.get('project_id')
            if selected is not None:
                self.controller.project_snapshot(project_id(selected), token)
            return {'url': self.gateway.open(selected), 'project_id': selected,
                    'surface': 'local-browser', 'bootstrap_expires_in': 60}
        raise ValueError('unknown Prism endpoint')

    def close(self):
        with self._lock:
            self._closed = True
        self.gateway.close()
        if self._operator is not None:
            self.principals.revoke(self._operator['principal']['id'])


def make_server(directory, dispatch_policy=None, runner=None, *, prism=False,
                controller_factory=None, runtime_factory=None):
    root = Path(directory)
    if not root.is_absolute() or root.is_symlink() or root.resolve() != root:
        raise ValueError('private canonical absolute service directory required')
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root.stat().st_mode & 0o077:
        raise ValueError('service directory must be private (0700)')
    lock_fd = os.open(root / 'service.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError('another Orchid service owns this state directory') from error
        return _make_locked_server(root, lock_fd, dispatch_policy, runner, prism,
                                   controller_factory, runtime_factory)
    except BaseException:
        os.close(lock_fd)
        raise


def _make_locked_server(root, lock_fd, dispatch_policy, runner, prism,
                        controller_factory, runtime_factory):
    # Ownership is acquired before any migration or credential mutation.
    token = private_credential(root, 'access-token')
    reviewer_token = private_credential(root, 'reviewer-token')
    if hmac.compare_digest(token, reviewer_token):
        raise ValueError('reviewer and execution credentials must differ')
    address = root / 'orchid.sock'
    store = Store(root / 'state.sqlite', schema_version=6 if prism else None)
    attempts = Attempts(store)
    from review import Reviews
    reviews = Reviews(store, reviewer_token)
    health_cache = HealthCache()
    dispatcher = None
    monitor = None
    runtime_discovery = None
    routes = []
    if prism:
        from runtime_registry import RuntimeDiscovery, default_routes
        configured_route_ids = {route['id'] for route in (dispatch_policy or {}).get('routes', [])}
        if dispatch_policy and 'routes' in dispatch_policy:
            routes = dispatch_policy['routes']
        else:
            routes = default_routes()
        runtime_discovery = RuntimeDiscovery(
            interval=(dispatch_policy or {}).get('runtime_discovery_interval', 60.0),
            manifest=(dispatch_policy or {}).get('runtime_discovery_manifest'),
        )
        mcp_python = (dispatch_policy or {}).get('mcp_python', DEFAULT_MCP_PYTHON)
        routes = [{**route, 'state_dir': str(root), 'mcp_server': route.get('mcp_server') or {
            'command': mcp_python, 'args': [str(Path(__file__).parent / 'orchid_mcp.py'), '--state-dir', str(root), '--product', 'prism']}}
                  for route in routes]
        if dispatch_policy is not None:
            dispatch_policy = {**dispatch_policy,
                               'allow_auto_discovery': dispatch_policy.get('allow_auto_discovery', 'routes' not in dispatch_policy),
                               'routes': routes}
        route_map = {route['id']: route for route in routes}
        if runtime_factory is None:
            from native_runtime import NativeRuntime
            runtime_factory = lambda route_id: NativeRuntime(route_map[route_id])
    if dispatch_policy is not None and dispatch_policy.get('enabled') is True:
        from dispatcher import Dispatcher
        kwargs = {'runner': runner} if runner else {}
        dispatcher = Dispatcher(store, root, dispatch_policy, health_probe=None if prism else health_cache.get, **kwargs)
        if dispatch_policy.get('monitor_enabled', True):
            from monitor import Monitor
            monitor = Monitor(attempts, dispatcher, interval=dispatch_policy.get('monitor_interval', 5),
                              max_parallel=dispatch_policy.get('monitor_parallel', 5))

    prism_api = (PrismAPI(store, root, token, dispatcher, controller_factory=controller_factory,
                          runtime_factory=runtime_factory, routes=route_map, policy=dispatch_policy,
                          discovery=runtime_discovery, configured_route_ids=configured_route_ids) if prism else None)
    if monitor is not None and prism_api is not None:
        monitor.extra_poll = prism_api.poll_manager

    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.0'

        def log_message(self, *_):
            pass  # Never log tokens, task text or arbitrary request content.

        def respond(self, status, payload):
            if self.command == 'POST' and not getattr(self, '_body_read', False):
                # Consume bounded rejected bodies before closing HTTP/1.0;
                # otherwise a client sending headers/body separately gets EPIPE.
                try:
                    lengths = self.headers.get_all('Content-Length', [])
                    length = int(lengths[0]) if len(lengths) == 1 else 0
                    if 0 < length <= 65536 and not self.headers.get('Transfer-Encoding'):
                        self.connection.settimeout(1)
                        self.rfile.read(length)
                except (ValueError, OSError):
                    pass
                self._body_read = True
            data = json.dumps(payload, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass  # A disconnected client does not undo an admitted command.

        def authorized(self, review=False):
            supplied = self.headers.get('Authorization', '')
            # This transport is local-only; reject browser-origin requests entirely.
            expected = reviewer_token if review else token
            return self.headers.get('Origin') is None and hmac.compare_digest(supplied, 'Bearer ' + expected)

        def prism_request(self, method):
            if prism_api is None:
                return self.respond(404, {'error': 'Prism is not enabled'})
            try:
                authorization = self.headers.get_all('Authorization', [])
                if len(authorization) != 1 or self.headers.get('Origin') is not None:
                    raise PermissionError('unauthorized')
                principal = prism_api.authenticate(authorization[0])
                data = None
                if method == 'POST':
                    lengths = self.headers.get_all('Content-Length', [])
                    if len(lengths) != 1 or self.headers.get('Transfer-Encoding'):
                        raise ValueError('invalid body')
                    length = int(lengths[0])
                    if not 0 < length <= 65536:
                        raise ValueError('invalid body')
                    self.connection.settimeout(5)
                    self._body_read = True
                    data = json.loads(self.rfile.read(length), parse_constant=_reject_json_constant)
                result = prism_api.request(method, self.path.removeprefix('/prism'), data, principal)
                from orchid_contract import json_value
                result = json_value(result)
            except PermissionError:
                return self.respond(403, {'error': 'forbidden'})
            except (ValueError, TypeError, KeyError, OSError):
                return self.respond(400, {'error': 'invalid, unauthorized or conflicting request'})
            return self.respond(200, result)

        def do_GET(self):
            if self.path.startswith('/prism/'):
                return self.prism_request('GET')
            if not self.authorized():
                return self.respond(403, {'error': 'forbidden'})
            if self.path == '/health':
                info = {'service': 'prism' if prism else 'orchid-1', 'schema_version': store.schema['version'],
                        'dispatch_enabled': bool(dispatch_policy and dispatch_policy.get('enabled'))}
                if prism:
                    info['products'] = {'orchid': '0.0.1', 'prism': '0.0.1'}
                return self.respond(200, info)
            if self.path == '/providers':
                return self.respond(200, {'providers': [health_cache.get(p) for p in ('codex', 'claude', 'antigravity')]})
            if self.path == '/monitor':
                return self.respond(200, {'monitor': monitor.snapshot() if monitor else {'running': False, 'configured': False}})
            if self.path == '/jobs':
                jobs = store.list()
                for job in jobs:
                    if job['state'] in {'accepted', 'rejected'}:
                        verdict = reviews.review_status(job['id'])
                        job['review_valid'] = bool(verdict and verdict['valid'])
                return self.respond(200, {'jobs': jobs})
            if self.path == '/attempts':
                return self.respond(200, {'attempts': attempts.pending()})
            if self.path.startswith('/reviews/'):
                return self.respond(200, {'review': reviews.review_status(self.path.removeprefix('/reviews/'))})
            if self.path.startswith('/events?after='):
                try:
                    cursor = int(self.path.split('=', 1)[1])
                    if cursor < 0:
                        raise ValueError
                except ValueError:
                    return self.respond(400, {'error': 'invalid cursor'})
                return self.respond(200, {'events': store.events(cursor)})
            return self.respond(404, {'error': 'unknown endpoint'})

        def do_POST(self):
            if self.path.startswith('/prism/'):
                return self.prism_request('POST')
            if prism:
                if not self.authorized():
                    return self.respond(403, {'error': 'forbidden'})
                return self.respond(409, {'error': 'legacy mutations disabled; use versioned Prism actions'})
            parts = self.path.strip('/').split('/')
            review_action = (parts[3] if len(parts) == 4 and parts[0] == 'jobs' and
                             parts[2] == 'review' and parts[3] in {'capture', 'decide'} else None)
            retry_action = len(parts) == 3 and parts[0] == 'jobs' and parts[2] == 'retry'
            if not self.authorized(review=bool(review_action or retry_action)):
                return self.respond(403, {'error': 'forbidden'})
            operation = None
            if len(parts) == 3 and parts[0] == 'jobs' and parts[2] == 'start':
                operation = 'start'
            elif len(parts) == 3 and parts[0] == 'attempts' and parts[2] in {'observe', 'cancel'}:
                operation = parts[2]
            if self.path != '/jobs' and operation is None and review_action is None and not retry_action:
                return self.respond(404, {'error': 'unknown endpoint'})
            try:
                length = int(self.headers.get('Content-Length', '-1'))
                if not 0 < length <= 65536 or self.headers.get('Transfer-Encoding'):
                    raise ValueError
                self.connection.settimeout(5)
                self._body_read = True
                data = json.loads(self.rfile.read(length))
                if retry_action:
                    if not isinstance(data, dict) or set(data) != {'expected_version'}:
                        raise ValueError('retry requires exact current version')
                    cap = (dispatch_policy or {}).get('max_attempts', 3)
                    result = reviews.retry(parts[1], reviewer_token, data['expected_version'], max_attempts=cap)
                    return self.respond(200, {'job': result, 'execution_started': False})
                if review_action:
                    fields = {'expected_version', 'paths', 'checks'}
                    if review_action == 'decide':
                        fields |= {'fingerprint', 'decision'}
                    if not isinstance(data, dict) or set(data) != fields:
                        raise ValueError('invalid review packet')
                    result = getattr(reviews, review_action)(parts[1], reviewer_token, **data)
                    return self.respond(200, {'review': result})
                if operation:
                    if data != {}:
                        raise ValueError('dispatch accepts no caller-supplied policy')
                    if dispatcher is None:
                        return self.respond(409, {'error': 'dispatch not configured'})
                    result = getattr(dispatcher, operation)(parts[1])
                    return self.respond(200, {'attempt': result})
                if not isinstance(data, dict) or set(data) != {'key', 'task', 'workspace'}:
                    raise ValueError
                if not all(isinstance(v, str) for v in data.values()):
                    raise ValueError
                job = store.submit(data['key'], data['task'], data['workspace'])
                with store.connect() as db:
                    state = db.execute('SELECT state FROM jobs WHERE id=?', (job,)).fetchone()['state']
            except (ValueError, OSError, TypeError):
                return self.respond(400, {'error': 'invalid or conflicting request'})
            return self.respond(200, {'job_id': job, 'state': state, 'execution_started': False})

    try:
        if address.exists() or address.is_symlink():
            info = address.lstat()
            if not stat.S_ISSOCK(info.st_mode):
                raise ValueError('refusing to replace non-socket or symlink')
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                probe.settimeout(1)
                probe.connect(str(address))
            except OSError as error:
                if error.errno != errno.ECONNREFUSED:
                    raise ValueError('socket ownership cannot be established') from error
            else:
                raise ValueError('socket is still served by a live process')
            finally:
                probe.close()
            address.unlink()  # Locked directory and a refused connection prove stale socket.
        server = LocalServer(str(address), Handler)
        os.chmod(address, 0o600)
        server.socket_path = address
        info = address.stat()
        server.socket_identity = (info.st_dev, info.st_ino)
        server.lock_fd = lock_fd
        server.monitor = monitor
        server.runtime_discovery = runtime_discovery
        server.prism_api = prism_api
        return server
    except BaseException:
        if prism_api is not None:
            prism_api.close()
        raise


class Connection(http.client.HTTPConnection):
    def __init__(self, address, timeout=5):
        super().__init__('localhost', timeout=timeout)
        self.address = str(address)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.address)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state-dir', type=Path, required=True)
    parser.add_argument('--policy-file', type=Path, help='Operator-owned dispatch policy; omitted keeps dispatch disabled')
    parser.add_argument('--prism', action='store_true', help='Enable Prism 0.0.1 and migrate the locked local store')
    args = parser.parse_args()
    if args.policy_file:
        from importlib.util import spec_from_file_location, module_from_spec
        spec = spec_from_file_location('local_install', Path(__file__).parent / 'packaging' / 'install-local-service.py')
        installer = module_from_spec(spec)
        spec.loader.exec_module(installer)
        policy = installer.validate_policy_file(args.policy_file)
    else:
        policy = None
    server = make_server(args.state_dir, dispatch_policy=policy, prism=args.prism)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == '__main__':
    main()
