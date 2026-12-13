import concurrent.futures
import json
from pathlib import Path
import tempfile
import unittest
import uuid

from board import Store
from prism_state import CommandLedger, PrincipalStore


class Clock:
    def __init__(self, value=1000.0):
        self.value = value

    def __call__(self):
        return self.value


class PrismStateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'state.sqlite', schema_version=2)
        self.clock = Clock()
        self.principals = PrincipalStore(self.store, self.clock)
        self.ledger = CommandLedger(self.store, self.clock)
        self.projects = [str(uuid.uuid4()), str(uuid.uuid4())]
        with self.store.connect() as db:
            for index, project_id in enumerate(self.projects):
                db.execute(
                    'INSERT INTO prism_projects '
                    '(id,key,workspace,owner_session_id,generation,created_at) VALUES(?,?,?,?,?,?)',
                    (project_id, f'project-{index}', self.tmp.name, f'owner-{index}', 1, self.clock()),
                )

    def tearDown(self):
        self.tmp.cleanup()

    def request(self, project_id=None, *, request_id='request-1', action='task.start', revision=1,
                expected_revision=None,
                params=None):
        return {
            'request_id': request_id,
            'ref': {'product_id': 'prism', 'object_type': 'project',
                    'object_id': project_id or self.projects[0]},
            'action_id': action,
            'params': {} if params is None else params,
            'expected_revision': revision if expected_revision is None else expected_revision,
        }

    def owner(self, project_id=None, *, generation=1, session_id=None, actions=('*',)):
        project_id = project_id or self.projects[0]
        if session_id is None:
            session_id = 'owner-0' if project_id == self.projects[0] else 'owner-1'
        return self.principals.issue('owner', project_id=project_id, generation=generation,
                                     session_id=session_id, allowed_actions=actions)

    def test_authentication_rejects_forged_expired_and_revoked_tokens(self):
        issued = self.owner(actions=('read',))
        self.assertNotIn('token_hash', issued['principal'])
        self.assertNotIn(issued['token'], issued['principal'].values())
        with self.store.connect() as db:
            saved = db.execute('SELECT token_hash FROM prism_principals').fetchone()[0]
        self.assertNotEqual(saved, issued['token'])
        self.assertEqual(self.principals.authenticate(issued['token'])['role'], 'owner')
        with self.assertRaises(ValueError):
            self.principals.authenticate(issued['token'][:-1] + 'x')

        expiring = self.owner(actions=('read',), session_id='owner-0')
        self.clock.value += 900
        with self.assertRaises(ValueError):
            self.principals.authenticate(expiring['token'])

        revocable = self.owner(actions=('read',), session_id='owner-0')
        self.principals.revoke(revocable['principal']['principal_id'])
        with self.assertRaises(ValueError):
            self.principals.authenticate(revocable['token'])

    def test_authority_fences_project_generation_and_worker_review(self):
        owner = self.owner(actions=('task.start',))
        with self.assertRaises(ValueError):
            self.principals.authorize(owner['token'], 'task.start', self.projects[1])
        with self.store.connect() as db:
            db.execute('UPDATE prism_projects SET generation=2,owner_session_id=? WHERE id=?',
                       ('owner-new', self.projects[0]))
        with self.assertRaises(ValueError):
            self.principals.authorize(owner['token'], 'task.start', self.projects[0])

        worker = self.principals.issue('worker', project_id=self.projects[0], generation=2,
                                       allowed_actions=('*',))
        with self.assertRaises(ValueError):
            self.principals.authorize(worker['token'], 'review.decide', self.projects[0])
        with self.assertRaises(ValueError):
            self.principals.authorize(worker['token'], 'handoff.activate', self.projects[0])

        host = self.principals.issue('host', allowed_actions=('*',))
        self.assertEqual(self.principals.authorize(host['token'], 'project.read', self.projects[0])['role'], 'host')
        self.assertEqual(self.principals.authorize(host['token'], 'project.create', self.projects[0])['role'], 'host')
        with self.assertRaises(ValueError):
            self.principals.authorize(host['token'], 'project.rename', self.projects[0])
        with self.assertRaises(ValueError):
            self.principals.authorize(host['token'], 'project.create_and_delete', self.projects[0])

    def test_global_operator_and_host_catalog_actions_do_not_need_project(self):
        operator = self.principals.issue('operator', allowed_actions=('*',))
        self.assertEqual(self.principals.authorize(operator['token'], 'project.create', None)['role'], 'operator')
        self.assertEqual(self.principals.authorize(operator['token'], 'project.attach', None)['role'], 'operator')
        self.assertEqual(self.principals.authorize(operator['token'], 'catalog.read', None)['role'], 'operator')
        with self.assertRaises(ValueError):
            self.principals.authorize(operator['token'], 'handoff.activate', None)
        host = self.principals.issue('host', allowed_actions=('*',))
        self.assertEqual(self.principals.authorize(host['token'], 'project.create', None)['role'], 'host')
        self.assertEqual(self.principals.authorize(host['token'], 'project.attach', None)['role'], 'host')
        self.assertEqual(self.principals.authorize(host['token'], 'catalog.read', None)['role'], 'host')
        owner = self.owner(actions=('*',))
        with self.assertRaises(ValueError):
            self.principals.authorize(owner['token'], 'catalog.read', None)

    def test_future_owner_can_be_issued_but_cannot_authorize_until_generation_active(self):
        candidate = self.owner(generation=2, session_id='owner-new', actions=('handoff.activate',))
        with self.assertRaises(ValueError):
            self.principals.authorize(candidate['token'], 'handoff.activate', self.projects[0])
        with self.store.connect() as db:
            db.execute('UPDATE prism_projects SET generation=2,owner_session_id=? WHERE id=?',
                       ('owner-new', self.projects[0]))
        self.assertEqual(self.principals.authorize(candidate['token'], 'handoff.activate', self.projects[0])['generation'], 2)

    def test_admission_rejects_boolean_revision_and_stale_integer(self):
        owner = self.owner(actions=('task.start',))
        false_revision = self.request(expected_revision=False)
        with self.assertRaises(ValueError):
            self.ledger.admit(owner['token'], false_revision, action='task.start', target_id='task-1')
        stale = self.request(expected_revision=0)
        with self.assertRaises(ValueError):
            self.ledger.admit(owner['token'], stale, action='task.start', target_id='task-1')
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM external_commands').fetchone()[0], 0)

    def test_replay_is_idempotent_even_after_unknown_and_never_restarts(self):
        owner = self.owner(actions=('task.start',))
        request = self.request()
        first = self.ledger.admit(owner['token'], request, action='task.start', target_id='task-1')
        replay = self.ledger.admit(owner['token'], request, action='task.start', target_id='task-1')
        self.assertTrue(first['dispatch_allowed'])
        self.assertFalse(replay['dispatch_allowed'])
        self.assertEqual(replay['id'], first['id'])

        with self.assertRaises(ValueError):
            self.ledger.admit(owner['token'], self.request(params={'different': True}),
                              action='task.start', target_id='task-1')
        self.ledger.mark_unknown(first['id'], 'provider result unavailable')
        replay_unknown = self.ledger.admit(owner['token'], request, action='task.start', target_id='task-1')
        self.assertFalse(replay_unknown['dispatch_allowed'])
        self.assertEqual(replay_unknown['state'], 'unknown')
        with self.assertRaises(ValueError):
            self.ledger.mark_submitted(first['id'], {'runtime': 'codex'})
        with self.assertRaises(ValueError):
            self.ledger.mark_unknown(first['id'], 'again')

    def test_lifecycle_keeps_handle_immutable_and_observation_advances_revision(self):
        owner = self.owner(actions=('task.start',))
        command = self.ledger.admit(owner['token'], self.request(), action='task.start', target_id='task-1')
        handle = {'runtime': 'codex', 'native_session_id': 'thread-1'}
        submitted = self.ledger.mark_submitted(command['id'], handle)
        self.assertEqual(submitted['state'], 'submitted')
        with self.assertRaises(ValueError):
            self.ledger.mark_submitted(command['id'], {'runtime': 'codex', 'native_session_id': 'thread-2'})
        observed = self.ledger.mark_observed(
            command['id'], {'status': 'completed', 'operation_id': 'op-1', 'safe_reason': None})
        self.assertEqual(observed['state'], 'observed')
        self.assertEqual(observed['handle'], handle)
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT revision FROM prism_projects WHERE id=?',
                                        (self.projects[0],)).fetchone()[0], 2)
            events = db.execute(
                'SELECT revision,payload_json FROM prism_project_events ORDER BY seq').fetchall()
        self.assertEqual([row['revision'] for row in events], [1, 1, 2])
        self.assertEqual(json.loads(events[-1]['payload_json'])['state'], 'observed')
        with self.assertRaises(ValueError):
            self.ledger.mark_observed(command['id'], {'status': 'completed'})

    def test_rejected_command_does_not_block_transfer_or_invent_submission(self):
        owner = self.owner(actions=('task.start',))
        command = self.ledger.admit(owner['token'], self.request(), action='task.start', target_id='task-1')
        with self.assertRaises(ValueError):
            self.ledger.complete_local(command['id'], {'status': 'completed'})
        rejected = self.ledger.reject(command['id'], 'route unavailable')
        self.assertEqual(rejected['state'], 'rejected')
        self.assertIsNone(rejected['handle'])
        with self.store.connect() as db:
            self.assertTrue(self.ledger.assert_transfer_safe(db, self.projects[0]))
        self.assertFalse(self.ledger.admit(owner['token'], self.request(), action='task.start', target_id='task-1')['dispatch_allowed'])

    def test_two_raced_admissions_have_one_dispatch(self):
        owner = self.owner(actions=('task.start',))
        request = self.request()

        def admit():
            return self.ledger.admit(owner['token'], request, action='task.start', target_id='task-1')

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: admit(), range(2)))
        self.assertEqual(sum(result['dispatch_allowed'] for result in results), 1)
        self.assertEqual(len({result['id'] for result in results}), 1)
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM external_commands').fetchone()[0], 1)

    def test_unresolved_commands_block_transfer_until_observed(self):
        owner = self.owner(actions=('task.start',))
        command = self.ledger.admit(owner['token'], self.request(), action='task.start', target_id='task-1')
        with self.store.connect() as db:
            with self.assertRaises(ValueError):
                self.ledger.assert_transfer_safe(db, self.projects[0])
            self.assertTrue(self.ledger.assert_transfer_safe(db, self.projects[0], except_command_id=command['id']))
        self.ledger.mark_submitted(command['id'], {'runtime': 'codex'})
        with self.store.connect() as db:
            with self.assertRaises(ValueError):
                self.ledger.assert_transfer_safe(db, self.projects[0])
        self.ledger.mark_unknown(command['id'], 'provider result unknown')
        with self.store.connect() as db:
            with self.assertRaises(ValueError):
                self.ledger.assert_transfer_safe(db, self.projects[0])
        self.ledger.reconcile(command['id'], {'status': 'rejected', 'safe_reason': 'provider declined'})
        with self.store.connect() as db:
            self.assertTrue(self.ledger.assert_transfer_safe(db, self.projects[0]))

    def test_acknowledged_worker_survives_transfer_read_only_but_inflight_unknown_blocks(self):
        owner = self.owner(actions=('task.start',))
        job_id = str(uuid.uuid4())
        task_id = job_id
        attempt_id = str(uuid.uuid4())
        session_ref = str(uuid.uuid4())
        worker = self.principals.issue(
            'worker', project_id=self.projects[0], generation=1, session_id='worker-session',
            allowed_actions=('project.read', 'project.events', 'context.read', 'source.read', 'result.read', 'project.rename'))
        operator = self.principals.issue('operator', allowed_actions=('task.start',))
        with self.store.connect() as db:
            db.execute(
                "INSERT INTO jobs (id,request_key,fingerprint,task,workspace,state,owner,token,version,created_at,updated_at) "
                "VALUES(?,?,?,?,?,'running','worker',NULL,1,?,?)",
                (job_id, 'worker-job', 'hash', 'task', self.tmp.name, 1.0, 1.0),
            )
            db.execute(
                "INSERT INTO prism_tasks (job_id,project_id,stream_id,title,criteria_json,paths_json,dependencies_json,acceptance_hash,repository_id,created_generation) "
                "VALUES(?,?,NULL,'Task','[]','[]','[]','hash',NULL,1)", (task_id, self.projects[0]),
            )
        command = self.ledger.admit(
            owner['token'], self.request(request_id='worker-start', action='task.start', revision=1),
            action='task.start', target_id=task_id,
        )
        handle = {'runtime': 'codex', 'profile': 'fixture', 'workspace': self.tmp.name,
                  'native_session_id': 'thread-worker', 'thread_id': 'thread-worker', 'turn_id': 'turn-worker'}
        self.ledger.mark_submitted(command['id'], handle)
        with self.store.connect() as db:
            db.execute(
                "INSERT INTO native_sessions (id,runtime,profile,native_session_id,account_pool_id,model,effort,workspace,handle_json,active_attempt_id,created_at,updated_at) "
                "VALUES(?,?,?,?,NULL,?,?,?,?,?,?,?)",
                (session_ref, 'codex', 'fixture', 'thread-worker', 'fixture-model', 'low', self.tmp.name,
                 json.dumps(handle), attempt_id, 1.0, 1.0),
            )
            db.execute(
                "INSERT INTO attempts (id,job_id,request_key,request_hash,runtime,route_id,owner_token,native_id,state,created_at,updated_at,session_ref,native_handle_json,command_id,principal_id,generation) "
                "VALUES(?,?,?,?,?,?,?,'thread-worker','running',?,?,?,?,?,?,?)",
                (attempt_id, job_id, 'worker-attempt', 'hash', 'codex', 'route-a', 'legacy-owner',
                 1.0, 1.0, session_ref, json.dumps(handle), command['id'], worker['principal']['principal_id'], 1),
            )
            self.assertTrue(self.ledger.assert_transfer_safe(db, self.projects[0]))
            db.execute("UPDATE prism_projects SET generation=2,owner_session_id='owner-new' WHERE id=?", (self.projects[0],))
        self.assertEqual(self.principals.authorize(worker['token'], 'project.read', self.projects[0])['role'], 'worker')
        with self.assertRaises(ValueError):
            self.principals.authorize(worker['token'], 'project.rename', self.projects[0])
        unknown = self.ledger.admit(
            operator['token'], self.request(request_id='worker-unknown', action='task.start', revision=1),
            action='task.start', target_id='unknown-task',
        )
        self.ledger.mark_unknown(unknown['id'], 'fixture unresolved')
        with self.store.connect() as db:
            with self.assertRaises(ValueError):
                self.ledger.assert_transfer_safe(db, self.projects[0])

    def test_safe_reason_and_result_bounds_are_enforced(self):
        owner = self.owner(actions=('task.start',))
        command = self.ledger.admit(owner['token'], self.request(), action='task.start', target_id='task-1')
        with self.assertRaises(ValueError):
            self.ledger.mark_unknown(command['id'], 'Bearer secret')
        with self.assertRaises(ValueError):
            self.ledger.mark_unknown(command['id'], 'line one\nline two')
        with self.assertRaises(ValueError):
            self.ledger.mark_observed(command['id'], {'status': 'unknown'})


if __name__ == '__main__':
    unittest.main()
