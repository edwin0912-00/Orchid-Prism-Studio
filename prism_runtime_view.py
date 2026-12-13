"""Bounded, read-only view of observed Prism native sessions."""

from __future__ import annotations

import json
import hashlib
import time

from prism_watchdog import SILENCE_SECONDS


MAX_CURSOR = 10 ** 18 - 1
TERMINAL = {'completed', 'failed', 'rejected', 'blocked'}


def _cursor(value):
    if type(value) is not int or not 0 <= value <= MAX_CURSOR:
        raise ValueError('invalid runtime cursor')
    return value


def _runtime_from_location(location):
    for runtime in ('codex', 'claude', 'antigravity'):
        if isinstance(location, str) and location.startswith(runtime + '://'):
            return runtime
    return 'unknown'


def _source_filter(source_ids, include_unbound):
    parts = []
    params = []
    if source_ids:
        parts.append('native_source_id IN (' + ','.join('?' for _ in source_ids) + ')')
        params.extend(source_ids)
    if include_unbound or not source_ids:
        parts.append('native_source_id IS NULL')
    return '(' + ' OR '.join(parts) + ')', params


def _turns(db, project_id, source_ids, session_id, include_unbound):
    source_sql, source_params = _source_filter(source_ids, include_unbound)
    rows = db.execute(f'''SELECT cursor,kind,native_source_id,native_item_id,native_turn_id
        FROM prism_messages WHERE project_id=? AND {source_sql} AND native_session_id=?
        AND visibility='public' ORDER BY cursor''',
        (project_id, *source_params, session_id)).fetchall()
    native_ids = [row['native_turn_id'] for row in rows if row['native_turn_id']]
    turns = []
    cursor_index = {}
    if native_ids:
        by_id = {}
        for row in rows:
            turn_id = row['native_turn_id']
            if turn_id:
                if turn_id not in by_id:
                    by_id[turn_id] = len(turns) + 1
                    turns.append({'id': turn_id, 'index': by_id[turn_id]})
                cursor_index[row['cursor']] = by_id[turn_id]
    else:
        current = None
        for row in rows:
            if row['kind'] == 'user' and row['native_source_id'] and row['native_item_id']:
                current = len(turns) + 1
                turns.append({'id': row['native_item_id'], 'index': current})
            if current is not None:
                cursor_index[row['cursor']] = current
    return len(turns), turns[-12:], cursor_index


def _lane_key(message):
    if message['author_kind'] == 'worker':
        exact = message['native_child_id'] or message['stream_id']
        return ('worker', exact or message['author_display'])
    if message['kind'] == 'tool':
        return ('tool', message['text'].split(':', 1)[0][:60])
    return ('owner', 'model')


