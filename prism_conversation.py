"""Durable, project-scoped Prism conversation and exact native bindings."""

from __future__ import annotations

import hashlib
import math
import time
import uuid
from typing import Mapping

from native_sources import _redact
from prism_contract import project_id as checked_project_id


KINDS = {'user', 'assistant', 'tool', 'status', 'approval', 'system'}
AUTHORS = {'user', 'owner', 'worker', 'system'}
STATES = {'accepted', 'submitted', 'completed', 'unknown', 'rejected', 'blocked',
          'running', 'waiting_on_approval', 'failed', 'unverified'}


def _row(row):
    return dict(row) if row is not None else None


class ConversationStore:
    def __init__(self, store):
        self.store = store

    def append(self, project_id, message, *, db=None):
        if db is None:
            with self.store.connect() as connection:
                return self.append(project_id, message, db=connection)
        checked_project_id(project_id)
        if not isinstance(message, Mapping):
            raise ValueError('message must be an object')
        kind = message.get('kind')
        author = message.get('author_kind')
        state = message.get('observed_state', 'completed')
        if (type(kind) is not str or kind not in KINDS or
                type(author) is not str or author not in AUTHORS or
                type(state) is not str or state not in STATES):
            raise ValueError('invalid message kind, author or state')
        label = message.get('author_display')
        body = message.get('text')
        if (type(label) is not str or not label.strip() or len(label) > 200 or
                type(body) is not str or not body.strip() or
                len(body.encode('utf-8')) > 65536 or '\0' in body):
            raise ValueError('invalid message text or author')
        body = _redact(body)[0]
        native_text_hash = message.get('native_full_text_sha256')
        if native_text_hash is not None and (type(native_text_hash) is not str or
                len(native_text_hash) != 64 or any(char not in '0123456789abcdef' for char in native_text_hash)):
            raise ValueError('invalid native text hash')
        native_text_hash = native_text_hash or hashlib.sha256(body.encode('utf-8')).hexdigest()
        source_id = message.get('native_source_id')
        item_id = message.get('native_item_id')
        if (source_id is None) != (item_id is None):
            raise ValueError('native source and item must be paired')
        if item_id is not None and (type(item_id) is not str or not 1 <= len(item_id) <= 512 or '\0' in item_id):
            raise ValueError('invalid native item ID')
        if source_id is not None:
            source = db.execute('SELECT project_id FROM prism_context_sources WHERE id=?',
                                (source_id,)).fetchone()
            if source is None or source['project_id'] != project_id or not isinstance(item_id, str) or not item_id:
                raise ValueError('native source does not belong to project')
            existing = db.execute('SELECT * FROM prism_messages WHERE native_source_id=? AND native_item_id=?',
                                  (source_id, item_id)).fetchone()
            if existing is not None:
                same_native_text = (existing['text'] == body or
                    (existing['command_id'] is not None and
                     existing['native_text_sha256'] == native_text_hash))
                if (existing['project_id'] != project_id or not same_native_text or
                        existing['kind'] != kind or existing['author_kind'] != author):
                    raise ValueError('native item changed after projection')
                return _row(existing)
            session_id, turn_id = message.get('native_session_id'), message.get('native_turn_id')
            pending = []
            if kind == 'user' and type(session_id) is str:
                if type(turn_id) is str:
                    pending = db.execute('''SELECT * FROM prism_messages WHERE project_id=? AND kind='user'
                        AND command_id IS NOT NULL AND native_source_id IS NULL
                        AND native_session_id=? AND native_turn_id=? LIMIT 2''',
                        (project_id, session_id, turn_id)).fetchall()
                if turn_id is None:
                    pending = db.execute('''SELECT * FROM prism_messages WHERE project_id=? AND kind='user'
                        AND command_id IS NOT NULL AND native_source_id IS NULL AND native_session_id=?
                        AND sent_prompt_sha256=? LIMIT 2''',
                        (project_id, session_id, native_text_hash)).fetchall()
            if len(pending) == 1:
                db.execute('''UPDATE prism_messages SET native_source_id=?,native_item_id=?,native_text_sha256=?
                    WHERE id=? AND native_source_id IS NULL''',
                    (source_id, item_id, native_text_hash,
                     pending[0]['id']))
                return _row(db.execute('SELECT * FROM prism_messages WHERE id=?',
                                       (pending[0]['id'],)).fetchone())
        parent = message.get('parent_message_id')
        parent_native = message.get('parent_native_item_id')
        child_id = message.get('native_child_id')
        for value in (parent_native, child_id):
            if value is not None and (type(value) is not str or not 1 <= len(value) <= 256 or '\0' in value):
                raise ValueError('invalid native lineage')
        if parent is None and source_id is not None and parent_native:
            native_parent = db.execute('''SELECT id FROM prism_messages
                WHERE project_id=? AND native_source_id=? AND native_item_id=?''',
                (project_id, source_id, parent_native)).fetchone()
            parent = native_parent['id'] if native_parent else None
        if parent is not None and db.execute(
                'SELECT 1 FROM prism_messages WHERE id=? AND project_id=?',
                (parent, project_id)).fetchone() is None:
            raise ValueError('parent message does not belong to project')
        stream_id = message.get('stream_id')
        if stream_id is not None and db.execute(
                'SELECT 1 FROM prism_streams WHERE id=? AND project_id=?',
                (stream_id, project_id)).fetchone() is None:
            raise ValueError('stream does not belong to project')
        identifier = message.get('id') or str(uuid.uuid4())
        checked_project_id(identifier)
        created = message.get('created_at', time.time())
        if type(created) not in (float, int) or not math.isfinite(created) or created <= 0:
            raise ValueError('invalid message time')
        visibility = message.get('visibility', 'public')
        if visibility not in ('public', 'private'):
            raise ValueError('invalid message visibility')
        for name in ('native_session_id', 'native_turn_id'):
            value = message.get(name)
            if value is not None and (type(value) is not str or not 1 <= len(value) <= 256 or '\0' in value):
                raise ValueError('invalid native identity')
        command_id = message.get('command_id')
        if command_id is not None:
            checked_project_id(command_id)
            command = db.execute('SELECT project_id,action FROM external_commands WHERE id=?',
                                 (command_id,)).fetchone()
            if (command is None or command['project_id'] != project_id or
                    command['action'] not in {'conversation.send', 'goal.continue'}):
                raise ValueError('message command does not belong to project send')
        db.execute('''INSERT INTO prism_messages
            (id,project_id,kind,author_kind,author_display,text,parent_message_id,
             parent_native_item_id,native_child_id,stream_id,
             native_source_id,native_item_id,native_session_id,native_turn_id,command_id,
             visibility,observed_state,created_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            (identifier, project_id, kind, author, label, body, parent,
             parent_native, child_id, stream_id,
             source_id, item_id, message.get('native_session_id'), message.get('native_turn_id'),
             command_id, visibility, state, float(created)))
        if source_id is not None:
            db.execute('''UPDATE prism_messages SET parent_message_id=? WHERE project_id=?
                AND native_source_id=? AND parent_native_item_id=? AND parent_message_id IS NULL''',
                (identifier, project_id, source_id, item_id))
        return _row(db.execute('SELECT * FROM prism_messages WHERE id=?', (identifier,)).fetchone())

    def page(self, project_id, after=0, limit=50, *, before=None, db=None):
        if db is None:
            with self.store.connect() as connection:
                return self.page(project_id, after, limit, before=before, db=connection)
        checked_project_id(project_id)
        if type(after) is not int or after < 0 or type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError('invalid timeline cursor or limit')
        if before is not None and (type(before) is not int or before < 1 or after != 0):
            raise ValueError('invalid older timeline cursor')
        project = db.execute('SELECT revision FROM prism_projects WHERE id=?', (project_id,)).fetchone()
        if project is None:
            raise ValueError('project not found')
        if after:
            rows = db.execute('''SELECT * FROM prism_messages WHERE project_id=? AND cursor>?
                AND visibility='public' AND kind!='tool' ORDER BY cursor LIMIT ?''',
                (project_id, after, limit + 1)).fetchall()
            visible = [_row(row) for row in rows[:limit]]
            has_more, has_older = len(rows) > limit, False
        else:
            rows = db.execute('''SELECT * FROM prism_messages WHERE project_id=? AND cursor<?
                AND visibility='public' AND kind!='tool' ORDER BY cursor DESC LIMIT ?''',
                (project_id, before if before is not None else 2**63 - 1,
                 limit + 1)).fetchall()
            visible = [_row(row) for row in reversed(rows[:limit])]
            has_more, has_older = False, len(rows) > limit
        if after:
            activity_rows = db.execute('''SELECT * FROM prism_messages WHERE project_id=? AND cursor>?
                AND visibility='public' AND kind='tool' ORDER BY cursor DESC LIMIT 50''',
                (project_id, after)).fetchall()
        else:
            activity_rows = db.execute('''SELECT * FROM prism_messages WHERE project_id=? AND cursor<?
                AND visibility='public' AND kind='tool' ORDER BY cursor DESC LIMIT 50''',
                (project_id, before if before is not None else 2**63 - 1)).fetchall()
        activities = [_row(row) for row in reversed(activity_rows)]
        latest = db.execute('''SELECT * FROM prism_messages WHERE project_id=? AND visibility='public'
                               AND kind!='tool' ORDER BY cursor DESC LIMIT 1''', (project_id,)).fetchone()
        return {'project_id': project_id, 'after': after,
                'next_cursor': visible[-1]['cursor'] if visible else after,
                'previous_cursor': visible[0]['cursor'] if visible else before,
                'has_more': has_more, 'has_older': has_older,
                'messages': visible, 'activities': activities,
                'latest_message': _row(latest),
                'snapshot_revision': project['revision'], 'connection_state': 'current'}

    def bind_session(self, project_id, binding, source_id, *, db=None):
        if db is None:
            with self.store.connect() as connection:
                return self.bind_session(project_id, binding, source_id, db=connection)
        checked_project_id(project_id)
        if not isinstance(binding, Mapping):
            raise ValueError('native binding must be an object')
        source = db.execute('SELECT project_id FROM prism_context_sources WHERE id=? AND kind=?',
                            (source_id, 'conversation')).fetchone()
        project = db.execute('SELECT workspace,generation FROM prism_projects WHERE id=?',
                             (project_id,)).fetchone()
        if source is None or source['project_id'] != project_id or project is None:
            raise ValueError('source does not belong to project')
        runtime = binding.get('runtime')
        profile = binding.get('profile_scope')
        session = binding.get('native_session_id')
        workspace = binding.get('workspace')
        route_id = binding.get('route_id')
        if (runtime not in {'codex', 'claude', 'antigravity'} or
                any(type(value) is not str or not value or '\0' in value
                    for value in (profile, session, workspace, route_id)) or
                workspace != project['workspace']):
            raise ValueError('invalid native session binding')
        old = db.execute('''SELECT * FROM prism_session_bindings
                            WHERE runtime=? AND profile_scope=? AND native_session_id=?''',
                         (runtime, profile, session)).fetchone()
        if old is not None:
            if (old['project_id'], old['source_id'], old['workspace'], old['route_id']) != (
                    project_id, source_id, workspace, route_id):
                raise ValueError('native session already belongs to another project or route')
            return _row(old)
        identifier = str(uuid.uuid4())
        db.execute('''INSERT INTO prism_session_bindings
            (id,project_id,runtime,route_id,profile_scope,native_session_id,workspace,
             stream_id,source_id,owner_generation,state,created_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)''',
            (identifier, project_id, runtime, route_id, profile, session, workspace,
             binding.get('stream_id'), source_id, project['generation'], 'attached', time.time()))
        return _row(db.execute('SELECT * FROM prism_session_bindings WHERE id=?',
                               (identifier,)).fetchone())

    def cursor(self, source_id, *, db=None):
        if db is None:
            with self.store.connect() as connection:
                return self.cursor(source_id, db=connection)
        return _row(db.execute('SELECT * FROM prism_native_cursors WHERE source_id=?',
                               (source_id,)).fetchone())

    def advance_cursor(self, source_id, old, new, source_identity, *, db=None):
        if db is None:
            with self.store.connect() as connection:
                connection.execute('BEGIN IMMEDIATE')
                return self.advance_cursor(source_id, old, new, source_identity, db=connection)
        if type(old) is not int or type(new) is not int or old < 0 or new < old:
            raise ValueError('invalid native cursor')
        device, inode = source_identity.get('device'), source_identity.get('inode')
        prefix_hash = source_identity.get('committed_prefix_sha256')
        if (type(device) is not int or type(inode) is not int or device < 0 or inode < 0 or
                type(prefix_hash) is not str or len(prefix_hash) != 64 or
                any(char not in '0123456789abcdef' for char in prefix_hash)):
            raise ValueError('invalid source identity')
        source = db.execute('SELECT project_id FROM prism_context_sources WHERE id=?',
                            (source_id,)).fetchone()
        if source is None:
            raise ValueError('native source not found')
        current = self.cursor(source_id, db=db)
        if current is None:
            if old != 0:
                raise ValueError('native cursor changed')
            db.execute('''INSERT INTO prism_native_cursors
                (source_id,project_id,source_device,source_inode,committed_byte_offset,committed_prefix_sha256,last_item_id,observed_at,state)
                VALUES(?,?,?,?,?,?,NULL,?,'current')''',
                (source_id, source['project_id'], device, inode, new, prefix_hash, time.time()))
        else:
            if (current['committed_byte_offset'] != old or current['source_device'] != device or
                    current['source_inode'] != inode):
                raise ValueError('native cursor or file identity changed')
            db.execute('''UPDATE prism_native_cursors SET committed_byte_offset=?,committed_prefix_sha256=?,
                          observed_at=?,state='current' WHERE source_id=?''',
                       (new, prefix_hash, time.time(), source_id))
        return self.cursor(source_id, db=db)
