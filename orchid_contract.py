"""Orchid 1: a small, product-independent JSON presentation/action contract."""
import json
import math
import re

CONTRACT_VERSION = 1
MAX_BYTES = 1024 * 1024
IDENTIFIER = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$')
CONNECTION_STATES = {'loading', 'empty', 'current', 'updating', 'stale', 'offline', 'denied', 'error'}
RESULT_STATES = {'completed', 'accepted', 'rejected', 'unknown'}


def identifier(value):
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise ValueError('invalid identifier')
    return value


def credential_key(key):
    name = re.sub(r'[^a-z0-9]', '', key.casefold())
    return (name in {'auth', 'authorization', 'cookie', 'setcookie'} or
            name.endswith(('token', 'secret', 'password', 'passwd', 'credential', 'credentials', 'apikey')))


def json_value(value, *, public=True):
    """Validate finite bounded JSON without turning source text into executable markup."""
    nodes = 0

    def visit(item, depth=0):
        nonlocal nodes
        nodes += 1
        if depth > 48 or nodes > 50000:
            raise ValueError('JSON structure limit exceeded')
        if type(item) is dict:
            for key, child in item.items():
                if type(key) is not str or (public and credential_key(key)):
                    raise ValueError('invalid or private JSON field')
                visit(child, depth + 1)
        elif type(item) is list:
            for child in item:
                visit(child, depth + 1)
        elif type(item) is float:
            if not math.isfinite(item):
                raise ValueError('non-finite JSON number')
        elif item is not None and type(item) not in (str, int, bool):
            raise ValueError('JSON primitives required')

    visit(value)
    encoded = json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)
    if len(encoded.encode()) > MAX_BYTES:
        raise ValueError('JSON payload exceeds limit')
    return json.loads(encoded)


def exact_fields(value, required, optional=()):
    if type(value) is not dict or not set(required) <= value.keys() or value.keys() - set(required) - set(optional):
        raise ValueError('invalid contract fields')


def revision(value):
    if type(value) is not int or value < 0:
        raise ValueError('non-negative integer revision required')
    return value


def object_ref(value):
    exact_fields(value, ('product_id', 'object_type', 'object_id'))
    for item in value.values():
        identifier(item)
    return dict(value)


def parameters(value, schema):
    """The JSON-schema subset needed by current forms; unknown keywords fail closed."""
    allowed = {'type', 'properties', 'required', 'additionalProperties', 'items', 'enum',
               'minimum', 'maximum', 'minLength', 'maxLength', 'minItems', 'maxItems', 'description', 'title', 'default'}
    if type(schema) is not dict or set(schema) - allowed:
        raise ValueError('unsupported parameter schema')
    kind = schema.get('type')
    types = {'object': dict, 'array': list, 'string': str, 'integer': int, 'number': (int, float),
             'boolean': bool, 'null': type(None)}
    expected = types.get(kind)
    if expected is None or (type(value) not in expected if isinstance(expected, tuple) else type(value) is not expected):
        raise ValueError('invalid parameter type')
    if 'enum' in schema and not any(type(value) is type(v) and value == v for v in schema['enum']):
        raise ValueError('invalid parameter choice')
    if kind == 'object':
        fields = schema.get('properties', {})
        if type(fields) is not dict or not set(schema.get('required', ())) <= value.keys():
            raise ValueError('missing required parameter')
        if schema.get('additionalProperties', False) is not False:
            raise ValueError('open parameter objects are not supported')
        if value.keys() - fields.keys():
            raise ValueError('unknown parameter')
        for key, child in value.items():
            parameters(child, fields[key])
    elif kind == 'array':
        if not schema.get('minItems', 0) <= len(value) <= schema.get('maxItems', 1000):
            raise ValueError('invalid parameter count')
        for child in value:
            parameters(child, schema.get('items', {}))
    elif kind == 'string':
        if not schema.get('minLength', 0) <= len(value) <= schema.get('maxLength', 65536) or '\0' in value:
            raise ValueError('invalid parameter length')
    elif kind in {'integer', 'number'}:
        if not math.isfinite(value) or not schema.get('minimum', -math.inf) <= value <= schema.get('maximum', math.inf):
            raise ValueError('invalid parameter range')
    return value