def _lanes(db, project_id, source_ids, session_id, turn_index, include_unbound):
    source_sql, source_params = _source_filter(source_ids, include_unbound)
    fields = '''SELECT cursor,id,kind,author_kind,author_display,text,
        native_child_id,stream_id,native_source_id,native_item_id,native_turn_id,
        observed_state,created_at FROM prism_messages WHERE project_id=?'''
    scope = f''' AND {source_sql} AND native_session_id=? AND visibility='public' '''
    params = (project_id, *source_params, session_id)
    recent = db.execute(fields + scope + 'ORDER BY cursor DESC LIMIT 240', params).fetchall()
    # ponytail: 1024 recent worker records cover the first release; use a per-session
    # latest-worker index if a measured project outgrows this polling window.
    workers = db.execute(fields + scope + "AND author_kind='worker' ORDER BY cursor DESC LIMIT 1024",
                         params).fetchall()
    rows = sorted({row['cursor']: row for row in (*recent, *workers)}.values(),
                  key=lambda row: row['cursor'])
    lanes = {}
    pending = {}
    for row in rows:
        kind, key = _lane_key(row)
        lane_id = f'{kind}:{key}'
        lane = lanes.setdefault(lane_id, {
            'id': lane_id, 'kind': kind,
            'label': ('Model' if kind == 'owner' else row['author_display'] if kind == 'worker' else key)[:80],
            'state': 'unknown', 'last_observed_at': None, 'markers': [], 'spans': [],
        })
        lane['state'] = row['observed_state']
        lane['last_observed_at'] = row['created_at']
        turn = turn_index.get(row['cursor'])
        marker = {'kind': kind, 'cursor': row['cursor'], 'turn': turn, 'state': row['observed_state'],
                  'at': row['created_at'], 'message_id': row['id'],
                  'source_id': row['native_source_id'], 'text': row['text'][:200]}
        lane['markers'].append(marker)
        # Only an exact native child or stream identity can establish a span.
        exact = row['native_child_id'] or row['stream_id']
        if kind == 'worker' and exact and row['observed_state'] == 'running':
            pending[lane_id] = marker
        elif kind == 'worker' and exact and row['observed_state'] in TERMINAL and lane_id in pending:
            start = pending.pop(lane_id)
            if start['turn'] is not None:
                lane['spans'].append({'evidence': 'paired' if turn is not None else 'terminal_unplaced',
                                      'start_turn': start['turn'],
                                      'end_turn': turn, 'started_at': start['at'],
                                      'ended_at': row['created_at'],
                                      'source_id': row['native_source_id'] or start['source_id']})
    for lane_id, start in pending.items():
        if start['turn'] is not None:
            lanes[lane_id]['spans'].append({'evidence': 'open', 'start_turn': start['turn'],
                                            'end_turn': None, 'started_at': start['at'],
                                            'ended_at': None, 'source_id': start['source_id']})
    ordered = sorted(lanes.values(), key=lambda lane: (lane['kind'] != 'owner', lane['kind'] == 'tool',
                                                       -(lane['last_observed_at'] or 0), lane['label']))
    for lane in ordered:
        lane['markers'] = lane['markers'][-8:]
        for marker in lane['markers'][:-1]:
            marker['text'] = ''
        lane['spans'] = lane['spans'][-8:]
    return ordered[:60], max(0, len(ordered) - 60)


def _command_spans(db, project_id, source_ids, session_id, turn_index, include_unbound):
    rows = db.execute('''SELECT e.object_id,e.event_type,e.at,c.action,c.handle_json
        FROM prism_project_events e JOIN external_commands c ON c.id=e.object_id
        WHERE e.project_id=? AND e.object_type='external_command'
        AND e.event_type IN ('external_command.admitted','external_command.observed',
                             'external_command.rejected','external_command.unknown')
        ORDER BY e.seq DESC LIMIT 240''', (project_id,)).fetchall()
    commands = {}
    for row in reversed(rows):
        try:
            handle = json.loads(row['handle_json']) if row['handle_json'] else {}
        except (TypeError, ValueError):
            continue
        if not isinstance(handle, dict) or handle.get('native_session_id') != session_id:
            continue
        entry = commands.setdefault(row['object_id'], {'action': row['action'], 'start': None, 'end': None})
        if row['event_type'] == 'external_command.admitted':
            entry['start'] = row['at']
        elif row['event_type'] in {'external_command.observed', 'external_command.rejected'}:
            entry['end'] = row['at']
    result = []
    for command_id, entry in commands.items():
        if entry['start'] is None:
            continue
        turn = db.execute('''SELECT cursor,native_source_id FROM prism_messages
            WHERE project_id=? AND command_id=? LIMIT 1''',
            (project_id, command_id)).fetchone()
        if not turn or (turn['native_source_id'] not in source_ids and
                        not (turn['native_source_id'] is None and include_unbound)):
            continue
        index = turn_index.get(turn['cursor'])
        if index is not None:
            result.append({'id': command_id, 'label': entry['action'],
                           'evidence': 'paired' if entry['end'] is not None else 'open',
                           'start_turn': index, 'end_turn': index if entry['end'] is not None else None,
                           'started_at': entry['start'], 'ended_at': entry['end']})
    return result[-30:]


