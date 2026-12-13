import json
from pathlib import Path
import subprocess
import tempfile
import unittest
import uuid

from board import Store
from handoff import ProjectHandoffs
from prism_state import CommandLedger, PrincipalStore
from prism_controller import PrismController
from prism_delivery_actions import PrismDeliveryActions
import test_github_lifecycle


class DeliveryActionTests(unittest.TestCase):
    def test_actual_worktree_and_fingerprint_bound_review(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            setup = test_github_lifecycle.GitHubLifecycleTests()
            workspace = setup._repo(root)
            store = Store(root / 'state.sqlite', schema_version=2)
            handoffs = ProjectHandoffs(store)
            project = handoffs.register('delivery', str(workspace), 'owner')
            operator = PrincipalStore(store).issue('operator', allowed_actions=['*'])
            helper = PrismDeliveryActions(store, root, 'review-secret-' * 4)

            def execute(action, params, target):
                with store.connect() as db:
                    revision = db.execute('SELECT revision FROM prism_projects WHERE id=?', (project['id'],)).fetchone()[0]
                request = {'request_id': str(uuid.uuid4()), 'ref': {'product_id': 'prism', 'object_type': 'project',
                           'object_id': project['id']}, 'action_id': action, 'params': params, 'expected_revision': revision}
                command = CommandLedger(store).admit(operator['token'], request, action=action, target_id=target)
                return helper.execute(action, params, command, operator['token'])

            binding = execute('repository.bind', {'workspace': str(workspace)}, project['id'])['delivery']
            task_id = setup._task(store, handoffs, project, workspace, binding['repository_id'], 'task')
            worktree = execute('github.worktree', {'task_id': task_id, 'repository_id': binding['repository_id']},
                               binding['repository_id'])['delivery']['local']['worktree']
            self.assertNotEqual(worktree, str(workspace))
            # Fixture native completion; this test verifies local review, not a live provider.
            with store.connect() as db:
                db.execute("UPDATE jobs SET workspace=?,state='awaiting_review' WHERE id=?", (worktree, task_id))
                columns = {r[1] for r in db.execute('PRAGMA table_info(attempts)')}
                self.assertIn('native_handle_json', columns)
                db.execute("INSERT INTO attempts(id,job_id,request_key,request_hash,runtime,route_id,state,owner_token,created_at,updated_at,native_handle_json) "
                           "VALUES(?,?,?,?,?,?,?,?,?,?,?)", (str(uuid.uuid4()), task_id, 'fixture-attempt', 'fixture-hash',
                           'codex', 'fixture-route', 'awaiting_review', 'fixture-token', 1, 1,
                           json.dumps({'thread_id': 'fixture-thread'})))
            capture = execute('review.request', {'task_id': task_id}, task_id)['review']
            self.assertFalse(capture['automatic_acceptance'])
            self.assertTrue(all(c['passed'] for c in capture['checks']))
            self.assertTrue(any(c['name'] == 'prism.git-state' for c in capture['checks']))
            # Even a new untracked file invalidates the exact captured worktree.
            (Path(worktree) / 'later.txt').write_text('not reviewed')
            with self.assertRaisesRegex(ValueError, 'fingerprint'):
                execute('review.decide', {'task_id': task_id, 'fingerprint': capture['fingerprint'], 'decision': 'accepted'}, task_id)
            (Path(worktree) / 'later.txt').unlink()
            verdict = execute('review.decide', {'task_id': task_id, 'fingerprint': capture['fingerprint'], 'decision': 'accepted'}, task_id)
            self.assertEqual(verdict['delivery']['decision'], 'accepted')
            self.assertTrue(helper.reviews.review_status(task_id)['valid'])
            subprocess.run(['git', '-C', worktree, '-c', 'user.name=test', '-c', 'user.email=test@example.test',
                            'commit', '--allow-empty', '-qm', 'new head'], check=True)
            self.assertFalse(helper.reviews.review_status(task_id)['valid'])

    def test_fabricated_admission_cannot_create_binding(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            store = Store(root / 'state.sqlite', schema_version=2)
            helper = PrismDeliveryActions(store, root, 'review-secret-' * 4)
            with self.assertRaises(ValueError):
                helper.execute('repository.bind', {'workspace': str(root)}, {'id': str(uuid.uuid4())}, 'fabricated')

    def test_typed_github_actions_route_exact_binding_targets(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            setup = test_github_lifecycle.GitHubLifecycleTests()
            workspace = setup._repo(root)
            store = Store(root / 'state.sqlite', schema_version=2)
            handoffs = ProjectHandoffs(store)
            project = handoffs.register('delivery', str(workspace), 'owner')
            lifecycle = test_github_lifecycle.GitHubLifecycle(store)
            repository = lifecycle.bind(project['id'], workspace)
            task_id = setup._task(store, handoffs, project, workspace, repository['repository_id'], 'task')
            prepared = lifecycle.prepare_worktree(project['id'], task_id, repository['repository_id'])
            calls = []

            class FakeLifecycle:
                def commit_task(self, binding_id, message, policy):
                    calls.append(('commit', binding_id, message, policy))
                    return {'status': 'completed', 'kind': 'commit'}

                def merge(self, binding_id, policy):
                    calls.append(('merge', binding_id, policy))
                    return {'status': 'completed', 'kind': 'merge'}

                def release(self, binding_id, tag, title, notes, policy):
                    calls.append(('release', binding_id, tag, title, notes, policy))
                    return {'status': 'completed', 'kind': 'release'}

                def initialize_repository(self, project_id, workspace, selected_paths, policy):
                    calls.append(('initialize', project_id, workspace, selected_paths, policy))
                    return {'status': 'completed', 'kind': 'initialize'}

            operator = PrincipalStore(store).issue('operator', allowed_actions=['*'])
            helper = PrismDeliveryActions(store, root, 'review-secret-' * 4, lifecycle=FakeLifecycle())

            def execute(action, params, target, key):
                request = {'request_id': key,
                           'ref': {'product_id': 'prism', 'object_type': 'project', 'object_id': project['id']},
                           'action_id': action, 'params': params, 'expected_revision': 1}
                command = CommandLedger(store).admit(operator['token'], request, action=action, target_id=target)
                return helper.execute(action, params, command, operator['token'])

            binding_id = prepared['binding_id']
            execute('github.commit', {'task_id': task_id, 'repository_id': repository['repository_id'], 'message': 'Commit'}, binding_id, 'commit')
            execute('github.merge', {'task_id': task_id, 'repository_id': repository['repository_id'], 'review_fingerprint': 'a' * 64}, binding_id, 'merge')
            execute('github.release', {'task_id': task_id, 'repository_id': repository['repository_id'], 'tag': 'v0.0.1', 'title': 'Release', 'notes': 'Notes'}, binding_id, 'release')
            execute('github.initialize', {'selected_paths': []}, project['id'], 'initialize')
            self.assertEqual([call[0] for call in calls], ['commit', 'merge', 'release', 'initialize'])
            self.assertTrue(all(call[1] == binding_id for call in calls[:3]))
            self.assertEqual(calls[3][1], project['id'])
            self.assertEqual(calls[1][2]['command_admission']['command_id'], calls[1][2]['command_id'])

    def test_controller_completes_typed_git_effect_without_legacy_complete_effect(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            setup = test_github_lifecycle.GitHubLifecycleTests()
            workspace = setup._repo(root)
            store = Store(root / 'state.sqlite', schema_version=2)
            handoffs = ProjectHandoffs(store)
            project = handoffs.register('delivery', str(workspace), 'owner')
            lifecycle = test_github_lifecycle.GitHubLifecycle(store)
            repository = lifecycle.bind(project['id'], workspace)
            task_id = setup._task(store, handoffs, project, workspace, repository['repository_id'], 'task')
            prepared = lifecycle.prepare_worktree(project['id'], task_id, repository['repository_id'])

            class FakeLifecycle:
                def commit_task(self, binding_id, message, policy):
                    return {'status': 'completed', 'binding_id': binding_id, 'commit': 'a' * 40}

            helper = PrismDeliveryActions(store, root, 'review-secret-' * 4, lifecycle=FakeLifecycle())
            controller = PrismController(store, state_dir=root / 'controller', delivery_helper=helper)
            operator = PrincipalStore(store).issue('operator', allowed_actions=['*'])
            snapshot = controller.project_snapshot(project['id'], operator['token'])
            request = {
                'request_id': 'typed-git-controller',
                'ref': {'product_id': 'prism', 'object_type': 'project', 'object_id': project['id']},
                'action_id': 'github.commit',
                'params': {'task_id': task_id, 'repository_id': repository['repository_id'], 'message': 'Commit'},
                'expected_revision': snapshot['revision'],
            }
            result = controller.submit_action(request, operator['token'])
            self.assertEqual(result['status'], 'completed')
            observed = controller.result(result['operation_id'], operator['token'])
            self.assertEqual(observed['state'], 'observed')
            self.assertEqual(observed['result']['delivery']['commit'], 'a' * 40)
            actions = {item['action_id']: item for item in controller.project_snapshot(project['id'], operator['token'])['actions']}
            self.assertTrue(actions['github.commit']['available'])
            self.assertFalse(actions['github.draft']['available'])
            self.assertFalse(actions['github.merge']['available'])
            self.assertFalse(actions['github.release']['available'])
            helper.policy.update({'allow_github_writes': True, 'allow_merge': True, 'allow_release': True})
            actions = {item['action_id']: item for item in controller.project_snapshot(project['id'], operator['token'])['actions']}
            self.assertTrue(actions['github.draft']['available'])
            self.assertTrue(actions['github.merge']['available'])
            self.assertTrue(actions['github.release']['available'])

    def test_controller_marks_post_push_failure_unknown_and_replay_does_not_push_again(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            setup = test_github_lifecycle.GitHubLifecycleTests()
            workspace = setup._repo(root)
            subprocess.run(['git', '-C', str(workspace), 'remote', 'add', 'origin', 'git@github.com:example/repo.git'], check=True)
            calls = []

            def runner(argv, **kwargs):
                if argv and argv[0] == 'git' and 'push' in argv:
                    calls.append(list(argv))
                    return subprocess.CompletedProcess(argv, 0, 'pushed\n', '')
                if argv[:3] == ['gh', 'pr', 'create']:
                    calls.append(list(argv))
                    return subprocess.CompletedProcess(argv, 1, '', 'simulated failure')
                return subprocess.run(argv, **kwargs)

            store = Store(root / 'state.sqlite', schema_version=2)
            handoffs = ProjectHandoffs(store)
            project = handoffs.register('delivery', str(workspace), 'owner')
            lifecycle = test_github_lifecycle.GitHubLifecycle(store, runner=runner)
            repository = lifecycle.bind(project['id'], workspace)
            task_id = setup._task(store, handoffs, project, workspace, repository['repository_id'], 'task')
            prepared = lifecycle.prepare_worktree(project['id'], task_id, repository['repository_id'])
            helper = PrismDeliveryActions(
                store, root, 'review-secret-' * 4,
                policy={'allowed_repositories': ['example/repo'], 'allow_github_writes': True},
                lifecycle=lifecycle,
            )
            controller = PrismController(store, state_dir=root / 'controller', delivery_helper=helper)
            owner = PrincipalStore(store).issue(
                'owner', project_id=project['id'], generation=project['generation'], session_id='owner',
                allowed_actions=('project.read', 'github.draft'),
            )
            snapshot = controller.project_snapshot(project['id'], owner['token'])
            request = {
                'request_id': 'post-push-replay',
                'ref': {'product_id': 'prism', 'object_type': 'project', 'object_id': project['id']},
                'action_id': 'github.draft',
                'params': {'task_id': task_id, 'repository_id': repository['repository_id']},
                'expected_revision': snapshot['revision'],
            }
            first = controller.submit_action(request, owner['token'])
            self.assertEqual(first['status'], 'unknown')
            second = controller.submit_action(request, owner['token'])
            self.assertEqual(second['status'], 'unknown')
            self.assertEqual(sum(1 for call in calls if call and call[0] == 'git' and 'push' in call), 1)


if __name__ == '__main__':
    unittest.main()
