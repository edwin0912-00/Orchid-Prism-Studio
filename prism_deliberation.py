"""Project-scoped peer deliberation evidence; no native execution or acceptance."""

from __future__ import annotations

import json
import time
import uuid

from board import Store
from native_sources import _redact


def _text(value, name, limit=4096):
    if type(value) is not str or not value.strip() or '\0' in value or len(value.encode('utf-8')) > limit:
        raise ValueError(f'invalid {name}')
    return _redact(value.strip())[0]


def _refs(value):
    if type(value) is not list or not 1 <= len(value) <= 32:
        raise ValueError('source references required')
    return [_text(item, 'source reference', 512) for item in value]


def _receipt(value):
    keys = {'route_id', 'requested_model', 'observed_model', 'native_session_id', 'source_ref'}
    if type(value) is not dict or set(value) != keys:
        raise ValueError('exact native route receipt required')
    result = {key: _text(value[key], key, 512) for key in keys}
    if result['requested_model'] != result['observed_model']:
        raise ValueError('observed peer model does not match requested model')
    return result


def _reviewed_tasks(value):
    if type(value) is not list or len(value) > 20:
        raise ValueError('invalid reviewed task references')
    result = []
    seen = set()
    for item in value:
        if type(item) is not dict or set(item) != {'task_id', 'fingerprint'}:
            raise ValueError('reviewed task and fingerprint required')
        task_id = _text(item['task_id'], 'reviewed task ID', 128)
        fingerprint = _text(item['fingerprint'], 'review fingerprint', 128)
        if task_id in seen:
            raise ValueError('duplicate reviewed task')
        seen.add(task_id)
        result.append({'task_id': task_id, 'fingerprint': fingerprint})
    return result


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def _entry(row):
    result = dict(row)
    result['source_refs'] = json.loads(result.pop('source_refs_json'))
    result['route_receipt'] = json.loads(result.pop('route_receipt_json'))
    return result


