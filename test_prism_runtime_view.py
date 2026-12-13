"""Source-linked runtime cards over one Prism project."""

import json
from pathlib import Path
import tempfile
import time
import unittest
import uuid

from board import Store
from migrations import migrate
from prism_conversation import ConversationStore
from prism_runtime_view import runtime_snapshot


class RuntimeViewTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace = str(Path(temporary.name).resolve())
        database = Path(temporary.name) / 'state.sqlite'
        Store(database, schema_version=2)
        self.projects = [str(uuid.uuid4()), str(uuid.uuid4())]
        self.sources = [str(uuid.uuid4()) for _ in range(3)]
        with Store(database, schema_version=2).connect() as db:
            for index, project in enumerate(self.projects):
                db.execute('''INSERT INTO prism_projects
                    (id,key,workspace,owner_session_id,generation,created_at)
                    VALUES(?,?,?,?,1,1)''',
                    (project, f'project-{index}', self.workspace, f'owner-{index}'))
            for index, source in enumerate(self.sources):
                project = self.projects[0] if index < 2 else self.projects[1]
                db.execute('''INSERT INTO prism_context_sources
                    (id,project_id,kind,location,availability,observed_at)
                    VALUES(?,?,'conversation',?,'available',1)''',
                    (source, project, f'codex://threads/{uuid.uuid4()}'))
        migrate(database, version=3)
        self.store = Store(database, schema_version=3)
        self.conversation = ConversationStore(self.store)
        for index, runtime in enumerate(('codex', 'claude')):
            self.conversation.bind_session(self.projects[0], {
                'runtime': runtime, 'route_id': f'{runtime}-route',
                'profile_scope': f'{runtime}-profile', 'native_session_id': f'{runtime}-session',
                'workspace': self.workspace}, self.sources[index])

    def append(self, project, source, session, turn, kind, author, label, state, at, **extra):
        return self.conversation.append(project, {
            'kind': kind, 'author_kind': author, 'author_display': label,
            'text': f'{label} {state}', 'observed_state': state,
            'native_source_id': source, 'native_item_id': str(uuid.uuid4()),
            'native_session_id': session, 'native_turn_id': turn,
            'created_at': at, **extra})

    def test_separate_sessions_verified_child_span_and_single_tool_marker(self):
        a, b = self.projects
        codex, claude, other = self.sources
        self.append(a, codex, 'codex-session', 'turn-a', 'assistant', 'owner', 'Codex', 'completed', 1)
        self.append(a, codex, 'codex-session', 'turn-b', 'status', 'worker',
                    'UI worker', 'running', 2, native_child_id='child-a')
        self.append(a, codex, 'codex-session', 'turn-c', 'assistant', 'worker',
                    'UI worker', 'completed', 3, native_child_id='child-a')
        self.append(a, codex, 'codex-session', 'turn-c', 'tool', 'owner', 'exec', 'completed', 3.2)
        self.append(a, codex, 'codex-session', 'turn-c', 'tool', 'owner', 'exec',
                    'completed', 3.3, native_child_id='child-a')
        self.append(a, claude, 'claude-session', 'claude-turn', 'assistant', 'owner',
                    'Claude', 'completed', 4)
        self.append(b, other, 'other-session', 'secret-turn', 'assistant', 'owner',
                    'Other project secret', 'completed', 5)

        with self.store.connect() as db:
            result = runtime_snapshot(db, a, 0, 0)
            delta = runtime_snapshot(db, a, result['next_cursor']['message'],
                                     result['next_cursor']['event'])
        cards = {card['runtime']: card for card in result['sessions']}
        self.assertEqual(set(cards), {'codex', 'claude'})
        self.assertEqual(cards['codex']['observed_turn_count'], 3)
        self.assertEqual(cards['claude']['observed_turn_count'], 1)
        self.assertTrue(any(span['evidence'] == 'paired' and span['start_turn'] == 2 and
                            span['end_turn'] == 3 for lane in cards['codex']['lanes']
                            for span in lane['spans']))
        self.assertTrue(any(marker['kind'] == 'tool' for lane in cards['codex']['lanes']
                            for marker in lane['markers']))
        self.assertNotIn('Other project secret', json.dumps(result))
        self.assertNotIn(self.workspace, json.dumps(result))
        self.assertTrue(all(item['project_id'] == a for item in result['observations']))
        self.assertEqual(delta['observations'], [])
        self.assertEqual(len(delta['sessions']), 2)
        worker = next(lane for lane in result['lane_overview'] if lane['kind'] == 'worker')
        with self.store.connect() as db:
            focused = runtime_snapshot(db, a, selected_lane_id=worker['id'])
        self.assertEqual(focused['selected_lane']['id'], worker['id'])
        self.assertEqual(focused['selected_lane']['task_title'], None)
        self.assertTrue(any(event['kind'] == 'tool' for event in focused['selected_lane']['events']))
        self.assertNotIn('Other project secret', json.dumps(focused))

    def test_invalid_cursors_fail_closed(self):
        with self.store.connect() as db:
            for cursor in (-1, True, 10 ** 19):
                with self.subTest(cursor=cursor), self.assertRaises(ValueError):
                    runtime_snapshot(db, self.projects[0], cursor, 0)

    def test_two_hundred_sessions_are_reachable_in_bounded_pages(self):
        for index in range(200):
            self.append(self.projects[0], self.sources[0], f'worker-{index:03}',
                        'turn-1', 'assistant', 'worker', f'Worker {index}',
                        'completed', index + 1, native_child_id=f'child-{index:03}')
        seen = []
        with self.store.connect() as db:
            for offset in range(0, 202, 12):
                page = runtime_snapshot(db, self.projects[0], session_offset=offset)
                self.assertLessEqual(len(page['sessions']), 12)
                self.assertEqual(page['session_offset'], offset)
                seen.extend(card['native_session_id'] for card in page['sessions'])
            for offset in (-1, True, 256):
                with self.subTest(offset=offset), self.assertRaises(ValueError):
                    runtime_snapshot(db, self.projects[0], session_offset=offset)
        self.assertEqual(len(seen), len(set(seen)))
        self.assertTrue({f'worker-{index:03}' for index in range(200)}.issubset(seen))
        self.assertNotIn('other-session', seen)
        with self.store.connect() as db:
            overview = runtime_snapshot(db, self.projects[0])
        exact_workers = [lane for lane in overview['lane_overview'] if lane['kind'] == 'worker']
        self.assertEqual(len(exact_workers), 200)
        self.assertEqual(len({lane['id'] for lane in exact_workers}), 200)
        self.assertLess(len(json.dumps(overview)), 250000, 'the 200-lane map stays compact')
        self.assertTrue(all(lane['state'] != 'accepted' for lane in exact_workers),
                        'a native completed reply is not an independently accepted task')

    def test_same_worker_label_does_not_merge_exact_children(self):
        project, source = self.projects[0], self.sources[0]
        for child in ('child-a', 'child-b'):
            self.append(project, source, 'codex-session', 'turn-a', 'assistant',
                        'worker', 'Reviewer', 'running', 10, native_child_id=child)
        self.append(project, source, 'codex-session', 'turn-a', 'status',
                    'worker', 'Reviewer', 'running', 11)
        with self.store.connect() as db:
            result = runtime_snapshot(db, project)
        matching = [lane for lane in result['lane_overview'] if lane['kind'] == 'worker']
        self.assertEqual(len(matching), 2)
        self.assertNotEqual(matching[0]['id'], matching[1]['id'])
        self.assertEqual(result['unidentified_worker_activity_count'], 1)
        self.append(self.projects[1], self.sources[2], 'foreign-session', 'turn-a',
                    'assistant', 'worker', 'Foreign secret', 'running', 11,
                    native_child_id='child-foreign')
        with self.store.connect() as db:
            foreign_id = runtime_snapshot(db, self.projects[1])['lane_overview'][0]['id']
            isolated = runtime_snapshot(db, project, selected_lane_id=foreign_id)
        self.assertIsNone(isolated['selected_lane'])
        self.assertNotIn('Foreign secret', json.dumps(isolated))

    def test_event_storm_pages_without_skipping(self):
        with self.store.connect() as db:
            db.executemany('''INSERT INTO prism_project_events
                (project_id,object_type,object_id,event_type,principal_id,generation,revision,payload_json,at)
                VALUES(?,'test',?,'test.observed','operator',1,1,'{}',?)''',
                [(self.projects[0], str(uuid.uuid4()), float(index + 1)) for index in range(250)])
            latest = runtime_snapshot(db, self.projects[0])
            first = runtime_snapshot(db, self.projects[0], after_event=50)
            second = runtime_snapshot(db, self.projects[0], after_event=first['next_cursor']['event'])
            empty = runtime_snapshot(db, self.projects[0], after_event=second['next_cursor']['event'])
        self.assertEqual(len(latest['observations']), 100)
        self.assertTrue(latest['has_older'])
        self.assertEqual([len(page['observations']) for page in (first, second, empty)], [100, 100, 0])
        self.assertEqual([page['has_more'] for page in (first, second, empty)], [True, False, False])
        self.assertEqual(len({item['cursor']['event'] for page in (first, second)
                              for item in page['observations']}), 200)

    def test_same_native_text_id_in_two_runtimes_does_not_merge_cards(self):
        shared = 'codex-session'
        new_source = str(uuid.uuid4())
        with self.store.connect() as db:
            db.execute('''INSERT INTO prism_context_sources
                (id,project_id,kind,location,availability,observed_at)
                VALUES(?,?,'conversation',?,'available',1)''',
                (new_source, self.projects[0], f'claude://sessions/{uuid.uuid4()}'))
        self.conversation.bind_session(self.projects[0], {
            'runtime': 'claude', 'route_id': 'claude-second-route',
            'profile_scope': 'claude-second-profile', 'native_session_id': shared,
            'workspace': self.workspace}, new_source)
        self.append(self.projects[0], self.sources[0], shared, 'codex-turn',
                    'assistant', 'owner', 'Codex', 'completed', 1)
        self.append(self.projects[0], new_source, shared, 'claude-turn',
                    'assistant', 'owner', 'Claude', 'completed', 2)
        with self.store.connect() as db:
            result = runtime_snapshot(db, self.projects[0])
        matching = [card for card in result['sessions'] if card['observed_turn_count'] == 1]
        self.assertEqual({card['runtime'] for card in matching}, {'codex', 'claude'})

    def test_two_unbound_sources_for_one_runtime_session_form_one_card(self):
        extra_source = str(uuid.uuid4())
        with self.store.connect() as db:
            db.execute('''INSERT INTO prism_context_sources
                (id,project_id,kind,location,availability,observed_at)
                VALUES(?,?,'conversation',?,'available',1)''',
                (extra_source, self.projects[0], f'codex://threads/{uuid.uuid4()}'))
        self.append(self.projects[0], self.sources[0], 'extra-codex-session', 'first-turn',
                    'assistant', 'owner', 'Codex', 'completed', 1)
        self.append(self.projects[0], extra_source, 'extra-codex-session', 'second-turn',
                    'assistant', 'owner', 'Codex', 'completed', 2)
        with self.store.connect() as db:
            result = runtime_snapshot(db, self.projects[0])
        cards = [card for card in result['sessions'] if card['native_session_id'] == 'extra-codex-session']
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]['observed_turn_count'], 2)

    def test_source_linked_user_messages_define_observed_claude_turns(self):
        project, source = self.projects[0], self.sources[1]
        for index in (1, 2):
            self.append(project, source, 'claude-session', None, 'user', 'user',
                        'User', 'completed', float(index * 2 - 1))
            self.append(project, source, 'claude-session', None, 'assistant', 'owner',
                        'Claude', 'completed', float(index * 2))
        with self.store.connect() as db:
            result = runtime_snapshot(db, project)
        card = next(card for card in result['sessions'] if card['runtime'] == 'claude')
        self.assertEqual(card['observed_turn_count'], 2)
        owner = next(lane for lane in card['lanes'] if lane['kind'] == 'owner')
        self.assertEqual([marker['turn'] for marker in owner['markers']], [1, 1, 2, 2])

    def test_command_bar_requires_observed_start_and_end(self):
        project, source = self.projects[0], self.sources[1]
        command = str(uuid.uuid4())
        with self.store.connect() as db:
            db.execute('''INSERT INTO external_commands
                (id,project_id,request_key,payload_hash,action,principal_id,generation,
                 expected_revision,target_id,state,handle_json,result_json,created_at,updated_at)
                VALUES(?,?,?,?,?,'operator',1,1,?,'observed',?,?,1,4)''',
                (command, project, str(uuid.uuid4()), '0' * 64, 'conversation.send', project,
                 json.dumps({'native_session_id': 'claude-session'}), '{"status":"completed"}'))
            for state, at in (('admitted', 1.0), ('observed', 4.0)):
                db.execute('''INSERT INTO prism_project_events
                    (project_id,object_type,object_id,event_type,principal_id,generation,
                     revision,payload_json,at)
                    VALUES(?,'external_command',?,?,'operator',1,1,'{}',?)''',
                    (project, command, f'external_command.{state}', at))
        self.conversation.append(project, {
            'kind': 'user', 'author_kind': 'user', 'author_display': 'User',
            'text': 'Continue', 'observed_state': 'completed',
            'native_source_id': source, 'native_item_id': 'claude-user',
            'native_session_id': 'claude-session', 'command_id': command, 'created_at': 1.5})
        self.append(project, source, 'claude-session', None, 'assistant', 'owner',
                    'Claude', 'completed', 4)
        with self.store.connect() as db:
            card = next(card for card in runtime_snapshot(db, project)['sessions']
                        if card['runtime'] == 'claude')
        self.assertEqual(card['commands'], [{'id': command, 'label': 'conversation.send',
            'evidence': 'paired', 'start_turn': 1, 'end_turn': 1,
            'started_at': 1.0, 'ended_at': 4.0}])

    def test_native_attempt_without_transcript_still_has_a_runtime_card(self):
        project, job, attempt = self.projects[0], str(uuid.uuid4()), str(uuid.uuid4())
        with self.store.connect() as db:
            db.execute('''INSERT INTO jobs
                (id,request_key,fingerprint,task,workspace,state,version,created_at,updated_at)
                VALUES(?,?,?,'Check package',?,'running',1,1,2)''',
                (job, str(uuid.uuid4()), '0' * 64, self.workspace))
            db.execute('''INSERT INTO prism_tasks
                (job_id,project_id,title,acceptance_hash,created_generation)
                VALUES(?,?,'Check package',?,1)''', (job, project, '0' * 64))
            db.execute('''INSERT INTO attempts
                (id,job_id,request_key,request_hash,runtime,route_id,owner_token,native_id,
                 state,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,'agy-run','running',1,2)''',
                (attempt, job, str(uuid.uuid4()), '0' * 64, 'antigravity', 'agy-route', 'owner'))
            db.execute('UPDATE attempts SET updated_at=? WHERE id=?', (time.time(), attempt))
            result = runtime_snapshot(db, project)
        card = next(card for card in result['sessions'] if card['runtime'] == 'antigravity')
        task_lane = next(lane for lane in result['lane_overview'] if lane['id'] == 'attempt:' + attempt)
        self.assertEqual(task_lane['state'], 'running')
        self.assertEqual(task_lane['state_reason'], 'Нативне джерело дій ще не підключене')
        with self.store.connect() as db:
            db.execute("UPDATE jobs SET state='accepted',updated_at=? WHERE id=?",
                       (time.time(), job))
            accepted = runtime_snapshot(db, project, selected_lane_id='attempt:' + attempt)
        task_lane = next(lane for lane in accepted['lane_overview'] if lane['id'] == 'attempt:' + attempt)
        self.assertEqual(task_lane['state'], 'accepted')
        self.assertEqual(accepted['selected_lane']['task_title'], 'Check package')
        self.assertTrue(any(bucket.get('accepted') for group in accepted['group_activity']
                            for bucket in group['buckets']))
        self.assertEqual(card['state'], 'running')
        self.assertEqual(card['observed_turn_count'], None)
        self.assertEqual(card['attempts'][0]['id'], attempt)
        with self.store.connect() as db:
            db.execute("UPDATE jobs SET state='accepted' WHERE id=?", (job,))
            db.execute("UPDATE attempts SET state='awaiting_review' WHERE id=?", (attempt,))
            accepted = runtime_snapshot(db, project)
        card = next(card for card in accepted['sessions'] if card['runtime'] == 'antigravity')
        self.assertEqual(card['state'], 'accepted')
        self.assertEqual(card['attempts'][0]['state'], 'accepted')
        self.assertEqual(card['attempts'][0]['native_state'], 'awaiting_review')

    def test_task_lane_shows_its_exact_native_tool_source(self):
        project, source = self.projects[0], self.sources[0]
        session, job, attempt = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
        with self.store.connect() as db:
            db.execute('UPDATE prism_context_sources SET location=?,native_handle_json=? WHERE id=?',
                       ('codex://threads/' + session, json.dumps({'route_id': 'wrong-route'}), source))
            db.execute('''INSERT INTO jobs
                (id,request_key,fingerprint,task,workspace,state,version,created_at,updated_at)
                VALUES(?,?,?,'Read fixture',?,'running',1,1,2)''',
                (job, str(uuid.uuid4()), '0' * 64, self.workspace))
            db.execute('''INSERT INTO prism_tasks
                (job_id,project_id,title,acceptance_hash,created_generation)
                VALUES(?,?,'Read fixture',?,1)''', (job, project, '0' * 64))
            db.execute('''INSERT INTO attempts
                (id,job_id,request_key,request_hash,runtime,route_id,owner_token,native_id,
                 state,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,'awaiting_review',1,2)''',
                (attempt, job, str(uuid.uuid4()), '0' * 64, 'codex', 'codex-route',
                 'owner', session))
        self.append(project, source, session, 'turn-1', 'tool', 'owner',
                    'exec', 'completed', 3)
        self.append(self.projects[1], self.sources[2], session, 'turn-foreign',
                    'tool', 'owner', 'Foreign secret', 'completed', 4)
        with self.store.connect() as db:
            mismatched = runtime_snapshot(db, project, selected_lane_id='attempt:' + attempt)
            db.execute('UPDATE prism_context_sources SET native_handle_json=? WHERE id=?',
                       (json.dumps({'route_id': 'codex-route'}), source))
            focused = runtime_snapshot(db, project, selected_lane_id='attempt:' + attempt)
        self.assertEqual(mismatched['selected_lane']['source_ids'], [])
        self.assertEqual(focused['selected_lane']['source_ids'], [source])
        self.assertEqual([event['kind'] for event in focused['selected_lane']['events']], ['tool'])
        self.assertNotIn('Foreign secret', json.dumps(focused))

    def test_worker_lane_survives_later_tool_storm(self):
        project, source = self.projects[0], self.sources[0]
        self.append(project, source, 'codex-session', 'turn-first', 'assistant', 'worker',
                    'Review worker', 'unverified', 1)
        with self.store.connect() as db:
            for index in range(300):
                self.conversation.append(project, {'kind': 'tool', 'author_kind': 'owner',
                    'author_display': 'Codex', 'text': 'exec: completed',
                    'observed_state': 'completed', 'native_source_id': source,
                    'native_item_id': f'tool-{index}', 'native_session_id': 'codex-session',
                    'native_turn_id': 'turn-later', 'created_at': float(index + 2)}, db=db)
            result = runtime_snapshot(db, project)
        card = next(card for card in result['sessions'] if card['runtime'] == 'codex')
        self.assertIn('Review worker', [lane['label'] for lane in card['lanes']])

    def test_terminal_child_without_turn_keeps_both_observations(self):
        project, source = self.projects[0], self.sources[0]
        self.append(project, source, 'codex-session', 'turn-1', 'status', 'worker',
                    'Review worker', 'running', 1, native_child_id='child-1')
        self.append(project, source, 'codex-session', None, 'assistant', 'worker',
                    'Review worker', 'completed', 2, native_child_id='child-1')
        with self.store.connect() as db:
            card = next(card for card in runtime_snapshot(db, project)['sessions']
                        if card['runtime'] == 'codex')
        worker = next(lane for lane in card['lanes'] if lane['kind'] == 'worker')
        self.assertEqual(worker['state'], 'completed')
        self.assertEqual(worker['spans'], [{'evidence': 'terminal_unplaced',
            'start_turn': 1, 'end_turn': None, 'started_at': 1.0,
            'ended_at': 2.0, 'source_id': source}])

    def test_many_workers_keep_inline_cards_bounded(self):
        project, source = self.projects[0], self.sources[0]
        with self.store.connect() as db:
            for worker in range(30):
                for update in range(10):
                    self.conversation.append(project, {'kind': 'assistant',
                        'author_kind': 'worker', 'author_display': f'worker-{worker}',
                        'text': 'Observed work ' + 'x' * 250,
                        'observed_state': 'unverified', 'native_source_id': source,
                        'native_item_id': f'worker-{worker}-{update}',
                        'native_session_id': 'codex-session',
                        'native_turn_id': f'turn-{update}',
                        'native_child_id': f'child-{worker}',
                        'created_at': float(worker * 10 + update + 1)}, db=db)
            result = runtime_snapshot(db, project)
        card = next(card for card in result['sessions'] if card['runtime'] == 'codex')
        self.assertEqual(sum(lane['kind'] == 'worker' for lane in card['lanes']), 30)
        self.assertLess(len(json.dumps(result['sessions']).encode()), 64 * 1024)


if __name__ == '__main__':
    unittest.main()
