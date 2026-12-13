"""Source-linked native token totals; account quotas remain separate."""

from __future__ import annotations

import math
import time
from typing import Mapping

from prism_contract import project_id as checked_project_id


MAX_TOKENS = 2**53 - 1
COUNTS = ('input_tokens', 'output_tokens', 'cached_input_tokens',
          'cache_write_input_tokens')


class UsageStore:
    def __init__(self, store):
        self.store = store

    def upsert(self, project_id, source_id, item, *, db=None):
        if db is None:
            with self.store.connect() as connection:
                return self.upsert(project_id, source_id, item, db=connection)
        checked_project_id(project_id)
        checked_project_id(source_id)
        if not isinstance(item, Mapping) or item.get('kind') != 'usage':
            raise ValueError('native usage observation required')
        source = db.execute('SELECT project_id,location FROM prism_context_sources WHERE id=?',
                            (source_id,)).fetchone()
        if source is None or source['project_id'] != project_id:
            raise ValueError('usage source does not belong to project')
        provider = item.get('provider')
        session = item.get('native_session_id')
        scope = item.get('scope_key')
        offset = item.get('native_offset')
        at = item.get('created_at', time.time())
        if (provider not in {'codex', 'claude'} or type(session) is not str or
                not 1 <= len(session) <= 256 or '\0' in session or
                type(scope) is not str or not 1 <= len(scope) <= 300 or
                not scope.startswith(('turn:', 'message:')) or '\0' in scope or
                type(offset) is not int or offset < 0 or
                type(at) not in (float, int) or not math.isfinite(at) or at <= 0):
            raise ValueError('invalid native usage identity')
        if not str(source['location']).startswith(provider + '://'):
            raise ValueError('usage provider does not match native source')
        counts = {key: item.get(key, 0) for key in COUNTS}
        if any(type(value) is not int or not 0 <= value <= MAX_TOKENS
               for value in counts.values()):
            raise ValueError('invalid native usage count')
        old = db.execute('''SELECT * FROM prism_native_usage WHERE project_id=?
            AND native_source_id=? AND native_session_id=? AND scope_key=?''',
            (project_id, source_id, session, scope)).fetchone()
        if old is not None:
            if old['provider'] != provider:
                raise ValueError('native usage provider changed')
            if offset < old['source_offset']:
                return False
            if offset == old['source_offset']:
                if any(counts[key] != old[key] for key in COUNTS):
                    raise ValueError('native usage changed at one source offset')
                return False
            if any(counts[key] < old[key] for key in COUNTS):
                raise ValueError('native cumulative usage decreased')
            db.execute('''UPDATE prism_native_usage SET source_offset=?,input_tokens=?,
                output_tokens=?,cached_input_tokens=?,cache_write_input_tokens=?,
                observed_at=? WHERE project_id=? AND native_source_id=?
                AND native_session_id=? AND scope_key=?''',
                (offset, *(counts[key] for key in COUNTS), float(at),
                 project_id, source_id, session, scope))
            return True
        db.execute('''INSERT INTO prism_native_usage
            (project_id,native_source_id,native_session_id,scope_key,provider,
             source_offset,input_tokens,output_tokens,cached_input_tokens,
             cache_write_input_tokens,observed_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?)''',
            (project_id, source_id, session, scope, provider, offset,
             *(counts[key] for key in COUNTS), float(at)))
        return True

    def totals(self, project_id, native_session_id, *, db=None):
        if db is None:
            with self.store.connect() as connection:
                return self.totals(project_id, native_session_id, db=connection)
        checked_project_id(project_id)
        if type(native_session_id) is not str or not native_session_id:
            raise ValueError('native session required')
        rows = db.execute('''SELECT * FROM prism_native_usage WHERE project_id=?
            AND native_session_id=? ORDER BY input_tokens+output_tokens DESC,
            observed_at DESC,source_offset DESC''',
            (project_id, native_session_id)).fetchall()
        if not rows:
            return None
        exact = {}
        for row in rows:
            exact.setdefault((row['provider'], row['scope_key']), row)
        providers = {row['provider'] for row in exact.values()}
        if len(providers) != 1:
            return None
        return {'scope': 'native_session', 'provider': providers.pop(),
                **{key: sum(row[key] for row in exact.values()) for key in COUNTS},
                'records': len(exact),
                'source_ids': sorted({row['native_source_id'] for row in exact.values()}),
                'observed_at': max(row['observed_at'] for row in exact.values())}

    def backfill_source(self, project_id, source_id, native_sources, *,
                        max_bytes=8 * 1024 * 1024):
        """Import historical usage only after verifying the committed source prefix."""
        checked_project_id(project_id)
        checked_project_id(source_id)
        if type(max_bytes) is not int or not 1 <= max_bytes <= 8 * 1024 * 1024:
            raise ValueError('invalid backfill page size')
        with self.store.connect() as db:
            source = db.execute('''SELECT * FROM prism_context_sources
                WHERE id=? AND project_id=? AND kind='conversation' ''',
                (source_id, project_id)).fetchone()
            committed = db.execute('''SELECT * FROM prism_native_cursors
                WHERE source_id=? AND project_id=? AND state='current' ''',
                (source_id, project_id)).fetchone()
            binding = db.execute('SELECT * FROM prism_session_bindings WHERE source_id=?',
                                 (source_id,)).fetchone()
        if source is None or committed is None:
            raise ValueError('current attached native source required')
        target = committed['committed_byte_offset']
        if target == 0:
            return {'usage': 0, 'children': 0}
        source = dict(source)
        binding = dict(binding) if binding is not None else None
        cursor = 0
        position = 0
        items = []
        child_links = []
        while position < target:
            page = native_sources.inspect_append(
                source, cursor, min(max_bytes, target - position), binding=binding)
            if page.get('state') != 'current':
                raise ValueError('native source changed during usage backfill')
            new = page.get('next_cursor')
            identity = page.get('source_identity')
            if (type(new) is not int or not position < new <= target or
                    not isinstance(identity, dict) or
                    identity.get('device') != committed['source_device'] or
                    identity.get('inode') != committed['source_inode'] or
                    type(identity.get('committed_prefix_sha256')) is not str):
                raise ValueError('usage backfill source identity changed')
            items.extend(item for item in page.get('items', [])
                         if item.get('kind') == 'usage')
            child_links.extend(item for item in page.get('items', [])
                               if item.get('author_kind') == 'worker' and
                               item.get('native_child_id') and item.get('native_item_id'))
            position = new
            cursor = {'committed_byte_offset': new,
                      'source_device': identity['device'],
                      'source_inode': identity['inode'],
                      'committed_prefix_sha256': identity['committed_prefix_sha256']}
        if cursor['committed_prefix_sha256'] != committed['committed_prefix_sha256']:
            raise ValueError('usage backfill committed prefix changed')
        changed = 0
        linked = 0
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            for item in items:
                changed += self.upsert(project_id, source_id, item, db=db)
            for item in child_links:
                linked += db.execute('''UPDATE prism_messages SET native_child_id=?
                    WHERE project_id=? AND native_source_id=? AND native_item_id=?
                    AND author_kind='worker' AND native_child_id IS NULL''',
                    (item['native_child_id'], project_id, source_id,
                     item['native_item_id'])).rowcount
                old = db.execute('''SELECT native_child_id FROM prism_messages
                    WHERE project_id=? AND native_source_id=? AND native_item_id=?''',
                    (project_id, source_id, item['native_item_id'])).fetchone()
                if old is not None and old['native_child_id'] != item['native_child_id']:
                    raise ValueError('native child identity changed during backfill')
        return {'usage': changed, 'children': linked}
