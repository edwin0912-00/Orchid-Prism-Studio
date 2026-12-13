"""Focused local Git and fixture-only GitHub lifecycle checks."""

from pathlib import Path
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
import uuid

from board import Store
from github_lifecycle import GitHubLifecycle, GitHubLifecycleError
from handoff import ProjectHandoffs
from prism_state import CommandLedger, PrincipalStore
from review import Reviews


class GitHubLifecycleTests(unittest.TestCase):
    def _repo(self, root: Path) -> Path:
        workspace = root / "workspace"
        workspace.mkdir()
        subprocess.run(["git", "-C", str(workspace), "init", "-q"], check=True)
        (workspace / "tracked.txt").write_text("tracked\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(workspace), "add", "tracked.txt"], check=True)
        subprocess.run(["git", "-C", str(workspace), "-c", "user.name=fixture", "-c", "user.email=fixture@example.test", "commit", "-qm", "initial"], check=True)
        return workspace

    def _task(self, store, handoffs, project, workspace, repository_id, label, paths=None):
        job_id = store.submit(f"request-{label}", f"task {label}", str(workspace))
        handoffs.bind_job(project["id"], job_id)
        with store.connect() as db:
            db.execute(
                "INSERT INTO prism_tasks(job_id,project_id,stream_id,title,criteria_json,paths_json,dependencies_json,acceptance_hash,repository_id,created_generation) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (job_id, project["id"], None, label, "[]", json.dumps(paths or []), "[]",
                 hashlib.sha256(label.encode()).hexdigest(), repository_id, project["generation"]),
            )
        return job_id

    def _admit(self, store, project, action, target_id, principal=None, request_key=None):
        principal = principal or PrincipalStore(store).issue("operator", allowed_actions=["*"])
        with store.connect() as db:
            revision = db.execute("SELECT revision FROM prism_projects WHERE id=?", (project["id"],)).fetchone()[0]
        return CommandLedger(store).admit(
            principal["token"],
            {"request_id": request_key or str(uuid.uuid4()),
             "ref": {"product_id": "prism", "object_type": "project", "object_id": project["id"]},
             "action_id": action, "params": {}, "expected_revision": revision},
            action=action, target_id=target_id,
        )

    def test_real_git_worktrees_are_disjoint_and_dirty_origin_survives(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            workspace = self._repo(root)
            (workspace / "dirty.txt").write_text("keep user edit\n", encoding="utf-8")
            before = subprocess.check_output(["git", "-C", str(workspace), "status", "--porcelain"], text=True)
            store = Store(root / "state.sqlite", schema_version=2)
            handoffs = ProjectHandoffs(store)
            project = handoffs.register("delivery-project", str(workspace), "owner")
            lifecycle = GitHubLifecycle(store)
            binding = lifecycle.bind(project["id"], str(workspace))
            first_task = self._task(store, handoffs, project, workspace, binding["repository_id"], "task-one")
            second_task = self._task(store, handoffs, project, workspace, binding["repository_id"], "task-two")
            first = lifecycle.prepare_worktree(project["id"], first_task, binding["repository_id"])
            second = lifecycle.prepare_worktree(project["id"], second_task, binding["repository_id"])

            self.assertNotEqual(first["local"]["worktree"], second["local"]["worktree"])
            self.assertNotEqual(first["local"]["branch"], second["local"]["branch"])
            self.assertEqual(subprocess.check_output(["git", "-C", str(workspace), "status", "--porcelain"], text=True), before)
            replay = lifecycle.prepare_worktree(project["id"], first_task, binding["repository_id"])
            self.assertEqual(replay["binding_id"], first["binding_id"])
            with self.assertRaises(GitHubLifecycleError):
                lifecycle.prepare_worktree(project["id"], "../escape", binding["repository_id"])

            with self.assertRaises(GitHubLifecycleError):
                lifecycle.prepare_worktree(project["id"], "fixture-task-without-row", binding["repository_id"])

    def test_fixture_github_checks_and_explicit_draft_admission(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            workspace = self._repo(root)
            subprocess.run(["git", "-C", str(workspace), "remote", "add", "origin", "git@github.com:example/repo.git"], check=True)

            def runner(argv, **kwargs):
                if argv[:3] == ["gh", "pr", "create"]:
                    return subprocess.CompletedProcess(argv, 0, "https://github.com/example/repo/pull/4\n", "")
                return subprocess.run(argv, **kwargs)

            store = Store(root / "state.sqlite", schema_version=2)
            handoffs = ProjectHandoffs(store)
            project = handoffs.register("delivery-project", str(workspace), "owner")
            lifecycle = GitHubLifecycle(store, runner=runner)
            binding = lifecycle.bind(project["id"], workspace)
            task_id = self._task(store, handoffs, project, workspace, binding["repository_id"], "task-one")
            prepared = lifecycle.prepare_worktree(project["id"], task_id, binding["repository_id"])
            with self.assertRaises(GitHubLifecycleError):
                lifecycle.create_draft(prepared["binding_id"], "Draft", "body", {})

            # A valid-looking caller dictionary cannot stand in for a persisted
            # command admission; no gh write is reached.
            with self.assertRaises(GitHubLifecycleError):
                lifecycle.create_draft(prepared["binding_id"], "Draft", "body", {
                    "allowed_repositories": ["example/repo"],
                    "allow_github_writes": True,
                    "action": "github.draft",
                    "target_id": prepared["binding_id"],
                    "command_admission": {"state": "admitted", "command_id": "fabricated"},
                })

            owner = PrincipalStore(store).issue(
                "owner", project_id=project["id"], generation=project["generation"],
                session_id="owner", allowed_actions=["github.draft"],
            )
            command = CommandLedger(store).admit(
                owner["token"],
                {"request_id": "draft-request", "ref": {"product_id": "prism", "object_type": "project", "object_id": project["id"]},
                 "action_id": "github.draft", "params": {"binding_id": prepared["binding_id"]}, "expected_revision": 1},
                action="github.draft", target_id=prepared["binding_id"],
            )

            calls = []

            def recording_runner(argv, **kwargs):
                if argv and argv[0] == "git" and "push" in argv:
                    calls.append(list(argv))
                    return subprocess.CompletedProcess(argv, 0, "branch pushed\n", "")
                if argv[:3] == ["gh", "pr", "create"]:
                    calls.append(list(argv))
                    body_arg = argv[argv.index("--body-file") + 1]
                    self.assertEqual(Path(body_arg).read_text(encoding="utf-8"), "body\nexact")
                    self.assertNotIn("--body", argv)
                    return subprocess.CompletedProcess(argv, 0, "https://github.com/example/repo/pull/4\n", "")
                return subprocess.run(argv, **kwargs)

            lifecycle.runner = recording_runner

            draft = lifecycle.create_draft(prepared["binding_id"], "Draft", "body\nexact", {
                "allowed_repositories": ["example/repo"],
                "allow_github_writes": True,
                "action": "github.draft",
                "target_id": prepared["binding_id"],
                "command_admission": {"command_id": command["command_id"]},
            })
            self.assertEqual(sum(1 for call in calls if call[:3] == ["gh", "pr", "create"]), 1)
            push_calls = [call for call in calls if call and call[0] == "git" and "push" in call]
            self.assertEqual(len(push_calls), 1)
            self.assertEqual(push_calls[0][-1], f"{prepared['local']['branch']}:{prepared['local']['branch']}")
            self.assertEqual(draft["github"]["pull_request"]["number"], 4)

            synced = lifecycle.sync(prepared["binding_id"], {
                "pullRequest": {"number": 4, "url": "https://github.com/example/repo/pull/4",
                                 "headRefName": prepared["local"]["branch"],
                                 "headRefOid": prepared["local"]["commit"]},
                "checks": [{"name": "ci", "conclusion": "success"}],
            })
            self.assertEqual(lifecycle.checks(prepared["binding_id"])["state"], "passed")
            # A fixture is explicitly simulated; it is never counted as real PR proof.
            self.assertEqual(synced["github"]["evidence_kind"], "fixture")

    def test_task_binding_cannot_cross_projects(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            first_root = root / "first"
            second_root = root / "second"
            first_root.mkdir()
            second_root.mkdir()
            first_workspace = self._repo(first_root)
            second_workspace = self._repo(second_root)
            store = Store(root / "state.sqlite", schema_version=2)
            handoffs = ProjectHandoffs(store)
            first_project = handoffs.register("first-project", str(first_workspace), "owner-1")
            second_project = handoffs.register("second-project", str(second_workspace), "owner-2")
            lifecycle = GitHubLifecycle(store)
            first_binding = lifecycle.bind(first_project["id"], first_workspace)
            second_binding = lifecycle.bind(second_project["id"], second_workspace)
            task_id = self._task(store, handoffs, first_project, first_workspace, first_binding["repository_id"], "first-task")
            with self.assertRaises(GitHubLifecycleError):
                lifecycle.prepare_worktree(second_project["id"], task_id, second_binding["repository_id"])

    def test_commit_task_requires_terminal_native_task_and_stages_only_owned_paths(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            workspace = self._repo(root)
            store = Store(root / "state.sqlite", schema_version=2)
            handoffs = ProjectHandoffs(store)
            project = handoffs.register("delivery-project", str(workspace), "owner")
            lifecycle = GitHubLifecycle(store)
            binding = lifecycle.bind(project["id"], workspace)
            task_id = self._task(store, handoffs, project, workspace, binding["repository_id"], "commit-task", ["owned.txt"])
            prepared = lifecycle.prepare_worktree(project["id"], task_id, binding["repository_id"])
            worktree = Path(prepared["local"]["worktree"])
            (worktree / "owned.txt").write_text("owned\n", encoding="utf-8")
            (worktree / "outside.txt").write_text("outside\n", encoding="utf-8")
            with store.connect() as db:
                db.execute("UPDATE jobs SET workspace=?,state='awaiting_review',version=1 WHERE id=?", (str(worktree), task_id))
                db.execute(
                    "INSERT INTO attempts(id,job_id,request_key,request_hash,runtime,route_id,state,owner_token,created_at,updated_at,native_id,native_handle_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (str(uuid.uuid4()), task_id, "terminal-attempt", "hash", "codex", "fixture-route", "awaiting_review", "fixture-token", 1, 1, "native-id", json.dumps({"thread_id": "native-id"})),
                )
            command = self._admit(store, project, "github.commit", prepared["binding_id"])
            result = lifecycle.commit_task(prepared["binding_id"], "Commit owned path", {
                "action": "github.commit", "target_id": prepared["binding_id"],
                "command_admission": {"command_id": command["command_id"]},
            })
            self.assertRegex(result["sha"], r"^[0-9a-f]{40}$")
            names = subprocess.check_output(["git", "-C", str(worktree), "show", "--format=", "--name-only", "HEAD"], text=True).splitlines()
            self.assertEqual(names, ["owned.txt"])
            self.assertEqual(subprocess.check_output(["git", "-C", str(worktree), "status", "--porcelain"], text=True), "?? outside.txt\n")

    def test_merge_and_release_require_current_evidence_and_use_guarded_gh_args(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            workspace = self._repo(root)
            subprocess.run(["git", "-C", str(workspace), "remote", "add", "origin", "git@github.com:example/repo.git"], check=True)
            store = Store(root / "state.sqlite", schema_version=2)
            handoffs = ProjectHandoffs(store)
            project = handoffs.register("delivery-project", str(workspace), "owner")
            calls = []

            def runner(argv, **kwargs):
                if argv[:3] == ["gh", "pr", "merge"]:
                    calls.append(list(argv))
                    return subprocess.CompletedProcess(argv, 0, "merged\n", "")
                if argv[:3] == ["gh", "release", "create"]:
                    calls.append(list(argv))
                    notes_path = argv[argv.index("--notes-file") + 1]
                    self.assertEqual(Path(notes_path).read_text(encoding="utf-8"), "release notes")
                    return subprocess.CompletedProcess(argv, 0, "https://github.com/example/repo/releases/tag/v0.0.1\n", "")
                return subprocess.run(argv, **kwargs)

            lifecycle = GitHubLifecycle(store, runner=runner)
            binding = lifecycle.bind(project["id"], workspace)
            task_id = self._task(store, handoffs, project, workspace, binding["repository_id"], "merge-task", ["owned.txt"])
            prepared = lifecycle.prepare_worktree(project["id"], task_id, binding["repository_id"])
            worktree = Path(prepared["local"]["worktree"])
            (worktree / "owned.txt").write_text("owned\n", encoding="utf-8")
            with store.connect() as db:
                db.execute("UPDATE jobs SET workspace=?,state='awaiting_review',version=1 WHERE id=?", (str(worktree), task_id))
                db.execute(
                    "INSERT INTO attempts(id,job_id,request_key,request_hash,runtime,route_id,state,owner_token,created_at,updated_at,native_id,native_handle_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (str(uuid.uuid4()), task_id, "terminal-attempt", "hash", "codex", "fixture-route", "awaiting_review", "fixture-token", 1, 1, "native-id", json.dumps({"thread_id": "native-id"})),
                )
            commit_command = self._admit(store, project, "github.commit", prepared["binding_id"])
            commit = lifecycle.commit_task(prepared["binding_id"], "Commit task", {
                "action": "github.commit", "target_id": prepared["binding_id"],
                "command_admission": {"command_id": commit_command["command_id"]},
            })
            secret = "review-secret-" * 3
            reviews = Reviews(store, secret)
            captured = reviews.capture(task_id, secret, 1, ["owned.txt"], [{"name": "unit", "passed": True, "evidence": "fixture"}])
            reviews.decide(task_id, secret, 1, ["owned.txt"], captured["checks"], captured["fingerprint"], "accepted")
            with store.connect() as db:
                row = db.execute("SELECT binding_json FROM prism_github_bindings WHERE id=?", (prepared["binding_id"],)).fetchone()
                data = json.loads(row["binding_json"])
                data["github"].update({
                    "real": True, "evidence_kind": "gh", "remote_identity": "example/repo",
                    "pull_request": {"number": 7, "state": "OPEN", "headRefName": prepared["local"]["branch"], "headRefOid": commit["sha"]},
                    "checks": [{"name": "ci", "conclusion": "SUCCESS"}],
                })
                db.execute("UPDATE prism_github_bindings SET binding_json=? WHERE id=?", (json.dumps(data), prepared["binding_id"]))
            merge_command = self._admit(store, project, "github.merge", prepared["binding_id"])
            merged = lifecycle.merge(prepared["binding_id"], {
                "action": "github.merge", "target_id": prepared["binding_id"], "allow_merge": True,
                "allowed_repositories": ["example/repo"], "review_fingerprint": captured["fingerprint"],
                "command_admission": {"command_id": merge_command["command_id"]},
            })
            self.assertEqual(merged["commit"], commit["sha"])
            self.assertIn("--match-head-commit", calls[0])
            self.assertNotIn("--delete-branch", calls[0])
            release_command = self._admit(store, project, "github.release", prepared["binding_id"])
            released = lifecycle.release(prepared["binding_id"], "v0.0.1", "Release", "release notes", {
                "action": "github.release", "target_id": prepared["binding_id"], "allow_release": True,
                "allowed_repositories": ["example/repo"], "source_checks": True, "release_checks": True,
                "command_admission": {"command_id": release_command["command_id"]},
            })
            self.assertEqual(released["commit"], commit["sha"])
            self.assertIn("--target", calls[1])

    def test_initialize_repository_is_explicit_and_never_infers_remote(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            workspace = root / "new-workspace"
            workspace.mkdir()
            (workspace / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
            (workspace / "README.md").write_text("read me\n", encoding="utf-8")
            (workspace / "ignored.txt").write_text("ignored\n", encoding="utf-8")
            store = Store(root / "state.sqlite", schema_version=2)
            handoffs = ProjectHandoffs(store)
            project = handoffs.register("new-project", str(workspace), "owner")
            lifecycle = GitHubLifecycle(store)
            command = self._admit(store, project, "repository.initialize", project["id"])
            binding = lifecycle.initialize_repository(project["id"], workspace, [".gitignore", "README.md"], {
                "allow_initialize": True, "action": "repository.initialize", "target_id": project["id"],
                "command_admission": {"command_id": command["command_id"]},
            })
            tracked = subprocess.check_output(["git", "-C", str(workspace), "ls-files"], text=True).splitlines()
            self.assertEqual(tracked, [".gitignore", "README.md"])
            self.assertIsNone(binding["remote_identity"])
            self.assertNotIn("url =", (workspace / ".git" / "config").read_text(encoding="utf-8"))

    def test_effect_boundary_survives_push_failure_and_replay_does_not_repeat(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            workspace = self._repo(root)
            subprocess.run(["git", "-C", str(workspace), "remote", "add", "origin", "git@github.com:example/repo.git"], check=True)
            calls = []

            def runner(argv, **kwargs):
                if argv and argv[0] == "git" and "push" in argv:
                    calls.append(list(argv))
                    return subprocess.CompletedProcess(argv, 0, "pushed\n", "")
                if argv[:3] == ["gh", "pr", "create"]:
                    calls.append(list(argv))
                    return subprocess.CompletedProcess(argv, 1, "", "simulated failure")
                return subprocess.run(argv, **kwargs)

            store = Store(root / "state.sqlite", schema_version=2)
            handoffs = ProjectHandoffs(store)
            project = handoffs.register("delivery-project", str(workspace), "owner")
            lifecycle = GitHubLifecycle(store, runner=runner)
            binding = lifecycle.bind(project["id"], workspace)
            task_id = self._task(store, handoffs, project, workspace, binding["repository_id"], "task-one")
            prepared = lifecycle.prepare_worktree(project["id"], task_id, binding["repository_id"])
            owner = PrincipalStore(store).issue(
                "owner", project_id=project["id"], generation=project["generation"], session_id="owner",
                allowed_actions=["github.draft"],
            )
            command = CommandLedger(store).admit(
                owner["token"],
                {"request_id": "push-failure", "ref": {"product_id": "prism", "object_type": "project", "object_id": project["id"]},
                 "action_id": "github.draft", "params": {}, "expected_revision": 1},
                action="github.draft", target_id=prepared["binding_id"],
            )
            policy = {"allowed_repositories": ["example/repo"], "allow_github_writes": True,
                      "action": "github.draft", "target_id": prepared["binding_id"],
                      "command_admission": {"command_id": command["command_id"]}}
            with self.assertRaises(GitHubLifecycleError) as failure:
                lifecycle.create_draft(prepared["binding_id"], "Draft", "body", policy)
            self.assertEqual(failure.exception.phase, "post_effect")
            self.assertEqual(CommandLedger(store).get(command["command_id"])["state"], "submitted")
            with self.assertRaises(GitHubLifecycleError) as replay:
                lifecycle.create_draft(prepared["binding_id"], "Draft", "body", policy)
            self.assertEqual(replay.exception.phase, "pre_effect")
            self.assertEqual(sum(1 for call in calls if call and call[0] == "git" and "push" in call), 1)

    def test_pre_effect_policy_rejection_keeps_admission_unsubmitted(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            workspace = self._repo(root)
            subprocess.run(["git", "-C", str(workspace), "remote", "add", "origin", "git@github.com:example/repo.git"], check=True)
            calls = []

            def runner(argv, **kwargs):
                if argv and argv[0] == "git" and "push" in argv:
                    calls.append(list(argv))
                    return subprocess.CompletedProcess(argv, 0, "", "")
                return subprocess.run(argv, **kwargs)

            store = Store(root / "state.sqlite", schema_version=2)
            handoffs = ProjectHandoffs(store)
            project = handoffs.register("delivery-project", str(workspace), "owner")
            lifecycle = GitHubLifecycle(store, runner=runner)
            binding = lifecycle.bind(project["id"], workspace)
            task_id = self._task(store, handoffs, project, workspace, binding["repository_id"], "task-one")
            prepared = lifecycle.prepare_worktree(project["id"], task_id, binding["repository_id"])
            owner = PrincipalStore(store).issue(
                "owner", project_id=project["id"], generation=project["generation"], session_id="owner",
                allowed_actions=["github.draft"],
            )
            command = CommandLedger(store).admit(
                owner["token"],
                {"request_id": "policy-reject", "ref": {"product_id": "prism", "object_type": "project", "object_id": project["id"]},
                 "action_id": "github.draft", "params": {}, "expected_revision": 1},
                action="github.draft", target_id=prepared["binding_id"],
            )
            with self.assertRaises(GitHubLifecycleError) as failure:
                lifecycle.create_draft(prepared["binding_id"], "Draft", "body", {
                    "allow_github_writes": True, "action": "github.draft", "target_id": prepared["binding_id"],
                    "command_admission": {"command_id": command["command_id"]},
                })
            self.assertEqual(failure.exception.phase, "pre_effect")
            self.assertEqual(CommandLedger(store).get(command["command_id"])["state"], "admitted")
            self.assertFalse(any("push" in call for call in calls))


if __name__ == "__main__":
    unittest.main()