def _lane_overview(db, project_id, attempt_rows, selected_lane_id):
    if selected_lane_id is not None and (type(selected_lane_id) is not str or
            not 1 <= len(selected_lane_id) <= 100 or
            any(ord(char) < 33 or ord(char) > 126 for char in selected_lane_id)):
        raise ValueError('invalid selected lane')
    sources = {}
    session_sources = {}
    prefixes = {'codex': 'codex://threads/', 'claude': 'claude://sessions/',
                'antigravity': 'antigravity://conversations/'}
    for row in db.execute('SELECT id,location,native_handle_json FROM prism_context_sources WHERE project_id=?',
                          (project_id,)):
        runtime = _runtime_from_location(row['location'])
        sources[row['id']] = runtime
        prefix = prefixes.get(runtime)
        if prefix and row['location'].startswith(prefix):
            session = row['location'][len(prefix):]
            try:
                handle = json.loads(row['native_handle_json'] or '{}')
            except (TypeError, ValueError):
                handle = {}
            route_id = handle.get('route_id') if isinstance(handle, dict) else None
            if session and not any(char in session for char in '/?#') and isinstance(route_id, str):
                session_sources.setdefault((runtime, session, route_id), set()).add(row['id'])
    streams = {row['id']: row['name'] for row in db.execute(
        'SELECT id,name FROM prism_streams WHERE project_id=?', (project_id,))}
    bindings = {}
    for row in db.execute('''SELECT source_id,native_session_id,route_id FROM prism_session_bindings
        WHERE project_id=?''', (project_id,)):
        bindings[(row['source_id'], row['native_session_id'])] = row['route_id']
    attempts_by_session = {}
    for row in attempt_rows:
        for session_id in (row['native_session_id'], row['native_id']):
            if session_id:
                attempts_by_session.setdefault(session_id, {})[row['id']] = row
    rows = db.execute('''SELECT m.cursor,m.id,m.author_display,m.text,m.native_source_id,
        m.native_session_id,m.native_child_id,m.stream_id,m.observed_state,m.created_at
        FROM prism_messages m JOIN (
            SELECT MAX(cursor) cursor FROM prism_messages
            WHERE project_id=? AND visibility='public' AND author_kind='worker'
              AND native_session_id IS NOT NULL
              AND (native_child_id IS NOT NULL OR stream_id IS NOT NULL)
            GROUP BY native_source_id,native_session_id,COALESCE(native_child_id,stream_id)
        ) latest ON latest.cursor=m.cursor
        ORDER BY m.created_at DESC,m.cursor DESC LIMIT 1024''', (project_id,)).fetchall()
    workers = {}
    for row in rows:
        exact = row['native_child_id'] or row['stream_id']
        runtime = sources.get(row['native_source_id'], 'unknown')
        identity = [runtime, row['native_session_id'], exact]
        if runtime == 'unknown':
            identity.append(row['native_source_id'])
        lane_id = 'worker:' + hashlib.sha256(json.dumps(identity).encode()).hexdigest()
        if lane_id in workers:
            workers[lane_id]['source_ids'].add(row['native_source_id'])
            continue
        attempts = list(attempts_by_session.get(row['native_session_id'], {}).values())
        task = attempts[0] if len(attempts) == 1 else None
        native_state = row['observed_state']
        state = ('native_done_awaiting_review' if native_state == 'completed' else
                 native_state if native_state in {'running', 'waiting_on_approval', 'blocked', 'failed'} else
                 'unknown')
        silent = state == 'running' and time.time() - row['created_at'] >= SILENCE_SECONDS
        if silent:
            state = 'stale'
        workers[lane_id] = {'id': lane_id, 'kind': 'worker', 'runtime': runtime,
                            'label': row['author_display'][:80], 'state': state,
                            'state_reason': 'Немає нової нативної активності 20 хв' if silent else None,
                            'native_state': native_state, 'session_id': row['native_session_id'],
                            'child_id': exact, 'stream_id': row['stream_id'],
                            'group_id': row['stream_id'] or 'main',
                            'group_label': streams.get(row['stream_id'], 'Основний потік')[:80],
                            'task_id': task['job_id'] if task else None,
                            'task_title': task['title'][:120] if task else None,
                            'route_id': task['route_id'] if task else
                                bindings.get((row['native_source_id'], row['native_session_id'])),
                            'last_observed_at': row['created_at'],
                            'source_ids': {row['native_source_id']}}
    lanes = list(workers.values())
    for row in attempt_rows:
        native_state = row['native_state']
        task_state = row['task_state']
        session_id = row['native_session_id'] or row['native_id']
        linked_sources = set(session_sources.get((row['runtime'], session_id, row['route_id']), ()))
        state = (task_state if task_state in {'accepted', 'integrated'} else
                 'native_done_awaiting_review' if native_state in {'awaiting_review', 'completed'} else
                 native_state if native_state in {'running', 'waiting_on_approval', 'blocked', 'failed', 'queued'} else
                 'unknown')
        silent = state == 'running' and time.time() - row['updated_at'] >= SILENCE_SECONDS
        if silent:
            state = 'stale'
        lanes.append({'id': 'attempt:' + row['id'], 'kind': 'task',
                      'runtime': row['runtime'], 'label': row['title'][:80],
                      'state': state, 'native_state': native_state,
                      'state_reason': ('Немає нової нативної активності 20 хв' if silent else
                                       'Нативне джерело дій ще не підключене' if session_id and not linked_sources
                                       else None),
                      'session_id': session_id,
                      'child_id': None, 'stream_id': row['stream_id'],
                      'group_id': row['stream_id'] or 'main',
                      'group_label': streams.get(row['stream_id'], 'Основний потік')[:80],
                      'task_id': row['job_id'], 'task_title': row['title'][:120],
                      'route_id': row['route_id'], 'last_observed_at': row['updated_at'],
                      'source_ids': linked_sources})
    priority = {'waiting_on_approval': 0, 'blocked': 0, 'failed': 0, 'stale': 0,
                'running': 1, 'native_done_awaiting_review': 2, 'unknown': 3,
                'queued': 4, 'accepted': 5, 'integrated': 5}
    lanes.sort(key=lambda lane: (priority.get(lane['state'], 3),
                                 -(lane['last_observed_at'] or 0), lane['id']))
    selected = next((lane for lane in lanes if lane['id'] == selected_lane_id), None)
    focused = None
    if selected is not None:
        focused = {key: value for key, value in selected.items() if key != 'source_ids'}
        focused['source_ids'] = sorted(source for source in selected['source_ids'] if source)
        focused['events'] = []
        if selected['kind'] == 'worker':
            source_ids = selected['source_ids']
            source_sql, source_params = _source_filter(sorted(source for source in source_ids if source),
                                                       None in source_ids)
            recent = db.execute(f'''SELECT id,kind,author_display,text,observed_state,created_at,
                native_source_id,native_item_id,native_turn_id FROM prism_messages
                WHERE project_id=? AND visibility='public' AND {source_sql}
                  AND native_session_id=? AND (author_kind='worker' OR kind='tool')
                  AND COALESCE(native_child_id,stream_id)=?
                ORDER BY cursor DESC LIMIT 20''',
                (project_id, *source_params, selected['session_id'],
                 selected['child_id'])).fetchall()
            focused['events'] = [{'id': row['id'], 'kind': row['kind'],
                                  'label': row['author_display'][:80],
                                  'text': row['text'][:200], 'state': row['observed_state'],
                                  'at': row['created_at'], 'source_id': row['native_source_id'],
                                  'native_item_id': row['native_item_id'],
                                  'turn_id': row['native_turn_id']} for row in reversed(recent)]
        elif selected['kind'] == 'task' and selected['source_ids'] and selected['session_id']:
            source_sql, source_params = _source_filter(sorted(selected['source_ids']), False)
            recent = db.execute(f'''SELECT id,kind,author_display,text,observed_state,created_at,
                native_source_id,native_item_id,native_turn_id FROM prism_messages
                WHERE project_id=? AND visibility='public' AND {source_sql}
                  AND native_session_id=? AND kind IN ('tool','status','assistant','progress')
                ORDER BY cursor DESC LIMIT 20''',
                (project_id, *source_params, selected['session_id'])).fetchall()
            focused['events'] = [{'id': row['id'], 'kind': row['kind'],
                                  'label': row['author_display'][:80],
                                  'text': row['text'][:200], 'state': row['observed_state'],
                                  'at': row['created_at'], 'source_id': row['native_source_id'],
                                  'native_item_id': row['native_item_id'],
                                  'turn_id': row['native_turn_id']} for row in reversed(recent)]
    visible = []
    for lane in lanes[:200]:
        visible.append({key: (sorted(source for source in value if source) if key == 'source_ids' else value)
                        for key, value in lane.items()})
    counts = {}
    for lane in visible:
        counts[lane['state']] = counts.get(lane['state'], 0) + 1
    unidentified = db.execute('''SELECT COUNT(*) FROM prism_messages
        WHERE project_id=? AND visibility='public' AND author_kind='worker'
          AND native_child_id IS NULL AND stream_id IS NULL''', (project_id,)).fetchone()[0]
    return visible, counts, len(lanes) - len(visible), unidentified, focused


