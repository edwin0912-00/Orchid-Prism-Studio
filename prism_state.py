"""Prism's bounded internal authority and external-command ledger."""

from __future__ import annotations

import hashlib
import json
import math
import re
import secrets
import time
import uuid
from typing import Any, Mapping

import orchid_contract


ROLES = frozenset({'operator', 'owner', 'worker', 'reviewer', 'host'})
PROJECT_ROLES = frozenset({'owner', 'worker', 'reviewer'})
UNRESOLVED_STATES = ('admitted', 'submitted', 'unknown')
TERMINAL_RESULT_STATES = frozenset({'completed', 'accepted', 'rejected'})
MAX_TTL = 24 * 60 * 60
MAX_REASON = 500
STALE_WORKER_READ_ACTIONS = frozenset({
    'project.read', 'project.events', 'context.read', 'events.read', 'source.read', 'result.read',
})


def _text(value: Any, name: str, *, maximum: int = 256) -> str:
    if type(value) is not str or not value or len(value) > maximum or '\0' in value:
        raise ValueError(f'invalid {name}')
    return value


def _positive_int(value: Any, name: str) -> int:
    if type(value) is not int or value < 1:
        raise ValueError(f'{name} must be a positive integer')
    return value


def _revision(value: Any) -> int:
    # ``type`` deliberately rejects bool, which is an int subclass.
    if type(value) is not int or value < 0:
        raise ValueError('non-negative integer revision required')
    return value


def _project_uuid(value: Any) -> str:
    if type(value) is not str:
        raise ValueError('project UUID required')
    try:
        if str(uuid.UUID(value)) != value:
            raise ValueError
    except (ValueError, AttributeError):
        raise ValueError('project UUID required')
    return value


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(',', ':'),
                      ensure_ascii=False, allow_nan=False).encode('utf-8')


def _hash(value: Any) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


def _now(clock) -> float:
    value = clock()
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError('clock returned an invalid time')
    return float(value)


def _safe_reason(reason: Any) -> str:
    if type(reason) is not str or not reason.strip() or len(reason) > MAX_REASON:
        raise ValueError('invalid safe reason')
    if '\0' in reason or '\n' in reason or '\r' in reason:
        raise ValueError('invalid safe reason')
    # Keep provider output from becoming a credential transport or an unbounded
    # diagnostic channel.  This intentionally accepts ordinary source text.
    if re.search(r'(?i)\bbearer\s+\S+|\b(?:token|secret|password|passwd|authorization|credential|api[_-]?key)\s*[:=]\s*\S+', reason):
        raise ValueError('invalid safe reason')
    return reason.strip()


def _bounded_json(value: Any, name: str, *, object_only: bool = False) -> Any:
    try:
        checked = orchid_contract.json_value(value)
    except (TypeError, ValueError, OverflowError) as error:
        raise ValueError(f'invalid {name}') from error
    if object_only and type(checked) is not dict:
        raise ValueError(f'{name} must be an object')
    return checked


def _public_principal(row: Mapping[str, Any]) -> dict[str, Any]:
    """Return the public snapshot; token_hash is intentionally never copied."""
    principal_id = row['id']
    return {
        'id': principal_id,
        'principal_id': principal_id,
        'role': row['role'],
        'project_id': row['project_id'],
        'generation': row['generation'],
        'session_id': row['session_id'],
        'allowed_actions': json.loads(row['allowed_actions_json']),
        'expires_at': row['expires_at'],
        'revoked': bool(row['revoked']),
    }


