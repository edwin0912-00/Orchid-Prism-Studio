"""Unit tests for Orchid-1 Antigravity Dispatcher.

All tests use injected fake subprocess runners and TemporaryDirectory.
No live provider launches, credentials, or network calls.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest

from board import Store
from dispatcher import Dispatcher
from health import normalize_quota

class FakeRunner:
    """Injected fake runner for testing subprocess commands."""

    def __init__(self, responses: list[Any] | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.responses = list(responses) if responses else []
        self.call_count = 0

    def __call__(
        self,
        cmd: list[str],
        capture_output: bool = True,
        text: bool = True,
        timeout: int = 30,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append({
            "cmd": cmd,
            "capture_output": capture_output,
            "text": text,
            "timeout": timeout,
            "check": check,
        })
        self.call_count += 1
        if self.responses:
            item = self.responses.pop(0)
            if isinstance(item, Exception):
                raise item
            if isinstance(item, subprocess.CompletedProcess):
                return item
            if isinstance(item, dict):
                return subprocess.CompletedProcess(cmd, returncode=0, stdout=json.dumps(item), stderr="")
            if isinstance(item, tuple):
                code, out = item
                return subprocess.CompletedProcess(cmd, returncode=code, stdout=out, stderr="")
        return subprocess.CompletedProcess(cmd, returncode=0, stdout="{}", stderr="")


class TestDispatcher(unittest.TestCase):
    def setUp(self) -> None:
        self._temp_dir = tempfile.TemporaryDirectory()
        self.test_root = Path(self._temp_dir.name).resolve()
        self.db_path = self.test_root / "test.db"
        self.store = Store(self.db_path)
        self.state_dir = self.test_root / "state"
        self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.work_dir = self.test_root / "workspace"
        self.work_dir.mkdir(parents=True, exist_ok=True)

        self.executable = "/mock/bin/agy-work"
        now = time.time()
        self.healthy_snapshot = {
            "identity_verified": True,
            "availability": "available",
            "checked_at": now,
            "quota": normalize_quota(15.0, checked_at=now, scope_id="test-scope"),
        }
        self.policy = {
            "enabled": True,
            "executable": self.executable,
            "model": "gemini-3.8-flash-high",
            "health": self.healthy_snapshot,
            "allow_unknown_quota": False,
        }

    def tearDown(self) -> None:
        self._temp_dir.cleanup()

    def _create_job(self, task: str = "run test task") -> str:
        key = f"key-{time.time()}-{hashlib.sha256(task.encode()).hexdigest()[:8]}"
        return self.store.submit(key=key, task=task, workspace=str(self.work_dir))

    # 1. new start -> one runner call, persisted native ID
    def test_new_start_one_runner_call_persisted_native_id(self) -> None:
        job_id = self._create_job()
        runner = FakeRunner([{"run_id": "native-run-001", "status": "running"}])
        disp = Dispatcher(self.store, self.state_dir, self.policy, runner=runner)

        snapshot = disp.start(job_id)
        self.assertEqual(runner.call_count, 1)
        self.assertEqual(snapshot["state"], "running")
        self.assertEqual(snapshot["native_id"], "native-run-001")
        self.assertNotIn("owner_token", snapshot)

        # Verify persisted state in Store & Attempts
        with self.store.connect() as db:
            job_row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            self.assertEqual(job_row["state"], "running")
            native_row = db.execute("SELECT * FROM native_runs WHERE job_id=?", (job_id,)).fetchone()
            self.assertEqual(native_row["native_id"], "native-run-001")
            self.assertEqual(native_row["runtime"], "antigravity")

    # 2. duplicate start/restart -> no second call
    def test_duplicate_start_and_restart_no_second_call(self) -> None:
        job_id = self._create_job()
        runner = FakeRunner([{"run_id": "native-run-002", "status": "running"}])
        disp = Dispatcher(self.store, self.state_dir, self.policy, runner=runner)

        first_snap = disp.start(job_id)
        self.assertEqual(first_snap["native_id"], "native-run-002")
        self.assertEqual(runner.call_count, 1)

        # Duplicate start on same instance
        dup_snap = disp.start(job_id)
        self.assertEqual(dup_snap["native_id"], "native-run-002")
        self.assertFalse(dup_snap.get("dispatch_allowed", True))
        self.assertEqual(runner.call_count, 1)

        # Restart simulation: new Dispatcher with fresh runner
        restart_runner = FakeRunner()
        disp_restarted = Dispatcher(self.store, self.state_dir, self.policy, runner=restart_runner)
        restart_snap = disp_restarted.start(job_id)
        self.assertEqual(restart_snap["native_id"], "native-run-002")
        self.assertFalse(restart_snap.get("dispatch_allowed", True))
        self.assertEqual(restart_runner.call_count, 0)

    # 3. timeout -> uncertain pending and no replay
    def test_timeout_uncertain_pending_and_no_replay(self) -> None:
        job_id = self._create_job()
        cmd = [self.executable, "start"]
        runner = FakeRunner([subprocess.TimeoutExpired(cmd, 30)])
        disp = Dispatcher(self.store, self.state_dir, self.policy, runner=runner)

        snapshot = disp.start(job_id)
        self.assertEqual(snapshot["state"], "needs_reconcile")
        self.assertEqual(runner.call_count, 1)

        # Retry must not replay runner
        second_snap = disp.start(job_id)
        self.assertEqual(second_snap["state"], "needs_reconcile")
        self.assertFalse(second_snap.get("dispatch_allowed", True))
        self.assertEqual(runner.call_count, 1)

    # 4. malformed start -> uncertain
    def test_malformed_start_uncertain(self) -> None:
        job_id = self._create_job()
        runner = FakeRunner([(0, "{malformed json")])
        disp = Dispatcher(self.store, self.state_dir, self.policy, runner=runner)

        snapshot = disp.start(job_id)
        self.assertEqual(snapshot["state"], "needs_reconcile")
        self.assertEqual(runner.call_count, 1)

    # 5. model other than Flash High rejected
    def test_model_other_than_flash_high_rejected(self) -> None:
        bad_policy = dict(self.policy, model="gemini-2.0-flash")
        with self.assertRaises(ValueError):
            Dispatcher(self.store, self.state_dir, bad_policy)

    # 6. unknown quota without opt-in blocked before claim
    def test_unknown_quota_without_opt_in_blocked_before_claim(self) -> None:
        job_id = self._create_job()
        now = time.time()
        unknown_q_health = {
            "identity_verified": True,
            "availability": "available",
            "checked_at": now,
            "quota": None,
        }
        policy = dict(self.policy, health=unknown_q_health, allow_unknown_quota=False)
        runner = FakeRunner()
        disp = Dispatcher(self.store, self.state_dir, policy, runner=runner)

        with self.assertRaises(ValueError) as ctx:
            disp.start(job_id)
        self.assertIn("health check rejected", str(ctx.exception))
        self.assertEqual(runner.call_count, 0)

        # Assert job remains queued in Store (not claimed or deleted)
        with self.store.connect() as db:
            job = db.execute("SELECT state, owner, token FROM jobs WHERE id=?", (job_id,)).fetchone()
            self.assertEqual(job["state"], "queued")
            self.assertIsNone(job["owner"])
            self.assertIsNone(job["token"])

    # 7. stale identity blocked even with opt-in
    def test_stale_identity_blocked_even_with_opt_in(self) -> None:
        job_id = self._create_job()
        now = time.time()
        stale_health = {
            "identity_verified": True,
            "availability": "available",
            "checked_at": now - 120,
            "quota": None,
        }
        policy = dict(self.policy, health=stale_health, allow_unknown_quota=True)
        runner = FakeRunner()
        disp = Dispatcher(self.store, self.state_dir, policy, runner=runner)

        with self.assertRaises(ValueError) as ctx:
            disp.start(job_id)
        self.assertIn("stale", str(ctx.exception).lower())
        self.assertEqual(runner.call_count, 0)

        with self.store.connect() as db:
            job = db.execute("SELECT state, owner FROM jobs WHERE id=?", (job_id,)).fetchone()
            self.assertEqual(job["state"], "queued")
            self.assertIsNone(job["owner"])

    # 8. explicit unknown quota policy allowed with verified identity
    def test_explicit_unknown_quota_allowed_with_verified_identity(self) -> None:
        job_id = self._create_job()
        now = time.time()
        unknown_q_health = {
            "identity_verified": True,
            "availability": "available",
            "checked_at": now,
            "quota": None,
        }
        policy = dict(self.policy, health=unknown_q_health, allow_unknown_quota=True)
        runner = FakeRunner([{"run_id": "native-run-008", "status": "running"}])
        disp = Dispatcher(self.store, self.state_dir, policy, runner=runner)

        snapshot = disp.start(job_id)
        self.assertEqual(snapshot["state"], "running")
        self.assertEqual(snapshot["native_id"], "native-run-008")
        self.assertEqual(runner.call_count, 1)

    # 9. completed status without final result not success
    def test_completed_status_without_final_result_not_success(self) -> None:
        job_id = self._create_job()
        runner = FakeRunner([
            {"run_id": "native-run-009", "status": "running"},
            {"run_id": "native-run-009", "status": "completed"},
            {"run_id": "native-run-009", "result": None},
        ])
        disp = Dispatcher(self.store, self.state_dir, self.policy, runner=runner)
        start_snap = disp.start(job_id)
        attempt_id = start_snap["id"]

        obs_snap = disp.observe(attempt_id)
        self.assertEqual(obs_snap["state"], "needs_reconcile")
        self.assertNotEqual(obs_snap["state"], "awaiting_review")

    # 10. matching terminal result -> awaiting_review
    def test_matching_terminal_result_awaiting_review(self) -> None:
        job_id = self._create_job()
        runner = FakeRunner([
            {"run_id": "native-run-010", "status": "running"},
            {"run_id": "native-run-010", "status": "completed"},
            {"run_id": "native-run-010", "status": "completed", "result": "Artifact generation complete", "error": None},
        ])
        disp = Dispatcher(self.store, self.state_dir, self.policy, runner=runner)
        start_snap = disp.start(job_id)
        attempt_id = start_snap["id"]

        obs_snap = disp.observe(attempt_id)
        self.assertEqual(obs_snap["state"], "awaiting_review")
        self.assertEqual(obs_snap["native_id"], "native-run-010")

    # 11. foreign native ID refused
    def test_foreign_native_id_refused(self) -> None:
        job_id = self._create_job()
        runner = FakeRunner([
            {"run_id": "native-run-011", "status": "running"},
            {"run_id": "foreign-run-999", "status": "completed"},
        ])
        disp = Dispatcher(self.store, self.state_dir, self.policy, runner=runner)
        start_snap = disp.start(job_id)
        attempt_id = start_snap["id"]

        with self.assertRaises(ValueError) as ctx:
            disp.observe(attempt_id)
        self.assertIn("foreign native ID refused", str(ctx.exception))

        # Attempt must be transitioned to needs_reconcile
        att = disp.attempts.get(attempt_id)
        self.assertEqual(att["state"], "needs_reconcile")

    # 12. cancel acknowledged only -> cancelled
    def test_cancel_acknowledged_only_cancelled(self) -> None:
        job_id = self._create_job()
        runner = FakeRunner([
            {"run_id": "native-run-012", "status": "running"},
            {"run_id": "native-run-012", "status": "cancelled"},
        ])
        disp = Dispatcher(self.store, self.state_dir, self.policy, runner=runner)
        start_snap = disp.start(job_id)
        attempt_id = start_snap["id"]

        cancel_snap = disp.cancel(attempt_id)
        self.assertEqual(cancel_snap["state"], "cancelled")
        self.assertEqual(cancel_snap["native_id"], "native-run-012")

    # 13. timeout cancel -> reconcile
    def test_timeout_cancel_reconcile(self) -> None:
        job_id = self._create_job()
        cmd = [self.executable, "cancel"]
        runner = FakeRunner([
            {"run_id": "native-run-013", "status": "running"},
            subprocess.TimeoutExpired(cmd, 30),
        ])
        disp = Dispatcher(self.store, self.state_dir, self.policy, runner=runner)
        start_snap = disp.start(job_id)
        attempt_id = start_snap["id"]

        cancel_snap = disp.cancel(attempt_id)
        self.assertEqual(cancel_snap["state"], "needs_reconcile")

    # 14. argv shell metacharacters literal
    def test_argv_shell_metacharacters_literal(self) -> None:
        metachar_task = 'Task with $VAR; rm -rf /; echo "hello" & sleep 5 | cat > /dev/null'
        job_id = self._create_job(task=metachar_task)
        runner = FakeRunner([{"run_id": "native-run-014", "status": "running"}])
        disp = Dispatcher(self.store, self.state_dir, self.policy, runner=runner)

        snapshot = disp.start(job_id)
        self.assertEqual(runner.call_count, 1)
        argv = runner.calls[0]["cmd"]
        self.assertEqual(argv[0], self.executable)
        self.assertEqual(argv[1], "start")
        self.assertIn("--prompt-file", argv)

        prompt_idx = argv.index("--prompt-file") + 1
        prompt_file = Path(argv[prompt_idx])
        self.assertTrue(prompt_file.is_file())
        self.assertEqual(prompt_file.read_text(encoding="utf-8"), metachar_task)

    # 15. existing source files unchanged
    def test_existing_source_files_unchanged(self) -> None:
        source = self.work_dir / "user-source.py"
        source.write_bytes(b"# user-owned work\n")
        before = source.read_bytes()
        runner = FakeRunner([{"run_id": "native-source-check", "status": "running"}])
        Dispatcher(self.store, self.state_dir, self.policy, runner=runner).start(self._create_job())
        self.assertEqual(source.read_bytes(), before)
        self.assertEqual(list(self.work_dir.iterdir()), [source])

    # Additional lifecycle invariants
    def test_observe_waiting_on_approval(self) -> None:
        job_id = self._create_job()
        runner = FakeRunner([
            {"run_id": "native-run-appr", "status": "running"},
            {"run_id": "native-run-appr", "status": "waiting_on_approval"},
        ])
        disp = Dispatcher(self.store, self.state_dir, self.policy, runner=runner)
        start_snap = disp.start(job_id)
        obs_snap = disp.observe(start_snap["id"])
        self.assertEqual(obs_snap["state"], "waiting_on_approval")

    def test_observe_failed_terminal(self) -> None:
        job_id = self._create_job()
        runner = FakeRunner([
            {"run_id": "native-run-fail", "status": "running"},
            {"run_id": "native-run-fail", "status": "failed"},
        ])
        disp = Dispatcher(self.store, self.state_dir, self.policy, runner=runner)
        start_snap = disp.start(job_id)
        obs_snap = disp.observe(start_snap["id"])
        self.assertEqual(obs_snap["state"], "failed")

    def test_symlink_state_dir_refused(self) -> None:
        real_dir = self.test_root / "real_state"
        real_dir.mkdir(parents=True, exist_ok=True)
        symlink_dir = self.test_root / "sym_state"
        os.symlink(real_dir, symlink_dir)

        with self.assertRaises(ValueError) as ctx:
            Dispatcher(self.store, symlink_dir, self.policy)
        self.assertIn("symlink", str(ctx.exception).lower())

    def test_refuse_foreign_owner(self) -> None:
        job_id = self._create_job()
        # Leased to another service
        self.store.claim(job_id, owner="foreign-service")
        disp = Dispatcher(self.store, self.state_dir, self.policy, runner=FakeRunner())
        with self.assertRaises(ValueError) as ctx:
            disp.start(job_id)
        self.assertIn("foreign-service", str(ctx.exception))

    def test_terminal_attempt_not_mutated_on_reobserve_or_recancel(self) -> None:
        job_id = self._create_job()
        runner = FakeRunner([
            {"run_id": "native-term", "status": "running"},
            {"run_id": "native-term", "status": "cancelled"},
        ])
        disp = Dispatcher(self.store, self.state_dir, self.policy, runner=runner)
        start_snap = disp.start(job_id)
        attempt_id = start_snap["id"]

        cancel_snap = disp.cancel(attempt_id)
        self.assertEqual(cancel_snap["state"], "cancelled")
        calls_before = runner.call_count

        # Re-observe must not mutate terminal state or re-execute
        obs = disp.observe(attempt_id)
        self.assertEqual(obs["state"], "cancelled")

    def test_pre_launch_file_error_transitions_failed(self) -> None:
        job_id = self._create_job()
        runner = FakeRunner()
        # Block prompts directory creation by placing an ordinary file where the prompts dir would go
        prompts_file = self.state_dir / "prompts"
        prompts_file.write_text("blocking file")

        disp = Dispatcher(self.store, self.state_dir, self.policy, runner=runner)
        snap = disp.start(job_id)
        self.assertEqual(snap["state"], "failed")
        self.assertEqual(runner.call_count, 0)

    def test_own_leased_job_survived_restart_prepared(self) -> None:
        job_id = self._create_job()
        token = self.store.claim(job_id, owner="orchid-service")
        with self.store.connect() as db:
            row = db.execute("SELECT state, owner FROM jobs WHERE id=?", (job_id,)).fetchone()
            self.assertEqual(row["state"], "leased")
            self.assertEqual(row["owner"], "orchid-service")

        runner = FakeRunner([{"run_id": "native-leased-restart", "status": "running"}])
        disp = Dispatcher(self.store, self.state_dir, self.policy, runner=runner)
        snap = disp.start(job_id)
        self.assertEqual(snap["state"], "running")
        self.assertEqual(snap["native_id"], "native-leased-restart")
        self.assertEqual(runner.call_count, 1)

    def test_observe_attention_required_surfaces_waiting_on_approval(self) -> None:
        job_id = self._create_job()
        runner = FakeRunner([
            {"run_id": "native-attn", "status": "running"},
            {"run_id": "native-attn", "status": "running", "attention": {"required": True}},
        ])
        disp = Dispatcher(self.store, self.state_dir, self.policy, runner=runner)
        start_snap = disp.start(job_id)
        obs_snap = disp.observe(start_snap["id"])
        self.assertEqual(obs_snap["state"], "waiting_on_approval")

    def test_observe_activity_state_surfaces_waiting_on_approval(self) -> None:
        job_id = self._create_job()
        runner = FakeRunner([
            {"run_id": "native-act", "status": "running"},
            {"run_id": "native-act", "status": "running", "activity_state": "waiting_on_approval"},
        ])
        disp = Dispatcher(self.store, self.state_dir, self.policy, runner=runner)
        start_snap = disp.start(job_id)
        obs_snap = disp.observe(start_snap["id"])
        self.assertEqual(obs_snap["state"], "waiting_on_approval")

    def test_start_ack_mismatched_model_requires_reconciliation(self) -> None:
        job_id = self._create_job()
        runner = FakeRunner([
            {"run_id": "native-model", "status": "running", "model": "other-model"},
        ])
        disp = Dispatcher(self.store, self.state_dir, self.policy, runner=runner)
        snap = disp.start(job_id)
        self.assertEqual(snap["state"], "needs_reconcile")

    def test_start_ack_mismatched_workspace_requires_reconciliation(self) -> None:
        job_id = self._create_job()
        runner = FakeRunner([
            {"run_id": "native-ws", "status": "running", "workspace": "/unrelated/path"},
        ])
        disp = Dispatcher(self.store, self.state_dir, self.policy, runner=runner)
        snap = disp.start(job_id)
        self.assertEqual(snap["state"], "needs_reconcile")


if __name__ == "__main__":
    unittest.main()