def _group_activity(db, project_id, now):
    start = int(now - 3600)
    rows = db.execute('''SELECT COALESCE(m.stream_id,'main') group_id,
        COALESCE(s.name,'Основний потік') label,CAST(m.created_at/300 AS INTEGER) bucket,
        COUNT(*) events FROM prism_messages m LEFT JOIN prism_streams s ON s.id=m.stream_id
        WHERE m.project_id=? AND m.visibility='public' AND m.created_at>=?
        GROUP BY group_id,label,bucket ORDER BY bucket DESC LIMIT 256''',
        (project_id, start)).fetchall()
    groups = {}
    for row in rows:
        group = groups.setdefault(row['group_id'], {'id': row['group_id'],
            'label': row['label'][:80], 'buckets': []})
        group['buckets'].append({'at': row['bucket'] * 300, 'events': row['events'], 'accepted': 0})
    accepted = db.execute('''SELECT COALESCE(t.stream_id,'main') group_id,
        COALESCE(s.name,'Основний потік') label,CAST(j.updated_at/300 AS INTEGER) bucket,
        COUNT(*) accepted FROM prism_tasks t JOIN jobs j ON j.id=t.job_id
        LEFT JOIN prism_streams s ON s.id=t.stream_id
        WHERE t.project_id=? AND j.state IN ('accepted','integrated') AND j.updated_at>=?
        GROUP BY group_id,label,bucket ORDER BY bucket DESC LIMIT 256''',
        (project_id, start)).fetchall()
    for row in accepted:
        group = groups.setdefault(row['group_id'], {'id': row['group_id'],
            'label': row['label'][:80], 'buckets': []})
        bucket = next((item for item in group['buckets'] if item['at'] == row['bucket'] * 300), None)
        if bucket is None:
            bucket = {'at': row['bucket'] * 300, 'events': 0, 'accepted': 0}
            group['buckets'].append(bucket)
        bucket['accepted'] = row['accepted']
    selected = sorted(groups.values(), key=lambda group: (-sum(item['events'] for item in group['buckets']),
                                                           group['id']))[:5]
    for group in selected:
        group['buckets'].sort(key=lambda item: item['at'])
    return selected