def product_descriptor(value):
    exact_fields(value, ('product_id', 'product_version', 'orchid_contract_version', 'display_name', 'theme', 'screens', 'actions'))
    identifier(value['product_id'])
    if type(value['orchid_contract_version']) is not int or value['orchid_contract_version'] != CONTRACT_VERSION:
        raise ValueError('incompatible Orchid contract version')
    if not isinstance(value['product_version'], str) or not re.fullmatch(r'\d+\.\d+\.\d+', value['product_version']):
        raise ValueError('invalid product version')
    if not isinstance(value['display_name'], str) or not value['display_name'].strip():
        raise ValueError('product name required')
    if type(value['screens']) is not list or not value['screens']:
        raise ValueError('product screens required')
    seen = set()
    for screen in value['screens']:
        exact_fields(screen, ('screen_id', 'label', 'slot'))
        identifier(screen['screen_id'])
        identifier(screen['slot'])
        if screen['screen_id'] in seen or not isinstance(screen['label'], str) or not screen['label']:
            raise ValueError('invalid or duplicate screen')
        seen.add(screen['screen_id'])
    if type(value['actions']) is not list:
        raise ValueError('actions must be a list')
    action_ids = set()
    for action in value['actions']:
        action_descriptor(action)
        if action['action_id'] in action_ids:
            raise ValueError('duplicate action')
        action_ids.add(action['action_id'])
    return json_value(value)


def action_descriptor(value):
    exact_fields(value, ('action_id', 'label', 'parameter_schema', 'mutating', 'available', 'unavailable_reason'))
    identifier(value['action_id'])
    if not isinstance(value['label'], str) or not value['label'].strip():
        raise ValueError('action label required')
    if type(value['mutating']) is not bool or type(value['available']) is not bool:
        raise ValueError('action flags must be boolean')
    if type(value['parameter_schema']) is not dict or value['parameter_schema'].get('type') != 'object':
        raise ValueError('action parameters require an object schema')
    if not value['available'] and (not isinstance(value['unavailable_reason'], str) or not value['unavailable_reason'].strip()):
        raise ValueError('unavailable action needs a reason')
    return json_value(value)


def host_capabilities(value):
    flags = ('can_read', 'can_call', 'can_read_resources', 'can_embed_ui', 'can_receive_events')
    exact_fields(value, (*flags, 'host_id', 'host_version', 'evidence_ref'))
    identifier(value['host_id'])
    if any(type(value[key]) is not bool for key in flags):
        raise ValueError('host capabilities must be explicit boolean evidence')
    if any(value[key] for key in flags) and not value['evidence_ref']:
        raise ValueError('claimed host capabilities need evidence')
    return json_value(value)


def action_request(value, actions, *, product_id, current_revision):
    exact_fields(value, ('request_id', 'ref', 'action_id', 'params', 'expected_revision'))
    identifier(value['request_id'])
    object_ref(value['ref'])
    if value['ref']['product_id'] != product_id:
        raise ValueError('wrong product')
    action = actions.get(value['action_id']) if isinstance(value['action_id'], str) else None
    if action is None or action.get('available') is not True:
        raise ValueError('action unavailable')
    parameters(value['params'], action['parameter_schema'])
    if action['mutating'] and revision(value['expected_revision']) != current_revision:
        raise ValueError('stale revision')
    return json_value(value)


def snapshot(ref, current_revision, observed_at, data, actions=(), connection_state='current'):
    object_ref(ref)
    revision(current_revision)
    if type(observed_at) not in (int, float) or not math.isfinite(observed_at) or observed_at < 0:
        raise ValueError('invalid observation time')
    if connection_state not in CONNECTION_STATES:
        raise ValueError('invalid connection state')
    return json_value({'ref': ref, 'revision': current_revision, 'observed_at': observed_at,
                       'connection_state': connection_state, 'data': data, 'actions': list(actions)})


def action_result(status, current_revision, operation_id=None, safe_reason=None):
    if status not in RESULT_STATES:
        raise ValueError('invalid action status')
    revision(current_revision)
    if operation_id is not None:
        identifier(operation_id)
    if safe_reason is not None and (not isinstance(safe_reason, str) or len(safe_reason) > 500):
        raise ValueError('invalid action reason')
    return json_value({'status': status, 'operation_id': operation_id,
                       'revision': current_revision, 'safe_reason': safe_reason})
