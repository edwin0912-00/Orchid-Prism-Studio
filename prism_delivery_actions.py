"""Authenticated Prism delivery actions over the existing Git and review stores."""
import hashlib
import json
from pathlib import Path
import subprocess
import time
import uuid

from github_lifecycle import GitHubLifecycle, GitHubLifecycleError
from dispatcher import DispatchRejected
from prism_state import CommandLedger, PrincipalStore
from review import Reviews, _hash_file_bounded
from updater import _atomic_json


class PrismDeliveryActions:
    def __init__(self, store, state_dir, reviewer_secret, policy=None, lifecycle=None):
        self.store = store
        self.root = Path(state_dir)
        self.secret = reviewer_secret
        self.policy = policy or {}
        self.github = lifecycle or GitHubLifecycle(store)
        self.reviews = Reviews(store, reviewer_secret)

    def _task(self, project_id, task_id):
        with self.store.connect() as db:
            row = db.execute('SELECT t.*,j.workspace,j.state,j.version,j.task FROM prism_tasks t '
                             'JOIN jobs j ON j.id=t.job_id WHERE t.project_id=? AND t.job_id=?',
                             (project_id, task_id)).fetchone()
        if row is None:
            raise DispatchRejected('task does not belong to project')
        return dict(row)

    def _binding(self, project_id, repository_id, task_id=None):
        with self.store.connect() as db:
            row = db.execute('SELECT id FROM prism_github_bindings WHERE project_id=? AND repository_id=? '
                             'AND job_id IS ?', (project_id, repository_id, task_id)).fetchone()
        if row is None:
            raise DispatchRejected('prepare the repository/task binding first')
        return row['id']

    def _check(self, workspace, name, argv):
        if not isinstance(argv, list) or not argv or not all(isinstance(a, str) and a and '\0' not in a for a in argv):
            raise DispatchRejected('review check requires an operator-configured argv')
        # No caller-supplied shell. Check commands come from the private service policy.
        result = subprocess.run(argv, cwd=workspace, capture_output=True, timeout=120, check=False)
        digest = hashlib.sha256(result.stdout + b'\0' + result.stderr).hexdigest()
        return {'name': name, 'passed': result.returncode == 0, 'evidence': 'sha256:' + digest}

    def _review_path(self, fingerprint):
        if not isinstance(fingerprint, str) or len(fingerprint) != 64 or any(c not in '0123456789abcdef' for c in fingerprint):
            raise DispatchRejected('invalid review fingerprint')
        return self.root / 'review-captures' / (fingerprint + '.json')

    def _native_terminal(self, project_id, task):
        with self.store.connect() as db:
            attempt = db.execute(
                'SELECT id,state,native_handle_json,command_id,principal_id,route_id,created_at,updated_at FROM attempts WHERE job_id=? '
                'ORDER BY created_at DESC,id DESC LIMIT 1', (task['job_id'],)
            ).fetchone()
            if not attempt or attempt['state'] != 'awaiting_review' or not attempt['native_handle_json']:
                raise ValueError('verified terminal native result is required')
            if not attempt['command_id']:
                raise ValueError('native result command identity is missing')
            command = db.execute('SELECT * FROM external_commands WHERE id=?', (attempt['command_id'],)).fetchone()
        if command is None or command['project_id'] != project_id or command['action'] not in {'task.start', 'task.resume'}:
            raise ValueError('native result command does not match the project attempt')
        if command['state'] not in {'observed', 'reconciled'}:
            raise ValueError('native result command is not terminal')
        try:
            result = json.loads(command['result_json'] or '{}')
        except (TypeError, ValueError, json.JSONDecodeError) as error:
            raise ValueError('native result receipt is invalid') from error
        if not isinstance(result, dict) or result.get('status') not in {'completed', 'accepted'}:
            raise ValueError('native result receipt is not successful')
        output = result.get('result', result.get('output'))
        if output is None:
            raise ValueError('native result output is missing')
        encoded = json.dumps(output, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
        result_hash = hashlib.sha256(encoded).hexdigest()
        criteria = json.loads(task['criteria_json'] or '[]')
        manifest = {'command_id': command['id'], 'attempt_id': attempt['id'], 'result_hash': result_hash}
        return {'attempt': dict(attempt), 'command': dict(command), 'output': output,
                'criteria': criteria, 'manifest': manifest, 'result_hash': result_hash}

    def _assert_independent_reviewer(self, project_id, task_id, principal, attempt_id=None):
        with self.store.connect() as db:
            if attempt_id:
                attempt = db.execute(
                    'SELECT principal_id,command_id FROM attempts WHERE id=? AND job_id=?',
                    (attempt_id, task_id),
                ).fetchone()
            else:
                attempt = db.execute(
                    'SELECT principal_id,command_id FROM attempts WHERE job_id=? ORDER BY created_at DESC,id DESC LIMIT 1',
                    (task_id,),
                ).fetchone()
            if attempt is None:
                raise DispatchRejected('verified terminal attempt is required before review')
            executor_id = attempt['principal_id']
            if executor_id is None and attempt['command_id']:
                command = db.execute('SELECT principal_id,project_id FROM external_commands WHERE id=?',
                                     (attempt['command_id'],)).fetchone()
                if command is not None and command['project_id'] == project_id:
                    executor_id = command['principal_id']
        if executor_id and executor_id == principal['principal_id']:
            raise DispatchRejected('executor cannot independently review its own output')

    @staticmethod
    def _lifecycle_call(call):
        try:
            return call()
        except GitHubLifecycleError as error:
            if error.phase == "post_effect":
                raise
            raise DispatchRejected(str(error)) from error

    def _record_review_evidence(self, project_id, task_id, attempt, value, *, layer):
        from worker_evidence import WorkerEvidence
        handle = {}
        try:
            handle = json.loads(attempt.get('native_handle_json') or '{}')
        except (TypeError, ValueError, json.JSONDecodeError):
            handle = {}
        WorkerEvidence(self.store).record({
            'id': value['id'], 'project_id': project_id, 'job_id': task_id,
            'source_url': 'prism://project/' + project_id + '/review/' + value['id'],
            'source_hash': value['fingerprint'], 'route_id': attempt.get('route_id'),
            'model': handle.get('observed_model'), 'effort': handle.get('effort'),
            'local': True, 'independent': True, 'evidence_layer': layer,
            'accepted_count': int(value.get('decision') == 'accepted'),
            'failed_count': int(value.get('decision') == 'rejected'),
            'total_time': max(0, (attempt.get('updated_at') or 0) - (attempt.get('created_at') or 0)),
            'total_cost': None, 'reviewer_effort': None, 'observed_at': time.time()})

    def _capture_native(self, project_id, task, principal):
        native = self._native_terminal(project_id, task)
        checks = [{'name': 'native terminal result', 'passed': True,
                   'evidence': 'sha256:' + native['result_hash']}]
        receipt = self.reviews.capture_native(
            task['job_id'], self.secret, task['version'], native['manifest'], checks,
            output=native['output'], criteria=native['criteria'],
        )
        receipt.update({'project_id': project_id, 'actor_id': principal['principal_id'],
                        'attempt_id': native['attempt']['id'], 'criteria': native['criteria'],
                        'output': native['output'], 'automatic_acceptance': False,
                        'native': True})
        return {'status': 'completed', 'task_id': task['job_id'], 'review': receipt}

    def _capture(self, project_id, task, principal):
        if task['state'] != 'awaiting_review':
            raise DispatchRejected('native task result must be awaiting independent review')
        try:
            paths = json.loads(task['paths_json'] or '[]')
        except (TypeError, ValueError, json.JSONDecodeError) as error:
            raise ValueError('task paths are invalid') from error
        if not paths:
            try:
                return self._capture_native(project_id, task, principal)
            except ValueError as native_error:
                # A Git worktree with no declared owned paths still uses the
                # existing full-worktree reviewer.  A non-Git workspace must
                # provide the persisted native terminal receipt instead.
                probe = subprocess.run(
                    ['git', '-C', task['workspace'], 'rev-parse', '--is-inside-work-tree'],
                    capture_output=True, text=True, timeout=10, check=False,
                )
                if probe.returncode != 0 or (probe.stdout or '').strip().lower() != 'true':
                    raise DispatchRejected(str(native_error)) from native_error
        with self.store.connect() as db:
            attempt = db.execute('SELECT id,state,native_handle_json FROM attempts WHERE job_id=? '
                                 'ORDER BY created_at DESC,id DESC LIMIT 1', (task['job_id'],)).fetchone()
        if not attempt or attempt['state'] != 'awaiting_review' or not attempt['native_handle_json']:
            raise DispatchRejected('verified terminal native result is required')
        workspace = task['workspace']
        inspection = self.github.inspect(workspace)
        if inspection['local']['state'] in {'non_git', 'unknown'}:
            raise DispatchRejected('review requires an isolated Git worktree')
        tracked = subprocess.run(['git', 'ls-files', '-z', '--cached', '--others', '--exclude-standard'],
                                 cwd=workspace, capture_output=True, check=True).stdout
        # Review the full worktree, including new files. Deleted tracked files are
        # bound by Reviews' Git state check; symlink/hardlink files fail closed.
        paths = sorted({p.decode('utf-8') for p in tracked.split(b'\0') if p and (Path(workspace) / p.decode('utf-8')).exists()})
        if len(paths) > 20000:
            raise DispatchRejected('review exceeds file bound')
        checks = [self._check(workspace, 'git diff --check', ['git', 'diff', '--check', 'HEAD'])]
        for index, check in enumerate(self.policy.get('review_checks', [])):
            checks.append(self._check(workspace, 'configured check ' + str(index + 1), check))
        try:
            receipt = self.reviews.capture(task['job_id'], self.secret, task['version'], paths, checks)
        except ValueError as error:
            raise DispatchRejected(str(error)) from error
        receipt.update({'project_id': project_id, 'actor_id': principal['principal_id'],
                        'attempt_id': attempt['id'], 'paths': paths,
                        'criteria': json.loads(task['criteria_json']), 'automatic_acceptance': False})
        path = self._review_path(receipt['fingerprint'])
        _atomic_json(path, receipt)
        digest = _hash_file_bounded(path)
        with self.store.connect() as db:
            db.execute('INSERT OR IGNORE INTO prism_artifacts '
                       '(id,project_id,job_id,path,sha256,owner_id,retention,created_at) VALUES(?,?,?,?,?,?,?,?)',
                       (str(uuid.uuid4()), project_id, task['job_id'], str(path), digest,
                        principal['principal_id'], 'evidence', time.time()))
        return {'status': 'completed', 'task_id': task['job_id'], 'review': receipt}

    def execute(self, action, params, command, actor):
        current = CommandLedger(self.store).get(command['id'])
        project_id = current['project_id']
        principal = PrincipalStore(self.store).authorize(actor, action, project_id)
        with self.store.connect() as db:
            project = db.execute('SELECT * FROM prism_projects WHERE id=?', (project_id,)).fetchone()
        if (current['state'] != 'admitted' or current['action'] != action or
                current['principal_id'] != principal['principal_id'] or
                current['generation'] != project['generation'] or current['expected_revision'] != project['revision']):
            raise DispatchRejected('current persisted command admission required')
        if principal['role'] not in {'owner', 'operator', 'reviewer'}:
            raise PermissionError('delivery requires owner, operator or reviewer authority')
        if principal['role'] == 'reviewer' and not action.startswith('review.'):
            raise PermissionError('reviewer cannot mutate project delivery')
        if action == 'repository.bind':
            value = self.github.bind(project_id, params['workspace'])
        elif action == 'github.sync':
            value = self.github.sync(self._binding(project_id, params['repository_id']))
        elif action == 'github.worktree':
            task = self._task(project_id, params['task_id'])
            if task['state'] != 'queued' or task['repository_id'] not in {None, params['repository_id']}:
                raise DispatchRejected('only a queued task can bind its repository/worktree')
            self._binding(project_id, params['repository_id'])
            with self.store.connect() as db:
                db.execute('UPDATE prism_tasks SET repository_id=? WHERE job_id=? AND project_id=?',
                           (params['repository_id'], task['job_id'], project_id))
            value = self.github.prepare_worktree(project_id, task['job_id'], params['repository_id'])
        elif action == 'github.draft':
            task = self._task(project_id, params['task_id'])
            binding = self._binding(project_id, params['repository_id'], task['job_id'])
            if current['target_id'] != binding:
                raise DispatchRejected('draft admission must target the exact task binding')
            value = self._lifecycle_call(lambda: self.github.create_draft(
                binding, task['title'], task['task'],
                {**self.policy, 'command_id': current['id'], 'action': action, 'target_id': binding,
                 'command_admission': {'command_id': current['id']}}))
        elif action in {'github.commit', 'github.merge', 'github.release'}:
            task = self._task(project_id, params['task_id'])
            binding = self._binding(project_id, params['repository_id'], task['job_id'])
            if current['target_id'] != binding:
                raise DispatchRejected('GitHub admission must target the exact task binding')
            policy = {**self.policy, 'command_id': current['id'], 'action': action, 'target_id': binding,
                      'command_admission': {'command_id': current['id']}}
            if action == 'github.commit':
                value = self._lifecycle_call(lambda: self.github.commit_task(binding, params['message'], policy))
            elif action == 'github.merge':
                policy['review_fingerprint'] = params['review_fingerprint']
                if params.get('merge_method') is not None:
                    policy['merge_method'] = params['merge_method']
                value = self._lifecycle_call(lambda: self.github.merge(binding, policy))
            else:
                value = self._lifecycle_call(lambda: self.github.release(
                    binding, params['tag'], params['title'], params['notes'], policy))
        elif action == 'github.initialize':
            if current['target_id'] != project_id:
                raise DispatchRejected('repository initialization admission must target the project')
            with self.store.connect() as db:
                project_row = db.execute('SELECT workspace FROM prism_projects WHERE id=?', (project_id,)).fetchone()
            if project_row is None:
                raise DispatchRejected('project does not exist')
            policy = {**self.policy, 'command_id': current['id'], 'action': action, 'target_id': project_id,
                      'command_admission': {'command_id': current['id']}}
            if params.get('message') is not None:
                policy['message'] = params['message']
            value = self._lifecycle_call(lambda: self.github.initialize_repository(
                project_id, project_row['workspace'], params['selected_paths'], policy))
        elif action == 'review.request':
            task = self._task(project_id, params['task_id'])
            self._assert_independent_reviewer(project_id, task['job_id'], principal)
            return self._capture(project_id, task, principal)
        elif action == 'task.retry':
            task = self._task(project_id, params['task_id'])
            try:
                value = self.reviews.retry(task['job_id'], self.secret, task['version'],
                                           max_attempts=self.policy.get('max_attempts', 3))
            except ValueError as error:
                raise DispatchRejected(str(error)) from error
        elif action == 'review.decide':
            task = self._task(project_id, params['task_id'])
            self._assert_independent_reviewer(project_id, task['job_id'], principal)
            try:
                paths = json.loads(task['paths_json'] or '[]')
            except (TypeError, ValueError, json.JSONDecodeError) as error:
                raise ValueError('task paths are invalid') from error
            if not paths:
                try:
                    native = self._native_terminal(project_id, task)
                except ValueError as native_error:
                    probe = subprocess.run(
                        ['git', '-C', task['workspace'], 'rev-parse', '--is-inside-work-tree'],
                        capture_output=True, text=True, timeout=10, check=False,
                    )
                    if probe.returncode != 0 or (probe.stdout or '').strip().lower() != 'true':
                        raise DispatchRejected(str(native_error)) from native_error
                else:
                    self._assert_independent_reviewer(project_id, task['job_id'], principal, native['attempt']['id'])
                    try:
                        with self.store.connect() as db:
                            review_row = db.execute(
                                'SELECT * FROM reviews WHERE job_id=? AND fingerprint=? ORDER BY created_at DESC LIMIT 1',
                                (task['job_id'], params['fingerprint']),
                            ).fetchone()
                        if review_row is None:
                            raise ValueError('native review capture was not found')
                        manifest = json.loads(review_row['manifest'])
                        checks = json.loads(review_row['checks'])
                        value = self.reviews.decide_native(
                            task['job_id'], self.secret, task['version'], manifest, checks,
                            params['fingerprint'], params['decision'],
                            current_manifest={'__prism_native_result__': native['manifest']},
                        )
                    except (TypeError, ValueError, json.JSONDecodeError) as error:
                        raise DispatchRejected(str(error)) from error
                    self._record_review_evidence(project_id, task['job_id'], native['attempt'], value,
                                                  layer='native_review')
                    return {'status': 'completed', 'project_id': project_id, 'delivery': value}
            path = self._review_path(params['fingerprint'])
            with self.store.connect() as db:
                artifact = db.execute('SELECT sha256 FROM prism_artifacts WHERE project_id=? AND job_id=? AND path=?',
                                      (project_id, task['job_id'], str(path))).fetchone()
            if not artifact or _hash_file_bounded(path) != artifact['sha256']:
                raise DispatchRejected('review capture evidence missing or changed')
            receipt = json.loads(path.read_text())
            if receipt['project_id'] != project_id or receipt['job_id'] != task['job_id']:
                raise DispatchRejected('review belongs to another task')
            self._assert_independent_reviewer(project_id, task['job_id'], principal, receipt.get('attempt_id'))
            try:
                value = self.reviews.decide(task['job_id'], self.secret, receipt['version'], receipt['paths'],
                                            receipt['checks'], params['fingerprint'], params['decision'])
            except ValueError as error:
                raise DispatchRejected(str(error)) from error
            with self.store.connect() as db:
                attempt = db.execute('SELECT route_id,native_handle_json,created_at,updated_at FROM attempts '
                                     'WHERE id=?', (receipt['attempt_id'],)).fetchone()
            self._record_review_evidence(project_id, task['job_id'], dict(attempt), value,
                                         layer='local_review')
        else:
            raise DispatchRejected('unsupported delivery action')
        return {'status': 'completed', 'project_id': project_id, 'delivery': value}