def runtime_snapshot(db, project_id, after_message=0, after_event=0, *,
                     session_offset=0, selected_lane_id=None):
    """Return current cards plus bounded append-only deltas for one project."""
    after_message, after_event = _cursor(after_message), _cursor(after_event)
    if type(session_offset) is not int or not 0 <= session_offset <= 255:
        raise ValueError('invalid session offset')
    project = db.execute('SELECT id,name FROM prism_projects WHERE id=?', (project_id,)).fetchone()
    if project is None:
        raise ValueError('project not found')
    binding_rows = db.execute('''SELECT id,source_id,native_session_id,runtime,route_id,state
        FROM prism_session_bindings WHERE project_id=?''', (project_id,)).fetchall()
    bindings = {(row['source_id'], row['native_session_id']): row for row in binding_rows}
    bindings_by_session = {}
    for row in binding_rows:
        bindings_by_session.setdefault(row['native_session_id'], []).append(row)
    session_rows = db.execute('''SELECT m.native_source_id,m.native_session_id,MAX(m.created_at) last_at,
        MIN(s.location) source_location FROM prism_messages m
        LEFT JOIN prism_context_sources s ON s.id=m.native_source_id
        WHERE m.project_id=? AND m.native_session_id IS NOT NULL AND m.visibility='public'
        GROUP BY m.native_source_id,m.native_session_id ORDER BY last_at DESC LIMIT 256''',
        (project_id,)).fetchall()
    sessions = {}
    for row in session_rows:
        source_id, session_id = row['native_source_id'], row['native_session_id']
        binding = bindings.get((source_id, session_id))
        if source_id is None and len(bindings_by_session.get(session_id, [])) == 1:
            binding = bindings_by_session[session_id][0]
        runtime = binding['runtime'] if binding else _runtime_from_location(row['source_location'])
        if binding:
            key = ('bound', binding['id'])
        elif runtime != 'unknown':
            key = ('unbound', runtime, session_id)
        else:
            key = ('source', source_id or 'unbound', session_id)
        card = sessions.setdefault(key, {'runtime': runtime, 'session_id': session_id,
                                          'binding': binding, 'source_ids': set(),
                                          'include_unbound': False, 'last_at': None,
                                          'attempts': []})
        if source_id is None:
            card['include_unbound'] = True
        else:
            card['source_ids'].add(source_id)
        card['last_at'] = max(card['last_at'] or 0, row['last_at'])
    for binding in binding_rows:
        key = ('bound', binding['id'])
        card = sessions.setdefault(key, {'runtime': binding['runtime'],
                                          'session_id': binding['native_session_id'],
                                          'binding': binding, 'source_ids': set(),
                                          'include_unbound': False, 'last_at': None,
                                          'attempts': []})
        card['source_ids'].add(binding['source_id'])
    attempt_rows = db.execute('''SELECT a.id,a.job_id,a.runtime,a.route_id,a.native_id,
        a.state native_state,j.state task_state,a.updated_at,t.title,t.stream_id,n.native_session_id FROM attempts a
        JOIN prism_tasks t ON t.job_id=a.job_id
        JOIN jobs j ON j.id=a.job_id
        LEFT JOIN native_sessions n ON n.id=a.session_ref
        WHERE t.project_id=? ORDER BY a.updated_at DESC,a.id DESC LIMIT 256''',
        (project_id,)).fetchall()
    for row in attempt_rows:
        session_id = row['native_session_id'] or row['native_id']
        if not session_id:
            continue
        matches = [key for key, card in sessions.items()
                   if card['runtime'] == row['runtime'] and card['session_id'] == session_id]
        key = matches[0] if len(matches) == 1 else ('attempt', row['runtime'], session_id)
        card = sessions.setdefault(key, {'runtime': row['runtime'], 'session_id': session_id,
                                          'binding': None, 'source_ids': set(),
                                          'include_unbound': False, 'last_at': None,
                                          'attempts': []})
        display_state = (row['task_state'] if row['task_state'] in {'accepted', 'integrated'}
                         else row['native_state'])
        card['attempts'].append({'id': row['id'], 'label': row['title'][:120],
                                 'state': display_state, 'native_state': row['native_state'],
                                 'route_id': row['route_id'],
                                 'observed_at': row['updated_at']})
        card['last_at'] = max(card['last_at'] or 0, row['updated_at'])
    ordered_sessions = sorted(sessions, key=lambda key: (sessions[key]['last_at'] or 0, key), reverse=True)
    lane_overview, lane_counts, hidden_lanes, unidentified_activity, selected_lane = _lane_overview(
        db, project_id, attempt_rows, selected_lane_id)
    group_activity = _group_activity(db, project_id, time.time())
    cards = []
    # ponytail: the current session census is capped at 256; page by a stable snapshot offset until a larger census needs a cursor.
    for key in ordered_sessions[session_offset:session_offset + 12]:
        card = sessions[key]
        session_id = card['session_id']
        source_ids = sorted(card['source_ids'])
        binding = card['binding']
        if source_ids or card['include_unbound']:
            total, turns, turn_index = _turns(db, project_id, source_ids, session_id,
                                             card['include_unbound'])
            lanes, hidden = _lanes(db, project_id, source_ids, session_id, turn_index,
                                   card['include_unbound'])
        else:
            total, turns, turn_index, lanes, hidden = 0, [], {}, [], 0
        for attempt in card['attempts'][:12]:
            lanes.append({'id': 'attempt:' + attempt['id'], 'kind': 'task',
                          'label': attempt['label'], 'state': attempt['state'],
                          'last_observed_at': attempt['observed_at'], 'spans': [],
                          'markers': [{'kind': 'task', 'turn': None,
                                       'state': attempt['state'], 'at': attempt['observed_at'],
                                       'message_id': None, 'source_id': None,
                                       'native_item_id': None, 'text': attempt['label']}]})
        cards.append({'id': ':'.join(key), 'native_session_id': session_id,
                      'source_ids': source_ids, 'runtime': card['runtime'],
                      'route_id': binding['route_id'] if binding else None,
                      'state': card['attempts'][0]['state'] if card['attempts'] else
                               binding['state'] if binding else 'unknown',
                      'last_observed_at': card['last_at'], 'observed_turn_count': total if total else None,
                      'turns': turns, 'lanes': lanes[:60],
                      'hidden_lane_count': hidden + max(0, len(lanes) - 60),
                      'attempts': card['attempts'][:12],
                      'commands': _command_spans(db, project_id, source_ids, session_id,
                                                 turn_index, card['include_unbound'])})

    message_fields = '''SELECT cursor,id,kind,author_kind,author_display,text,
        native_session_id,native_turn_id,native_source_id,observed_state,created_at
        FROM prism_messages WHERE project_id=? AND visibility='public' '''
    event_fields = '''SELECT seq,event_type,object_type,object_id,at
        FROM prism_project_events WHERE project_id=? '''
    if after_message == 0:
        page = db.execute(message_fields + 'ORDER BY cursor DESC LIMIT 101', (project_id,)).fetchall()
        selected_messages = list(reversed(page[:100]))
        older_messages, more_messages = len(page) > 100, False
    else:
        page = db.execute(message_fields + 'AND cursor>? ORDER BY cursor LIMIT 101',
                          (project_id, after_message)).fetchall()
        selected_messages = page[:100]
        older_messages, more_messages = False, len(page) > 100
    if after_event == 0:
        page = db.execute(event_fields + 'ORDER BY seq DESC LIMIT 101', (project_id,)).fetchall()
        selected_events = list(reversed(page[:100]))
        older_events, more_events = len(page) > 100, False
    else:
        page = db.execute(event_fields + 'AND seq>? ORDER BY seq LIMIT 101',
                          (project_id, after_event)).fetchall()
        selected_events = page[:100]
        older_events, more_events = False, len(page) > 100
    observations = [
        {'project_id': project_id, 'id': row['id'], 'kind': row['kind'],
         'author_kind': row['author_kind'], 'label': row['author_display'][:80],
         'text': row['text'][:400], 'state': row['observed_state'],
         'session_id': row['native_session_id'], 'turn_id': row['native_turn_id'],
         'source_id': row['native_source_id'], 'at': row['created_at'],
         'cursor': {'message': row['cursor']}}
        for row in selected_messages]
    observations += [
        {'project_id': project_id, 'id': row['object_id'], 'kind': 'event',
         'label': row['event_type'], 'state': row['event_type'].rsplit('.', 1)[-1],
         'at': row['at'], 'cursor': {'event': row['seq']}}
        for row in selected_events]
    observations.sort(key=lambda item: (item['at'], item['id']))
    return {'project_id': project_id, 'project_name': project['name'],
            'lane_overview': lane_overview, 'lane_counts': lane_counts,
            'hidden_lane_count': hidden_lanes,
            'unidentified_worker_activity_count': unidentified_activity,
            'group_activity': group_activity, 'selected_lane': selected_lane,
            'sessions': cards, 'session_count': len(sessions),
            'session_offset': session_offset,
            'previous_session_offset': max(0, session_offset - 12) if session_offset else None,
            'next_session_offset': session_offset + 12 if session_offset + 12 < len(ordered_sessions) else None,
            'observations': observations,
            'next_cursor': {'message': selected_messages[-1]['cursor'] if selected_messages else after_message,
                            'event': selected_events[-1]['seq'] if selected_events else after_event},
            'has_more': more_messages or more_events,
            'has_older': older_messages or older_events,
            'observed_at': time.time()}
