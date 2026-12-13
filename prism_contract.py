"""Prism's internal native identities and public action definitions."""
from pathlib import Path
import re
import uuid

from orchid_contract import exact_fields, identifier, json_value, product_descriptor

VERSION = '0.0.1'
HASH = re.compile(r'^[0-9a-f]{64}$')


def project_id(value):
    if not isinstance(value, str) or str(uuid.UUID(value)) != value:
        raise ValueError('canonical project UUID required')
    return value


def project_uri(value):
    return 'prism://project/' + project_id(value)


def parse_project_uri(value):
    prefix = 'prism://project/'
    if not isinstance(value, str) or not value.startswith(prefix):
        raise ValueError('invalid Prism project link')
    return project_id(value[len(prefix):])


def native_handle(value, *, action='observe'):
    required = {'runtime', 'profile', 'workspace'}
    optional = {'route_id', 'executable', 'executable_sha256', 'adapter_version', 'account_pool_id', 'model', 'effort',
                'requested_model', 'observed_model', 'owner_daemon_id', 'process_start_identity',
                'native_session_id', 'thread_id', 'turn_id', 'run_id', 'execution_id', 'read_only',
                'conversation_id', 'conversation_pending', 'source_uri'}
    exact_fields(value, required, optional)
    if value.get('executable_sha256') is not None and not HASH.fullmatch(str(value['executable_sha256'])):
        raise ValueError('invalid executable content hash')
    identifier(value['runtime'])
    if 'read_only' in value and type(value['read_only']) is not bool:
        raise ValueError('native read_only must be a boolean')
    if 'conversation_pending' in value and type(value['conversation_pending']) is not bool:
        raise ValueError('native conversation_pending must be a boolean')
    for field in ('profile', 'workspace'):
        if not isinstance(value[field], str) or not value[field] or '\0' in value[field]:
            raise ValueError('invalid native scope')
    if not Path(value['workspace']).is_absolute():
        raise ValueError('absolute native workspace required')
    for field in ('route_id', 'native_session_id', 'thread_id', 'turn_id', 'run_id', 'execution_id', 'conversation_id'):
        if value.get(field) is not None:
            identifier(value[field])
    runtime = value['runtime']
    if runtime == 'codex':
        identifier(value.get('thread_id'))
        if value.get('native_session_id') != value['thread_id']:
            raise ValueError('Codex thread/session mismatch')
        if action == 'cancel':
            identifier(value.get('turn_id'))
    elif runtime == 'claude':
        identifier(value.get('native_session_id'))
        if action == 'cancel' and not value.get('process_start_identity'):
            raise ValueError('Claude process identity required before cancellation')
    elif runtime == 'antigravity':
        identifier(value.get('run_id'))
        if value.get('source_uri') is not None and value['source_uri'] != 'antigravity://conversations/' + str(value.get('conversation_id')):
            raise ValueError('native conversation URI mismatch')
    else:
        # Discovery alone cannot establish a new adapter's lifecycle semantics.
        raise ValueError('native adapter capability is not established')
    return json_value(value, public=False)


def readiness_receipt(value):
    exact_fields(value, ('handoff_id', 'project_id', 'source_generation', 'target_route_id', 'native_handle',
                         'canonical_workspace', 'workspace_revision', 'packet_hash', 'source_commit',
                         'read_only_probe_id', 'read_only_probe_hash', 'observed_at', 'candidate_principal'))
    project_id(value['project_id'])
    for field in ('handoff_id', 'target_route_id', 'read_only_probe_id', 'candidate_principal'):
        identifier(value[field])
    for field in ('packet_hash', 'read_only_probe_hash'):
        if not isinstance(value[field], str) or not HASH.fullmatch(value[field]):
            raise ValueError('readiness evidence hash required')
    if type(value['source_generation']) is not int or value['source_generation'] < 1:
        raise ValueError('invalid readiness generation')
    handle = native_handle(value['native_handle'])
    workspace = Path(value['canonical_workspace'])
    if not workspace.is_absolute() or not workspace.is_dir() or workspace.resolve() != workspace:
        raise ValueError('canonical existing readiness workspace required')
    if handle['workspace'] != str(workspace) or handle.get('route_id') != value['target_route_id']:
        raise ValueError('readiness route/workspace mismatch')
    if type(value['observed_at']) not in (int, float) or value['observed_at'] <= 0:
        raise ValueError('readiness observation time required')
    # The controller compares these fields with actual native result and current source evidence.
    return json_value(value, public=False)


def _text(title, maximum=65536):
    return {'type': 'string', 'title': title, 'minLength': 1, 'maxLength': maximum}


def _list(title):
    return {'type': 'array', 'title': title, 'items': _text('Item'), 'maxItems': 200}


def _peer_sources():
    return {'type': 'array', 'title': 'Evidence sources', 'items': _text('Source ID', 512),
            'minItems': 1, 'maxItems': 20}


def _peer_receipt():
    fields = ('route_id', 'requested_model', 'observed_model', 'native_session_id', 'source_ref')
    return {'type': 'object', 'properties': {name: _text(name, 512) for name in fields},
            'required': list(fields), 'additionalProperties': False}