class PrincipalStore:
    """Short-lived, hashed service principals bound to a project generation."""

    def __init__(self, store, clock=time.time):
        if not hasattr(store, 'connect'):
            raise TypeError('store must provide connect()')
        if not callable(clock):
            raise TypeError('clock must be callable')
        self.store = store
        self.clock = clock

    def _project(self, db, project_id: str):
        row = db.execute(
            'SELECT id,generation,owner_session_id FROM prism_projects WHERE id=?',
            (project_id,),
        ).fetchone()
        if row is None:
            raise ValueError('project not found')
        return row

    def _authenticate_db(self, db, token: str) -> dict[str, Any]:
        if type(token) is not str or not token or '\0' in token:
            raise ValueError('invalid principal')
        token_hash = hashlib.sha256(token.encode('utf-8')).hexdigest()
        row = db.execute('SELECT * FROM prism_principals WHERE token_hash=?', (token_hash,)).fetchone()
        now = _now(self.clock)
        if row is None or row['revoked'] or now >= row['expires_at']:
            raise ValueError('invalid principal')
        return _public_principal(row)

    def issue(self, role, *, project_id=None, generation=None, session_id=None,
              allowed_actions=(), ttl=900):
        if role not in ROLES:
            raise ValueError('invalid principal role')
        if type(ttl) not in (int, float) or isinstance(ttl, bool) or not math.isfinite(ttl) or not 0 < ttl <= MAX_TTL:
            raise ValueError('invalid principal ttl')

        if project_id is not None:
            _text(project_id, 'project id')
        if generation is not None:
            _positive_int(generation, 'generation')
        if session_id is not None:
            _text(session_id, 'session id')
        if type(allowed_actions) not in (tuple, list, set, frozenset):
            raise ValueError('allowed_actions must be a sequence')
        actions = []
        seen = set()
        for action in allowed_actions:
            _text(action, 'allowed action', maximum=128)
            if action != '*':
                try:
                    orchid_contract.identifier(action)
                except (TypeError, ValueError) as error:
                    raise ValueError('invalid allowed action') from error
            if action not in seen:
                seen.add(action)
                actions.append(action)

        if role in PROJECT_ROLES and project_id is None:
            raise ValueError('project-scoped principal requires project')
        if role in PROJECT_ROLES and generation is None:
            raise ValueError('project-scoped principal requires generation')
        if role == 'owner' and session_id is None:
            raise ValueError('owner principal requires session')
        if role in PROJECT_ROLES or project_id is not None:
            with self.store.connect() as db:
                project = self._project(db, project_id)
                # A future owner is issued for a prepared successor.  Current
                # authorization still fences it until that generation is active.
                if role == 'owner' and generation == project['generation'] and session_id != project['owner_session_id']:
                    raise ValueError('owner session does not control project')
                if generation is None:
                    generation = project['generation']

        raw_token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(raw_token.encode('utf-8')).hexdigest()
        principal_id = str(uuid.uuid4())
        now = _now(self.clock)
        expires_at = now + float(ttl)
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute(
                'INSERT INTO prism_principals '
                '(id,token_hash,role,project_id,generation,session_id,allowed_actions_json,expires_at,revoked) '
                'VALUES(?,?,?,?,?,?,?,?,0)',
                (principal_id, token_hash, role, project_id, generation, session_id,
                 json.dumps(actions, separators=(',', ':'), ensure_ascii=False), expires_at),
            )
            row = db.execute('SELECT * FROM prism_principals WHERE id=?', (principal_id,)).fetchone()
            principal = _public_principal(row)
        return {'token': raw_token, 'principal': principal}

    def authenticate(self, token):
        with self.store.connect() as db:
            return self._authenticate_db(db, token)

    def authorize(self, token, action, project_id, *, db=None):
        action = _text(action, 'action', maximum=128)
        if action != '*':
            try:
                orchid_contract.identifier(action)
            except (TypeError, ValueError) as error:
                raise ValueError('invalid action') from error
        if project_id is not None:
            project_id = _text(project_id, 'project id')

        def check(connection):
            principal = self._authenticate_db(connection, token)
            role = principal['role']
            if project_id is None:
                if role not in {'operator', 'host'} or principal['project_id'] is not None:
                    raise ValueError('global action requires global principal')
                allowed = principal['allowed_actions']
                if action not in allowed and '*' not in allowed:
                    raise ValueError('action not authorized')
                if not self._global_action(action, role):
                    raise ValueError('host action is restricted')
                return principal
            project = self._project(connection, project_id)
            if principal['project_id'] is not None and principal['project_id'] != project_id:
                raise ValueError('principal project mismatch')
            if principal['generation'] is not None and principal['generation'] != project['generation']:
                if not self._stale_worker_read(connection, principal, project, action):
                    raise ValueError('stale principal generation')
            if role in PROJECT_ROLES:
                if role == 'owner' and principal['session_id'] != project['owner_session_id']:
                    raise ValueError('stale owner principal')
            allowed = principal['allowed_actions']
            if action not in allowed and '*' not in allowed:
                raise ValueError('action not authorized')
            if role == 'host' and not self._host_action(action):
                raise ValueError('host action is restricted')
            if role == 'worker' and action.startswith('peer.'):
                if action not in {'peer.open', 'peer.propose', 'peer.challenge', 'peer.revise',
                                  'peer.ask', 'peer.observe'} or action not in allowed:
                    raise ValueError('peer discussion requires an explicit scoped action')
            if role == 'worker' and self._worker_forbidden(action):
                raise ValueError('worker action is restricted')
            return principal

        if db is not None:
            return check(db)
        with self.store.connect() as connection:
            return check(connection)

    @staticmethod
    def _stale_worker_read(db, principal, project, action: str) -> bool:
        if principal['role'] != 'worker' or action not in STALE_WORKER_READ_ACTIONS:
            return False
        if principal['generation'] is None or principal['generation'] >= project['generation']:
            return False
        row = db.execute(
            'SELECT 1 FROM attempts a JOIN prism_tasks t ON t.job_id=a.job_id '
            'WHERE t.project_id=? AND a.principal_id=? AND a.generation=? '
            'AND a.native_handle_json IS NOT NULL AND a.session_ref IS NOT NULL LIMIT 1',
            (project['id'], principal['principal_id'], principal['generation']),
        ).fetchone()
        return row is not None

    @staticmethod
    def _action_words(action: str) -> set[str]:
        return {word for word in re.split(r'[^a-z0-9]+', action.casefold()) if word}

    @classmethod
    def _host_action(cls, action: str) -> bool:
        words = cls._action_words(action)
        if words & {'activate', 'activation', 'accept', 'acceptance', 'approve', 'approval',
                    'integrate', 'integration', 'merge', 'cancel', 'pause', 'start', 'bind',
                    'rename', 'rebind', 'sync', 'draft', 'decide', 'prepare'}:
            return False
        # A global host token may name only a read/create verb.  Requiring the
        # final action segment prevents wildcard scopes from authorizing a
        # compound command such as ``project.create_and_delete``.
        segments = [word for word in re.split(r'[^a-z0-9]+', action.casefold()) if word]
        return bool(segments) and segments[-1] in {
            'read', 'list', 'get', 'inspect', 'snapshot', 'status', 'events', 'observe', 'create', 'attach'
        }

    @classmethod
    def _global_action(cls, action: str, role: str) -> bool:
        if role == 'host':
            return cls._host_action(action)
        # No project-bound operator action may silently target an absent
        # project.  These are the explicit catalog/create actions used by the
        # controller's project-creation transaction.
        return action in {'project.create', 'project.attach', 'catalog.read'}

    @classmethod
    def _worker_forbidden(cls, action: str) -> bool:
        return bool(cls._action_words(action) & {
            'accept', 'acceptance', 'approve', 'approval', 'integrate', 'integration',
            'activate', 'activation', 'merge', 'decide', 'send',
        })

    def revoke(self, principal_id):
        principal_id = _text(principal_id, 'principal id')
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            changed = db.execute('UPDATE prism_principals SET revoked=1 WHERE id=?', (principal_id,)).rowcount
            if changed != 1:
                raise ValueError('principal not found')