class DeliberationStore:
    """Append-only two-peer evidence with independent-proposal reveal."""

    def __init__(self, store: Store):
        if not isinstance(store, Store):
            raise TypeError('store must be a Store')
        self.store = store
        with store.connect() as db:
            columns = {row[1] for row in db.execute('PRAGMA table_info(prism_peer_rounds)')}
            if 'reviewed_tasks_json' not in columns:
                raise ValueError('Prism peer decisions require Store schema v5')

    @staticmethod
    def _round(db, round_id):
        row = db.execute('SELECT * FROM prism_peer_rounds WHERE id=?', (round_id,)).fetchone()
        if row is None:
            raise ValueError('peer round not found')
        return row

    @staticmethod
    def _current_owner(db, row, generation, session_id=None):
        project = db.execute('SELECT generation,owner_session_id FROM prism_projects WHERE id=?',
                             (row['project_id'],)).fetchone()
        if (project is None or type(generation) is not int or generation != row['owner_generation']
                or generation != project['generation']):
            raise ValueError('stale project owner generation')
        if session_id is not None and (session_id != row['owner_session_id']
                                       or session_id != project['owner_session_id']):
            raise ValueError('selected owner required')

    def open(self, project_id, question, owner_generation, request_key, reviewed_tasks=None):
        question = _text(question, 'question')
        request_key = _text(request_key, 'request key', 256)
        reviewed_tasks = _reviewed_tasks(reviewed_tasks or [])
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            project = db.execute('SELECT id,generation,owner_session_id FROM prism_projects WHERE id=?',
                                 (project_id,)).fetchone()
            if project is None or type(owner_generation) is not int or project['generation'] != owner_generation:
                raise ValueError('current project owner generation required')
            existing = db.execute('SELECT * FROM prism_peer_rounds WHERE project_id=? AND request_key=?',
                                  (project_id, request_key)).fetchone()
            if existing is not None:
                if (existing['question'] != question or existing['owner_generation'] != owner_generation
                        or existing['reviewed_tasks_json'] != _json(reviewed_tasks)):
                    raise ValueError('request key belongs to another decision')
                identifier = existing['id']
            else:
                identifier = str(uuid.uuid4())
                db.execute('''INSERT INTO prism_peer_rounds
                    (id,project_id,request_key,question,reviewed_tasks_json,owner_generation,owner_session_id,state,created_at)
                    VALUES(?,?,?,?,?,?,?,'collecting',?)''',
                    (identifier, project_id, request_key, question, _json(reviewed_tasks), owner_generation,
                     project['owner_session_id'], time.time()))
        return self.get(project_id, identifier)

    def record(self, round_id, actor, kind, text, source_refs, route_receipt, request_key):
        actor = _text(actor, 'actor', 128)
        if kind not in {'proposal', 'challenge', 'revised_proposal'}:
            raise ValueError('invalid peer entry kind')
        text = _text(text, 'peer text', 16 * 1024)
        source_refs = _refs(source_refs)
        route_receipt = _receipt(route_receipt)
        request_key = _text(request_key, 'request key', 256)
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            round_row = self._round(db, round_id)
            self._current_owner(db, round_row, round_row['owner_generation'])
            existing = db.execute('SELECT * FROM prism_peer_entries WHERE round_id=? AND request_key=?',
                                  (round_id, request_key)).fetchone()
            if existing is not None:
                if (existing['actor'] != actor or existing['kind'] != kind or existing['text'] != text
                        or existing['source_refs_json'] != _json(source_refs)
                        or existing['route_receipt_json'] != _json(route_receipt)):
                    raise ValueError('request key belongs to another peer entry')
                return _entry(existing)
            if round_row['state'] == 'collecting':
                if kind != 'proposal':
                    raise ValueError('initial independent proposal required')
                proposals = db.execute('''SELECT actor,route_receipt_json FROM prism_peer_entries
                    WHERE round_id=? AND kind='proposal' ''', (round_id,)).fetchall()
                if len(proposals) >= 2 or any(row['actor'] == actor for row in proposals):
                    raise ValueError('one independent proposal per peer required')
                if any(json.loads(row['route_receipt_json'])['observed_model'] == route_receipt['observed_model']
                       for row in proposals):
                    raise ValueError('independent strong peer model required')
            elif round_row['state'] == 'revealed':
                if kind == 'proposal':
                    raise ValueError('initial proposal phase is closed')
                count = db.execute('SELECT count(*) FROM prism_peer_entries WHERE round_id=?',
                                   (round_id,)).fetchone()[0]
                if count >= 6:
                    raise ValueError('peer exchange limit reached')
                if db.execute('SELECT 1 FROM prism_peer_entries WHERE round_id=? AND actor=? LIMIT 1',
                              (round_id, actor)).fetchone() is None:
                    raise ValueError('only initial peers may continue the discussion')
            else:
                raise ValueError('peer round already decided')
            identifier = str(uuid.uuid4())
            db.execute('''INSERT INTO prism_peer_entries
                (id,round_id,request_key,actor,kind,text,source_refs_json,route_receipt_json,created_at)
                VALUES(?,?,?,?,?,?,?,?,?)''',
                (identifier, round_id, request_key, actor, kind, text,
                 _json(source_refs), _json(route_receipt), time.time()))
            return _entry(db.execute('SELECT * FROM prism_peer_entries WHERE id=?',
                                     (identifier,)).fetchone())

    def reveal(self, round_id, owner_generation):
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = self._round(db, round_id)
            self._current_owner(db, row, owner_generation)
            if row['state'] == 'collecting':
                count = db.execute('''SELECT count(DISTINCT actor) FROM prism_peer_entries
                    WHERE round_id=? AND kind='proposal' ''', (round_id,)).fetchone()[0]
                if count != 2:
                    raise ValueError('two independent peer proposals required')
                db.execute("UPDATE prism_peer_rounds SET state='revealed' WHERE id=?", (round_id,))
            elif row['state'] != 'revealed':
                raise ValueError('peer round already decided')
            project_id = row['project_id']
        return self.get(project_id, round_id)

    def decide(self, round_id, owner_session_id, owner_generation, choice, rationale, source_refs):
        choice = _text(choice, 'choice', 512)
        rationale = _text(rationale, 'rationale', 16 * 1024)
        refs = _refs(source_refs)
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = self._round(db, round_id)
            self._current_owner(db, row, owner_generation, owner_session_id)
            if row['state'] == 'decided':
                if (row['choice'] != choice or row['rationale'] != rationale
                        or row['decision_sources_json'] != _json(refs)):
                    raise ValueError('peer decision already recorded')
            elif row['state'] == 'revealed':
                db.execute('''UPDATE prism_peer_rounds SET state='decided',choice=?,rationale=?,
                    decision_sources_json=? WHERE id=?''', (choice, rationale, _json(refs), round_id))
            else:
                raise ValueError('peer proposals must be revealed before decision')
            project_id = row['project_id']
        return self.get(project_id, round_id)

    def get(self, project_id, round_id, viewer=None):
        with self.store.connect() as db:
            row = db.execute('SELECT * FROM prism_peer_rounds WHERE id=? AND project_id=?',
                             (round_id, project_id)).fetchone()
            if row is None:
                raise ValueError('peer round does not belong to project')
            result = dict(row)
            result['reviewed_tasks'] = json.loads(result.pop('reviewed_tasks_json'))
            sources_json = result.pop('decision_sources_json')
            result['decision_sources'] = json.loads(sources_json) if sources_json is not None else []
            if result['state'] == 'collecting':
                rows = (db.execute('SELECT * FROM prism_peer_entries WHERE round_id=? AND actor=? '
                                   'ORDER BY created_at,id', (round_id, viewer)).fetchall()
                        if viewer is not None else [])
            else:
                rows = db.execute('SELECT * FROM prism_peer_entries WHERE round_id=? '
                                  'ORDER BY created_at,id', (round_id,)).fetchall()
            result['entries'] = [_entry(entry) for entry in rows]
            result['entry_count'] = db.execute('SELECT count(*) FROM prism_peer_entries WHERE round_id=?',
                                               (round_id,)).fetchone()[0]
            return result