def _reviewed_tasks():
    return {'type': 'array', 'maxItems': 20, 'items': {'type': 'object',
        'properties': {'task_id': _text('Reviewed task ID', 128),
                       'fingerprint': _text('Review fingerprint', 128)},
        'required': ['task_id', 'fingerprint'], 'additionalProperties': False}}


def _wave_tasks():
    return {'type': 'array', 'minItems': 1, 'maxItems': 20,
        'items': {'type': 'object', 'properties': {
            'title': _text('Task title', 300), 'description': _text('Task description', 65536),
            'criteria': _list('Acceptance criteria'), 'paths': _list('Owned paths'),
            'depends_on': _list('Reviewed dependencies')},
            'required': ['title'], 'additionalProperties': False}}


def _action(name, label, fields, required=()):
    return {'action_id': name, 'label': label, 'parameter_schema': {
        'type': 'object', 'properties': fields, 'required': list(required), 'additionalProperties': False},
        'mutating': True, 'available': True, 'unavailable_reason': None}


ACTIONS = {item['action_id']: item for item in [
    _action('project.create', 'Create project', {'name': _text('Name', 200), 'workspace': _text('Folder', 4096),
            'goal': _text('Goal')}, ('name', 'workspace')),
    _action('project.attach', 'Attach existing project', {'name': _text('Name', 200), 'workspace': _text('Folder', 4096)},
            ('name', 'workspace')),
    _action('project.rename', 'Rename project', {'name': _text('Name', 200)}, ('name',)),
    _action('project.rebind', 'Reconnect folder', {'workspace': _text('Folder', 4096)}, ('workspace',)),
    _action('task.create', 'New task', {'title': _text('Title', 300), 'description': _text('Description'),
            'criteria': _list('Acceptance criteria'), 'paths': _list('Owned paths'), 'depends_on': _list('Dependencies'),
            'stream_id': _text('Stream ID', 128)}, ('title',)),
    _action('task.start', 'Start task', {'task_id': _text('Task ID', 128), 'route_id': _text('Worker', 128)},
            ('task_id', 'route_id')),
    _action('task.resume', 'Resume task', {'task_id': _text('Task ID', 128), 'prompt': _text('Prompt')},
            ('task_id', 'prompt')),
    _action('task.retry', 'Retry task', {'task_id': _text('Task ID', 128)}, ('task_id',)),
    _action('attempt.observe', 'Refresh attempt', {'attempt_id': _text('Attempt ID', 128)}, ('attempt_id',)),
    _action('attempt.cancel', 'Cancel attempt', {'attempt_id': _text('Attempt ID', 128)}, ('attempt_id',)),
    _action('queue.pause', 'Set queue state', {'paused': {'type': 'boolean', 'title': 'Paused'}}, ('paused',)),
    _action('source.attach', 'Attach context source', {'path': _text('Source path', 4096),
            'route_id': _text('Source profile (auto detects the conversation)', 128),
            'kind': {'type': 'string', 'enum': ['document', 'conversation', 'decision', 'result']}}, ('path', 'kind')),
    _action('conversation.send', 'Send message', {'text': _text('Message', 65536),
            'route_id': _text('Agent route', 128),
            'target_owner_native_session_id': _text('Native session ID', 256)}, ('text',)),
    _action('conversation.attach', 'Link current agent chat', {'source_id': _text('Source ID', 128),
            'workspace': _text('Project folder', 4096)}, ('source_id', 'workspace')),
    _action('peer.open', 'Open decision question', {'question': _text('Question', 4096),
            'reviewed_tasks': _reviewed_tasks()}, ('question',)),
    _action('peer.propose', 'Add independent proposal', {'round_id': _text('Round ID', 128),
            'text': _text('Proposal', 16384), 'source_refs': _peer_sources(),
            'route_receipt': _peer_receipt()}, ('round_id', 'text', 'source_refs', 'route_receipt')),
    _action('peer.challenge', 'Challenge peer proposal', {'round_id': _text('Round ID', 128),
            'text': _text('Challenge', 16384), 'source_refs': _peer_sources(),
            'route_receipt': _peer_receipt()}, ('round_id', 'text', 'source_refs', 'route_receipt')),
    _action('peer.revise', 'Revise peer proposal', {'round_id': _text('Round ID', 128),
            'text': _text('Revised proposal', 16384), 'source_refs': _peer_sources(),
            'route_receipt': _peer_receipt()}, ('round_id', 'text', 'source_refs', 'route_receipt')),
    _action('peer.reveal', 'Reveal independent proposals', {'round_id': _text('Round ID', 128)}, ('round_id',)),
    _action('peer.decide', 'Record owner decision', {'round_id': _text('Round ID', 128),
            'choice': _text('Chosen direction', 512), 'rationale': _text('Rationale', 16384),
            'source_refs': _peer_sources()}, ('round_id', 'choice', 'rationale', 'source_refs')),
    _action('peer.ask', 'Ask exact strong peer', {'round_id': _text('Round ID', 128),
            'route_id': _text('Verified route', 128), 'model': _text('Exact model', 128)},
            ('round_id', 'route_id', 'model')),
    _action('peer.observe', 'Refresh exact peer answer',
            {'ask_operation_id': _text('Peer operation ID', 128)}, ('ask_operation_id',)),
    _action('goal.continue', 'Ask selected owner to decide and continue',
            {'round_id': _text('Reviewed decision round ID', 128)}, ('round_id',)),
    _action('wave.next', 'Create reviewed next wave', {'round_id': _text('Decision round ID', 128),
            'tasks': _wave_tasks()}, ('round_id', 'tasks')),
    _action('wave.dispatch', 'Start eligible wave tasks',
            {'wave_operation_id': _text('Created wave operation ID', 128)}, ('wave_operation_id',)),
    _action('autonomy.configure', 'Set project autonomy limits', {
            'enabled': {'type': 'boolean', 'title': 'Enabled'},
            'max_tasks_per_wave': {'type': 'integer', 'minimum': 1, 'maximum': 20},
            'max_waves': {'type': 'integer', 'minimum': 1, 'maximum': 100},
            'allowed_paths': _list('Automatic write paths'),
            'peer_route_ids': {'type': 'array', 'title': 'Two strong peer routes',
                               'items': _text('Exact route ID', 128), 'maxItems': 2}},
            ('enabled', 'max_tasks_per_wave', 'max_waves', 'allowed_paths')),
    _action('context.update', 'Update project context', {'goal': _text('Goal', 65536),
            'plan': _list('Plan item'), 'decisions': _list('Decision'),
            'code_refs': _list('Code reference'), 'blockers': _list('Blocker')}),
    _action('handoff.prepare', 'Prepare successor', {'route_id': _text('Successor', 128)}, ('route_id',)),
    _action('owner.continue', 'Continue as active owner', {'handoff_id': _text('Handoff ID', 128),
            'prompt': _text('Prompt')}, ('handoff_id', 'prompt')),
    _action('handoff.activate', 'Transfer control', {'handoff_id': _text('Handoff ID', 128)}, ('handoff_id',)),
    _action('handoff.fail', 'Discard candidate', {'handoff_id': _text('Handoff ID', 128), 'reason': _text('Reason', 500)},
            ('handoff_id', 'reason')),
    _action('review.request', 'Request independent review', {'task_id': _text('Task ID', 128)}, ('task_id',)),
    _action('review.decide', 'Review result', {'task_id': _text('Task ID', 128), 'fingerprint': _text('Fingerprint', 128),
            'decision': {'type': 'string', 'enum': ['accepted', 'rejected']}}, ('task_id', 'fingerprint', 'decision')),
    _action('repository.bind', 'Attach repository', {'workspace': _text('Repository folder', 4096)}, ('workspace',)),
    _action('github.sync', 'Refresh GitHub', {'repository_id': _text('Repository ID', 128)}, ('repository_id',)),
    _action('github.worktree', 'Prepare worktree', {'task_id': _text('Task ID', 128), 'repository_id': _text('Repository ID', 128)},
            ('task_id', 'repository_id')),
    _action('github.draft', 'Create draft PR', {'task_id': _text('Task ID', 128), 'repository_id': _text('Repository ID', 128)},
            ('task_id', 'repository_id')),
    _action('github.commit', 'Commit task changes', {
        'task_id': _text('Task ID', 128), 'repository_id': _text('Repository ID', 128),
        'message': _text('Commit message', 512)}, ('task_id', 'repository_id', 'message')),
    _action('github.merge', 'Merge reviewed PR', {
        'task_id': _text('Task ID', 128), 'repository_id': _text('Repository ID', 128),
        'review_fingerprint': _text('Approved review fingerprint', 128),
        'merge_method': {'type': 'string', 'enum': ['merge', 'squash', 'rebase']}},
        ('task_id', 'repository_id', 'review_fingerprint')),
    _action('github.release', 'Create release', {
        'task_id': _text('Task ID', 128), 'repository_id': _text('Repository ID', 128),
        'tag': _text('Release tag', 256), 'title': _text('Release title', 512),
        'notes': _text('Release notes', 128 * 1024)},
        ('task_id', 'repository_id', 'tag', 'title', 'notes')),
    _action('github.initialize', 'Initialize repository', {
        'selected_paths': _list('Explicit initial paths'), 'message': _text('Initial commit message', 512)},
        ('selected_paths',)),
]}


def descriptor():
    return product_descriptor({'product_id': 'prism', 'product_version': VERSION, 'orchid_contract_version': 1,
        'display_name': 'Prism', 'theme': 'light', 'screens': [
            {'screen_id': screen, 'label': label, 'slot': screen} for screen, label in (
                ('project', 'Project'), ('execution', 'Execution'), ('providers', 'Providers'),
                ('workers', 'Worker Map'), ('github', 'GitHub'))], 'actions': list(ACTIONS.values())})