class CommandLedger:
    """Durable idempotency fence around provider/GitHub command intent.

    Revision policy: admission, submission, and unknown status events retain
    the current project revision; an observed or reconciled external result is
    the only lifecycle transition that increments it, in the same transaction.
    """

    def __init__(self, store, clock=time.time):
        self.store = store
        self.clock = clock
        self.principals = PrincipalStore(store, clock)

    @staticmethod
    def _command_id(value):
        return _text(value, 'command id')

    @staticmethod
    def _request(request, action, target_id):
        if type(request) is not dict:
            raise ValueError('invalid action request')
        try:
            request = orchid_contract.json_value(request)
            orchid_contract.exact_fields(
                request, ('request_id', 'ref', 'action_id', 'params', 'expected_revision'))
            orchid_contract.identifier(request['request_id'])
            orchid_contract.object_ref(request['ref'])
        except (TypeError, ValueError, KeyError) as error:
            raise ValueError('invalid action request') from error
        if request['ref']['product_id'] != 'prism' or request['ref']['object_type'] != 'project':
            raise ValueError('invalid Prism project reference')
        _project_uuid(request['ref']['object_id'])
        action = _text(action, 'action', maximum=128)
        target_id = _text(target_id, 'target id')
        try:
            orchid_contract.identifier(action)
            orchid_contract.identifier(request['action_id'])
            orchid_contract.identifier(target_id)
        except (TypeError, ValueError) as error:
            raise ValueError('invalid action or target') from error
        if request['action_id'] != action:
            raise ValueError('action mismatch')
        _revision(request['expected_revision'])
        return request

    @staticmethod
    def _row(db, command_id):
        row = db.execute('SELECT * FROM external_commands WHERE id=?', (command_id,)).fetchone()
        if row is None:
            raise ValueError('command not found')
        return row

    @staticmethod
    def _decoded(value, name):
        if value is None:
            return None
        try:
            return orchid_contract.json_value(json.loads(value))
        except (TypeError, ValueError, json.JSONDecodeError) as error:
            raise ValueError(f'invalid stored {name}') from error

    @classmethod
    def _record(cls, row, *, dispatch_allowed=None):
        handle = cls._decoded(row['handle_json'], 'handle')
        result = cls._decoded(row['result_json'], 'result')
        record = {
            'id': row['id'],
            'command_id': row['id'],
            'project_id': row['project_id'],
            'request_key': row['request_key'],
            'payload_hash': row['payload_hash'],
            'action': row['action'],
            'principal_id': row['principal_id'],
            'generation': row['generation'],
            'expected_revision': row['expected_revision'],
            'target_id': row['target_id'],
            'state': row['state'],
            'handle': handle,
            'result': result,
            'created_at': row['created_at'],
            'updated_at': row['updated_at'],
        }
        if row['state'] == 'unknown' and isinstance(result, dict):
            record['safe_reason'] = result.get('safe_reason')
        if dispatch_allowed is not None:
            record['dispatch_allowed'] = bool(dispatch_allowed)
        return record

    @staticmethod
    def _event(db, row, state, revision, now):
        # Event payload is deliberately a small exact-state record; provider
        # output remains in external_commands.result_json and is never faked.
        payload = json.dumps({'state': state}, separators=(',', ':'), ensure_ascii=False)
        db.execute(
            'INSERT INTO prism_project_events '
            '(project_id,object_type,object_id,event_type,principal_id,generation,revision,payload_json,at) '
            'VALUES(?,?,?,?,?,?,?,?,?)',
            (row['project_id'], 'external_command', row['id'], f'external_command.{state}',
             row['principal_id'], row['generation'], revision, payload, now),
        )

    @staticmethod
    def _checked_result(result, verb):
        checked = _bounded_json(result, 'command result', object_only=True)
        if checked.get('status') not in TERMINAL_RESULT_STATES:
            raise ValueError(f'{verb} result must have a terminal status')
        if 'safe_reason' in checked and checked['safe_reason'] is not None:
            checked['safe_reason'] = _safe_reason(checked['safe_reason'])
        return checked

    def _advance(self, command_id, *, state, result=None, handle=None, safe_reason=None,
                 expected_states=(), observed=False):
        command_id = self._command_id(command_id)
        now = _now(self.clock)
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = self._row(db, command_id)
            if row['state'] not in expected_states:
                raise ValueError('illegal command state transition')
            if handle is not None:
                checked_handle = _bounded_json(handle, 'native handle', object_only=True)
                if row['handle_json'] is not None and _canonical(self._decoded(row['handle_json'], 'handle')) != _canonical(checked_handle):
                    raise ValueError('native handle is immutable')
                handle_json = json.dumps(checked_handle, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
            else:
                handle_json = row['handle_json']
            result_json = row['result_json']
            if result is not None:
                checked_result = _bounded_json(result, 'command result')
                result_json = json.dumps(checked_result, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
            if safe_reason is not None:
                checked_reason = _safe_reason(safe_reason)
                retained = self._decoded(row['result_json'], 'result') if row['action'] == 'peer.ask' else None
                result_json = json.dumps({'safe_reason': checked_reason,
                    **({'peer_pool_key': retained['peer_pool_key']}
                       if isinstance(retained, dict) and isinstance(retained.get('peer_pool_key'), str) else {})},
                    separators=(',', ':'), ensure_ascii=False)

            revision = db.execute('SELECT revision FROM prism_projects WHERE id=?', (row['project_id'],)).fetchone()
            if revision is None:
                raise ValueError('project not found')
            revision = revision[0]
            db.execute(
                'UPDATE external_commands SET state=?,handle_json=?,result_json=?,updated_at=? WHERE id=? AND state=?',
                (state, handle_json, result_json, now, command_id, row['state']),
            )
            if observed:
                changed = db.execute(
                    'UPDATE prism_projects SET revision=revision+1 WHERE id=? AND revision=?',
                    (row['project_id'], revision),
                ).rowcount
                if changed != 1:
                    raise ValueError('project revision changed')
                revision += 1
            updated = self._row(db, command_id)
            self._event(db, updated, state, revision, now)
            return self._record(updated)

    def admit(self, token, request, *, action, target_id, on_admit=None):
        request = self._request(request, action, target_id)
        project_id = request['ref']['object_id']
        payload_hash = _hash(request)
        request_key = request['request_id']
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            principal = self.principals.authorize(token, action, project_id, db=db)
            project = db.execute(
                'SELECT id,generation,revision FROM prism_projects WHERE id=?', (project_id,)
            ).fetchone()
            if project is None:
                raise ValueError('project not found')
            existing = db.execute(
                'SELECT * FROM external_commands WHERE project_id=? AND request_key=?',
                (project_id, request_key),
            ).fetchone()
            if existing is not None:
                if (existing['payload_hash'] != payload_hash or existing['action'] != action or
                        existing['target_id'] != target_id):
                    raise ValueError('request key already belongs to another command')
                return self._record(existing, dispatch_allowed=False)
            if request['expected_revision'] != project['revision']:
                raise ValueError('stale project revision')
            command_id = str(uuid.uuid4())
            now = _now(self.clock)
            db.execute(
                'INSERT INTO external_commands '
                '(id,project_id,request_key,payload_hash,action,principal_id,generation,expected_revision,target_id,state,handle_json,result_json,created_at,updated_at) '
                'VALUES(?,?,?,?,?,?,?,?,?,?,NULL,NULL,?,?)',
                (command_id, project_id, request_key, payload_hash, action, principal['principal_id'],
                 project['generation'], request['expected_revision'], target_id, 'admitted', now, now),
            )
            row = self._row(db, command_id)
            self._event(db, row, 'admitted', project['revision'], now)
            if on_admit is not None:
                on_admit(db, row)
            return self._record(row, dispatch_allowed=True)

    def mark_submitted(self, command_id, handle):
        return self._advance(command_id, state='submitted', handle=handle,
                             expected_states=('admitted',))

    def recover_conversation_submission(self, command_id, handle):
        command = self.get(command_id)
        if command['action'] != 'conversation.send' or command['state'] != 'unknown':
            raise ValueError('only an unknown project message may recover a native submission')
        return self._advance(command_id, state='submitted', handle=handle,
                             result={'status': 'accepted', 'recovered': True},
                             expected_states=('unknown',))

    def mark_observed(self, command_id, result):
        checked = self._checked_result(result, 'observed')
        return self._advance(command_id, state='observed', result=checked,
                             expected_states=('submitted',), observed=True)

    def complete_local(self, command_id, result):
        """Record a verified local mutation without inventing a submitted native run."""
        command = self.get(command_id)
        if command['action'] not in {'project.rename', 'project.rebind', 'task.create', 'task.retry', 'queue.pause',
                                     'source.attach', 'conversation.attach', 'context.update', 'repository.bind', 'handoff.activate', 'handoff.fail',
                                     'review.request', 'review.decide', 'peer.open', 'peer.propose', 'peer.challenge',
                                     'peer.revise', 'peer.reveal', 'peer.decide', 'peer.observe', 'wave.next',
                                     'autonomy.configure', 'wave.dispatch'}:
            raise ValueError('action requires external submission evidence')
        return self._advance(command_id, state='observed', result=self._checked_result(result, 'local'),
                             expected_states=('admitted',), observed=True)

    def reject(self, command_id, safe_reason):
        """A known rejection before external submission does not require reconciliation."""
        result = {'status': 'rejected', 'safe_reason': _safe_reason(safe_reason)}
        return self._advance(command_id, state='rejected', result=result, expected_states=('admitted',))

    def complete_effect(self, command_id, result):
        """Finish an observed Git effect; Git IDs are not native agent handles."""
        command = self.get(command_id)
        if command['action'] not in {'github.sync', 'github.worktree', 'github.draft', 'task.retry'}:
            raise ValueError('action is not a Git delivery effect')
        if not isinstance(result, dict) or result.get('status') != 'completed' or not isinstance(result.get('delivery'), dict):
            raise ValueError('verified delivery receipt required')
        return self._advance(command_id, state='observed', result=self._checked_result(result, 'delivery'),
                             expected_states=('admitted',), observed=True)

    def mark_unknown(self, command_id, safe_reason):
        return self._advance(command_id, state='unknown', safe_reason=safe_reason,
                             expected_states=('admitted', 'submitted'))

    def reconcile(self, command_id, result):
        checked = self._checked_result(result, 'reconciled')
        return self._advance(command_id, state='reconciled', result=checked,
                             expected_states=('unknown',), observed=True)

    def get(self, command_id):
        command_id = self._command_id(command_id)
        with self.store.connect() as db:
            return self._record(self._row(db, command_id))

    def assert_transfer_safe(self, db, project_id, *, except_command_id=None):
        project_id = _text(project_id, 'project id')
        if db.execute('SELECT 1 FROM prism_projects WHERE id=?', (project_id,)).fetchone() is None:
            raise ValueError('project not found')
        if except_command_id is not None:
            except_command_id = self._command_id(except_command_id)
            exception = db.execute(
                'SELECT project_id FROM external_commands WHERE id=?', (except_command_id,)
            ).fetchone()
            if exception is None or exception['project_id'] != project_id:
                raise ValueError('exception command does not belong to project')
            rows = db.execute(
                'SELECT * FROM external_commands WHERE project_id=? AND state IN (?,?,?) AND id<>?',
                (project_id, *UNRESOLVED_STATES, except_command_id),
            ).fetchall()
        else:
            rows = db.execute(
                'SELECT * FROM external_commands WHERE project_id=? AND state IN (?,?,?)',
                (project_id, *UNRESOLVED_STATES),
            ).fetchall()
        for row in rows:
            if row['state'] == 'submitted' and self._submitted_worker_transfer_safe(db, row):
                continue
            raise ValueError('unresolved external command blocks owner transfer')
        return True

    @staticmethod
    def _submitted_worker_transfer_safe(db, command) -> bool:
        """Allow transfer past only an acknowledged, bound native worker."""
        if command['action'] not in {'task.start', 'task.resume'}:
            return False
        row = db.execute(
            'SELECT a.id,a.job_id,a.state,a.generation,a.session_ref,a.native_handle_json, '
            'ns.id AS bound_session,ns.native_session_id,ns.active_attempt_id '
            'FROM attempts a JOIN prism_tasks t ON t.job_id=a.job_id '
            'JOIN native_sessions ns ON ns.id=a.session_ref '
            'WHERE a.command_id=? AND t.project_id=? LIMIT 1',
            (command['id'], command['project_id']),
        ).fetchone()
        if row is None or row['generation'] != command['generation']:
            return False
        if row['job_id'] != command['target_id'] or not row['native_handle_json']:
            return False
        try:
            handle = json.loads(row['native_handle_json'])
        except (TypeError, ValueError, json.JSONDecodeError):
            return False
        if not isinstance(handle, dict):
            return False
        native_ids = {handle.get(key) for key in ('native_session_id', 'thread_id', 'run_id', 'execution_id')}
        if row['native_session_id'] not in native_ids:
            return False
        allowed_states = {'running', 'waiting_on_approval', 'awaiting_review',
                          'failed', 'cancelled', 'accepted', 'rejected'}
        if row['state'] not in allowed_states:
            return False
        if row['state'] in {'running', 'waiting_on_approval'} and row['active_attempt_id'] != row['id']:
            return False
        return True


__all__ = ['PrincipalStore', 'CommandLedger']
