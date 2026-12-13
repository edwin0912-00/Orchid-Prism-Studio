"""Unit tests for Orchid-1 Claude provider adapter."""

import hashlib
import json
from pathlib import Path
import tempfile
import unittest
import uuid

from adapters.claude import (
    ALLOWED_EFFORTS,
    build_command,
    census_match,
    classify_census_state,
    classify_result,
    parse_background_receipt,
    read_native_turn,
    resume_policy,
)


class TestClaudeBuildCommand(unittest.TestCase):
    """Test suite for build_command in adapters/claude.py."""

    def test_build_command_new_session(self):
        cmd = build_command(
            executable="claude",
            model="claude-3-7-sonnet",
            effort="high",
            workspace="/abs/workspace",
            prompt_file="/abs/prompt.txt",
        )
        expected = [
            "claude",
            "--print",
            "--output-format",
            "stream-json",
            "--verbose",
            "--model",
            "claude-3-7-sonnet",
            "--effort",
            "high",
        ]
        self.assertEqual(cmd, expected)
        self.assertNotIn("--resume", cmd)
        self.assertNotIn("--no-session-persistence", cmd)
        self.assertNotIn("/abs/prompt.txt", cmd)
        self.assertNotIn("--dangerously-skip-permissions", cmd)
        self.assertNotIn("--allow-dangerously-skip-permissions", cmd)

    def test_build_command_resume_session(self):
        cmd = build_command(
            executable="/usr/local/bin/claude",
            model="claude-3-5-sonnet",
            effort="low",
            workspace="/tmp/prism-test-project",
            prompt_file="/tmp/prism-prompt.txt",
            session_id="sess-abc-123",
        )
        expected = [
            "/usr/local/bin/claude",
            "--print",
            "--output-format",
            "stream-json",
            "--verbose",
            "--model",
            "claude-3-5-sonnet",
            "--effort",
            "low",
            "--resume",
            "sess-abc-123",
        ]
        self.assertEqual(cmd, expected)

    def test_build_command_all_allowed_efforts(self):
        for effort in ALLOWED_EFFORTS:
            cmd = build_command("claude", "m", effort, "/abs/ws", "/abs/p.txt")
            self.assertIn(effort, cmd)

    def test_validation_rejects_blank_executable(self):
        with self.assertRaises(ValueError):
            build_command("", "model", "high", "/abs/ws", "/abs/p.txt")
        with self.assertRaises(ValueError):
            build_command("   \t  ", "model", "high", "/abs/ws", "/abs/p.txt")

    def test_validation_rejects_blank_model(self):
        with self.assertRaises(ValueError):
            build_command("claude", "", "high", "/abs/ws", "/abs/p.txt")
        with self.assertRaises(ValueError):
            build_command("claude", "   ", "high", "/abs/ws", "/abs/p.txt")

    def test_validation_rejects_relative_workspace(self):
        with self.assertRaises(ValueError):
            build_command("claude", "model", "high", "relative/ws", "/abs/p.txt")
        with self.assertRaises(ValueError):
            build_command("claude", "model", "high", "./ws", "/abs/p.txt")
        with self.assertRaises(ValueError):
            build_command("claude", "model", "high", "", "/abs/p.txt")

    def test_validation_rejects_relative_prompt_file(self):
        with self.assertRaises(ValueError):
            build_command("claude", "model", "high", "/abs/ws", "prompt.txt")
        with self.assertRaises(ValueError):
            build_command("claude", "model", "high", "/abs/ws", "../prompt.txt")
        with self.assertRaises(ValueError):
            build_command("claude", "model", "high", "/abs/ws", "")

    def test_validation_rejects_unsupported_effort(self):
        with self.assertRaises(ValueError):
            build_command("claude", "model", "ultra", "/abs/ws", "/abs/p.txt")
        with self.assertRaises(ValueError):
            build_command("claude", "model", "extreme", "/abs/ws", "/abs/p.txt")
        with self.assertRaises(ValueError):
            build_command("claude", "model", "HIGH", "/abs/ws", "/abs/p.txt")
        with self.assertRaises(ValueError):
            build_command("claude", "model", "", "/abs/ws", "/abs/p.txt")

    def test_validation_rejects_blank_session_id(self):
        with self.assertRaises(ValueError):
            build_command("claude", "model", "high", "/abs/ws", "/abs/p.txt", session_id="")
        with self.assertRaises(ValueError):
            build_command("claude", "model", "high", "/abs/ws", "/abs/p.txt", session_id="   ")

    def test_validation_rejects_session_id_starting_with_dash(self):
        with self.assertRaises(ValueError):
            build_command("claude", "model", "high", "/abs/ws", "/abs/p.txt", session_id="-resume-abc")
        with self.assertRaises(ValueError):
            build_command("claude", "model", "high", "/abs/ws", "/abs/p.txt", session_id="--dangerously-skip-permissions")
        with self.assertRaises(ValueError):
            build_command("claude", "model", "high", "/abs/ws", "/abs/p.txt", session_id="-s")
        with self.assertRaises(ValueError):
            build_command("claude", "model", "high", "/abs/ws", "/abs/p.txt", session_id=" -s")

    def test_validation_rejects_nul_bytes(self):
        with self.assertRaises(ValueError):
            build_command("/bin/claude\0", "model", "high", "/abs/ws", "/abs/p.txt")
        with self.assertRaises(ValueError):
            build_command("claude", "model\0", "high", "/abs/ws", "/abs/p.txt")
        with self.assertRaises(ValueError):
            build_command("claude", "model", "high", "/abs/ws\0", "/abs/p.txt")
        with self.assertRaises(ValueError):
            build_command("claude", "model", "high", "/abs/ws", "/abs/p\0.txt")
        with self.assertRaises(ValueError):
            build_command("claude", "model", "high", "/abs/ws", "/abs/p.txt", session_id="sess\0ion")

    def test_validation_rejects_newlines(self):
        with self.assertRaises(ValueError):
            build_command("/bin/claude\n", "model", "high", "/abs/ws", "/abs/p.txt")
        with self.assertRaises(ValueError):
            build_command("/bin/claude\r", "model", "high", "/abs/ws", "/abs/p.txt")
        with self.assertRaises(ValueError):
            build_command("claude", "model\n", "high", "/abs/ws", "/abs/p.txt")
        with self.assertRaises(ValueError):
            build_command("claude", "model", "high", "/abs/ws\n", "/abs/p.txt")
        with self.assertRaises(ValueError):
            build_command("claude", "model", "high", "/abs/ws\r", "/abs/p.txt")
        with self.assertRaises(ValueError):
            build_command("claude", "model", "high", "/abs/ws", "/abs/p\n.txt")
        with self.assertRaises(ValueError):
            build_command("claude", "model", "high", "/abs/ws", "/abs/p\r.txt")
        with self.assertRaises(ValueError):
            build_command("claude", "model", "high", "/abs/ws", "/abs/p.txt", session_id="sess\nion")
        with self.assertRaises(ValueError):
            build_command("claude", "model", "high", "/abs/ws", "/abs/p.txt", session_id="sess\rion")

    def test_pure_builder_does_not_require_files_to_exist(self):
        cmd = build_command(
            executable="/nonexistent/bin/claude",
            model="claude-3-7-sonnet",
            effort="high",
            workspace="/nonexistent/workspace",
            prompt_file="/nonexistent/prompt.txt",
        )
        self.assertEqual(cmd[0], "/nonexistent/bin/claude")
        self.assertEqual(cmd[-1], "high")

    def test_shell_metacharacters_remain_literal_argv(self):
        cmd = build_command(
            executable="/bin/claude;rm -rf /",
            model="claude&sonnet;v1|v2",
            effort="high",
            workspace="/abs/path with spaces/$HOME;`test`",
            prompt_file="/abs/path'with\"quotes/file.txt",
        )
        self.assertEqual(cmd[0], "/bin/claude;rm -rf /")
        self.assertEqual(cmd[6], "claude&sonnet;v1|v2")


class TestClaudeClassifyResult(unittest.TestCase):
    """Test suite for classify_result in adapters/claude.py."""

    def test_structured_success_awaiting_review(self):
        stdout = (
            '{"type": "system", "session_id": "sess-abc-123", "model": "claude-3-7-sonnet-20250219"}\n'
            '{"type": "result", "status": "success", "session_id": "sess-abc-123"}\n'
        )
        result = classify_result(0, stdout, "")
        self.assertEqual(result["state"], "awaiting_review")
        self.assertEqual(result["session_id"], "sess-abc-123")
        self.assertEqual(result["model_observed"], "claude-3-7-sonnet-20250219")
        self.assertEqual(result["reason"], "execution completed successfully")

    def test_structured_success_single_json_object(self):
        stdout = '{"type": "result", "status": "success", "session_id": "s-1", "model": "claude-3-5-haiku"}'
        result = classify_result(0, stdout, "")
        self.assertEqual(result["state"], "awaiting_review")
        self.assertEqual(result["session_id"], "s-1")
        self.assertEqual(result["model_observed"], "claude-3-5-haiku")
        self.assertEqual(result["reason"], "execution completed successfully")

    def test_completed_result_with_unauthorized_in_result_text_stays_awaiting_review(self):
        # A terminal completed result mentioning unauthorized in prose/report stays awaiting_review
        stdout = (
            '{"type": "result", "status": "success", "session_id": "sess-sec", '
            '"result": "Fixed the bug where 401 unauthorized was returned by login endpoint."}'
        )
        result = classify_result(0, stdout, "")
        self.assertEqual(result["state"], "awaiting_review")
        self.assertEqual(result["session_id"], "sess-sec")
        self.assertEqual(result["reason"], "execution completed successfully")

    def test_completed_result_with_quota_in_result_text_stays_awaiting_review(self):
        # A terminal completed result mentioning quota in prose/report stays awaiting_review
        stdout = (
            '{"type": "result", "status": "success", "session_id": "sess-quota", '
            '"result": "Handled quota exceeded error on secondary upstream with graceful backoff."}'
        )
        result = classify_result(0, stdout, "")
        self.assertEqual(result["state"], "awaiting_review")
        self.assertEqual(result["session_id"], "sess-quota")
        self.assertEqual(result["reason"], "execution completed successfully")

    def test_completed_result_with_prose_and_tool_outputs_mentioning_auth_and_quota(self):
        stdout = (
            '{"type": "system", "session_id": "sess-stream", "model": "claude-3-7-sonnet"}\n'
            '{"type": "assistant", "message": {"content": "Inspected log: 401 unauthorized and 429 rate limit exceeded."}}\n'
            '{"type": "result", "status": "success", "session_id": "sess-stream"}'
        )
        result = classify_result(0, stdout, "")
        self.assertEqual(result["state"], "awaiting_review")
        self.assertEqual(result["session_id"], "sess-stream")
        self.assertEqual(result["model_observed"], "claude-3-7-sonnet")
        self.assertEqual(result["reason"], "execution completed successfully")

    def test_model_evidence_absent_is_none(self):
        stdout = '{"type": "result", "status": "success", "session_id": "s-2"}'
        result = classify_result(0, stdout, "")
        self.assertEqual(result["state"], "awaiting_review")
        self.assertEqual(result["session_id"], "s-2")
        self.assertIsNone(result["model_observed"])
        self.assertEqual(result["reason"], "execution completed successfully")

    def test_model_observed_from_assistant_message(self):
        stdout = (
            '{"type": "assistant", "message": {"model": "claude-3-7-sonnet"}}\n'
            '{"type": "result", "status": "success", "session_id": "s-3"}'
        )
        result = classify_result(0, stdout, "")
        self.assertEqual(result["state"], "awaiting_review")
        self.assertEqual(result["model_observed"], "claude-3-7-sonnet")
        self.assertEqual(result["session_id"], "s-3")
        self.assertEqual(result["reason"], "execution completed successfully")

    def test_permission_request_event(self):
        stdout = '{"type": "permission_request", "tool": "Bash", "session_id": "s-4"}'
        result = classify_result(0, stdout, "")
        self.assertEqual(result["state"], "waiting_on_approval")
        self.assertEqual(result["session_id"], "s-4")
        self.assertEqual(result["reason"], "waiting on approval")

    def test_permission_denied_status(self):
        stdout = '{"type": "result", "status": "permission_denied", "session_id": "s-5"}'
        result = classify_result(0, stdout, "")
        self.assertEqual(result["state"], "waiting_on_approval")
        self.assertEqual(result["session_id"], "s-5")
        self.assertEqual(result["reason"], "waiting on approval")

    def test_permission_denials_list_in_result(self):
        stdout = '{"type": "result", "status": "success", "permission_denials": ["Bash(git push)"]}'
        result = classify_result(0, stdout, "")
        self.assertEqual(result["state"], "waiting_on_approval")
        self.assertEqual(result["reason"], "waiting on approval")

    def test_auth_error_in_json_event(self):
        stdout = '{"type": "error", "error": {"type": "authentication_error", "message": "Invalid API key"}}'
        result = classify_result(1, stdout, "")
        self.assertEqual(result["state"], "auth_required")
        self.assertEqual(result["reason"], "authentication required")

    def test_auth_error_401_in_stderr(self):
        result = classify_result(1, "", "Error 401 Unauthorized: Invalid API key")
        self.assertEqual(result["state"], "auth_required")
        self.assertEqual(result["reason"], "authentication required")

    def test_auth_error_login_required(self):
        result = classify_result(1, "", "Claude Code requires authentication. Login required. Run 'claude login'.")
        self.assertEqual(result["state"], "auth_required")
        self.assertEqual(result["reason"], "authentication required")

    def test_quota_error_rate_limit_in_json(self):
        stdout = '{"type": "error", "error": {"type": "rate_limit_error", "message": "Rate limit exceeded"}}'
        result = classify_result(1, stdout, "")
        self.assertEqual(result["state"], "quota_exhausted")
        self.assertEqual(result["reason"], "quota exhausted")

    def test_quota_error_overloaded_in_json(self):
        stdout = '{"type": "error", "error": {"type": "overloaded_error", "message": "Claude is overloaded"}}'
        result = classify_result(1, stdout, "")
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["reason"], "provider temporarily overloaded")

    def test_quota_error_429_in_stderr(self):
        result = classify_result(1, "", "HTTP 429 Too Many Requests - Rate limit exceeded")
        self.assertEqual(result["state"], "quota_exhausted")
        self.assertEqual(result["reason"], "quota exhausted")

    def test_quota_error_credit_balance_too_low(self):
        result = classify_result(1, "", "Credit balance too low to continue request.")
        self.assertEqual(result["state"], "quota_exhausted")
        self.assertEqual(result["reason"], "quota exhausted")

    def test_quota_error_quota_exceeded(self):
        result = classify_result(1, "", "Error: Quota exceeded for organization.")
        self.assertEqual(result["state"], "quota_exhausted")
        self.assertEqual(result["reason"], "quota exhausted")

    def test_timeout_sets_needs_reconcile_and_preserves_partial_data(self):
        stdout = '{"type": "system", "session_id": "sess-timed-out", "model": "claude-3-7-sonnet"}'
        result = classify_result(None, stdout, "", timed_out=True)
        self.assertEqual(result["state"], "needs_reconcile")
        self.assertEqual(result["session_id"], "sess-timed-out")
        self.assertEqual(result["model_observed"], "claude-3-7-sonnet")
        self.assertEqual(result["reason"], "process timed out")

    def test_timeout_without_stdout(self):
        result = classify_result(None, "", "", timed_out=True)
        self.assertEqual(result["state"], "needs_reconcile")
        self.assertIsNone(result["session_id"])
        self.assertIsNone(result["model_observed"])
        self.assertEqual(result["reason"], "process timed out")

    def test_malformed_output_failed(self):
        result = classify_result(0, "Not a valid JSON stream {", "")
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["reason"], "malformed output")

    def test_malformed_text_with_success_substring_fails(self):
        stdout = 'Prefix text {"type": "result", "status": "success", "session_id": "s-1"}'
        result = classify_result(0, stdout, "")
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["reason"], "malformed output")

    def test_trailing_text_after_success_json_fails(self):
        stdout = '{"type": "result", "status": "success", "session_id": "s-1"} extra junk'
        result = classify_result(0, stdout, "")
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["reason"], "malformed output")

    def test_partially_malformed_stream_failed(self):
        stdout = (
            '{"type": "system", "session_id": "s-1"}\n'
            'Malformed non-json line\n'
            '{"type": "result", "status": "success"}'
        )
        result = classify_result(0, stdout, "")
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["reason"], "malformed output")

    def test_empty_exit_zero_failed(self):
        result = classify_result(0, "", "")
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["reason"], "empty stdout on exit 0")
        result_ws = classify_result(0, "   \n\t  ", "")
        self.assertEqual(result_ws["state"], "failed")
        self.assertEqual(result_ws["reason"], "empty stdout on exit 0")

    def test_inconsistent_signals_needs_reconcile(self):
        # Exit 0 with system event but never emitted a terminal result event
        stdout = '{"type": "system", "session_id": "sess-unfinished", "model": "claude-3-7-sonnet"}'
        result = classify_result(0, stdout, "")
        self.assertEqual(result["state"], "needs_reconcile")
        self.assertEqual(result["session_id"], "sess-unfinished")
        self.assertEqual(result["model_observed"], "claude-3-7-sonnet")
        self.assertEqual(result["reason"], "inconsistent terminal signal")

    def test_terminal_success_with_nonzero_exit_needs_reconcile(self):
        stdout = '{"type": "result", "status": "success", "session_id": "sess-err"}'
        result = classify_result(1, stdout, "")
        self.assertEqual(result["state"], "needs_reconcile")
        self.assertEqual(result["session_id"], "sess-err")
        self.assertEqual(result["reason"], "inconsistent terminal signal")

    def test_ordinary_prose_containing_token_or_limit_not_misclassified(self):
        # Non-JSON stdout on exit 0 fails as malformed output, not auth or quota
        stdout = "Ran test_token_parser.py and hit recursion limit in test: OK"
        result = classify_result(0, stdout, "")
        self.assertNotEqual(result["state"], "auth_required")
        self.assertNotEqual(result["state"], "quota_exhausted")
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["reason"], "malformed output")

        stderr = "SyntaxError: unexpected token at line 429; limit reached in buffer"
        result2 = classify_result(1, "", stderr)
        self.assertNotEqual(result2["state"], "auth_required")
        self.assertNotEqual(result2["state"], "quota_exhausted")
        self.assertEqual(result2["state"], "failed")
        self.assertEqual(result2["reason"], "process failed")

        # In structured success, ordinary prose with token/limit in assistant message
        stdout3 = (
            '{"type": "assistant", "message": {"content": "I fixed the token counter within the character limit."}}\n'
            '{"type": "result", "status": "success", "session_id": "sess-fine"}'
        )
        result3 = classify_result(0, stdout3, "")
        self.assertEqual(result3["state"], "awaiting_review")
        self.assertEqual(result3["session_id"], "sess-fine")
        self.assertEqual(result3["reason"], "execution completed successfully")

    def test_returncode_nonzero_generic_failed(self):
        result = classify_result(2, "", "Unknown internal failure occurred")
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["reason"], "process failed")

    def test_fixed_bounded_reasons_no_raw_output_copied(self):
        # Verify that huge raw stderr or stdout is never copied into the reason field
        huge_stderr = "Internal crash stack trace: " + ("E" * 500)
        result = classify_result(1, "", huge_stderr)
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["reason"], "process failed")
        self.assertNotIn("Internal crash", result["reason"])
        self.assertNotIn("EEEE", result["reason"])


class TestClaudeNativeEvidence(unittest.TestCase):
    def setUp(self):
        self.session_id = "6aa36185-288f-4f42-9f8b-fd0d59822abb"
        self.workspace = "/workspace/project"
        self.identity = {"pid": 89033, "started_at": 1790041134675}
        self.record = {
            "id": "6aa36185",
            "sessionId": self.session_id,
            "cwd": self.workspace,
            "kind": "background",
            "pid": self.identity["pid"],
            "startedAt": self.identity["started_at"],
            "status": "idle",
            "state": "done",
        }

    def test_background_short_id_binds_full_session_and_process_identity(self):
        receipt = parse_background_receipt("backgrounded · 6aa36185\n", [self.record], self.workspace)
        self.assertEqual(receipt["session_id"], self.session_id)
        self.assertEqual(receipt["process_start_identity"], self.identity)
        self.assertEqual(receipt["state"], "done")
        self.assertFalse(receipt["completed"])

    def test_background_receipt_rejects_ambiguous_or_missing_census(self):
        self.assertEqual(parse_background_receipt("backgrounded · 6aa36185", [], self.workspace)["state"], "needs_reconcile")
        duplicate = [self.record, dict(self.record, pid=89034)]
        self.assertEqual(parse_background_receipt("backgrounded · 6aa36185", duplicate, self.workspace)["state"], "needs_reconcile")

    def test_census_match_and_resume_policy_require_exact_identity(self):
        handle = {"session_id": self.session_id, "workspace": self.workspace, "process_start_identity": self.identity}
        self.assertTrue(census_match(handle, [self.record]))
        self.assertFalse(census_match(handle, [dict(self.record, startedAt=self.identity["started_at"] + 1)]))
        policy = resume_policy(handle, [self.record], latest_turn={'completed': True})
        self.assertTrue(policy["allowed"])
        self.assertTrue(policy["requires_stop"])
        active = dict(self.record, status="running", state="running")
        self.assertFalse(resume_policy(handle, [active])["allowed"])

    def test_census_state_never_turns_idle_into_success(self):
        self.assertEqual(classify_census_state({"status": "idle", "state": "done"}), "done")
        self.assertEqual(classify_census_state({"status": "idle", "state": "working"}), "idle")
        self.assertEqual(classify_census_state({"status": "idle"}), "idle")
        self.assertEqual(classify_census_state({"status": "running"}), "active")
        self.assertEqual(classify_census_state({"status": "mystery"}), "unknown")

    def test_resume_policy_requires_terminal_latest_turn_before_stopping_idle_process(self):
        handle = {"session_id": self.session_id, "workspace": self.workspace, "process_start_identity": self.identity}
        idle_process = dict(self.record, state="working", status="idle")
        policy = resume_policy(handle, [idle_process], latest_turn={"completed": False})
        self.assertFalse(policy["allowed"])
        self.assertIn("not terminal", policy["reason"])
        for stopped in (dict(self.record, state='stopped', status='idle'),
                        dict(self.record, state='done', status='idle', pid=None)):
            self.assertFalse(resume_policy(handle, [stopped], latest_turn={'completed': False})['allowed'])
            self.assertTrue(resume_policy(handle, [stopped], latest_turn={'completed': True})['allowed'])

    def test_native_jsonl_turn_proves_model_user_and_end_turn(self):
        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory)
            history = profile / "projects" / "workspace" / f"{self.session_id}.jsonl"
            history.parent.mkdir(parents=True)
            rows = [
                {"type": "user", "sessionId": self.session_id, "cwd": self.workspace,
                 "uuid": str(uuid.uuid4()), "timestamp": "2026-09-22T00:19:00Z", "message": {"role": "user", "content": "x"}},
                {"type": "assistant", "sessionId": self.session_id, "cwd": self.workspace,
                 "uuid": str(uuid.uuid4()), "timestamp": "2026-09-22T00:19:01Z",
                 "message": {"model": "claude-sonnet-4-6", "stop_reason": "end_turn",
                             "content": [{"type": "text", "text": "CLAUDE_NATIVE_CANARY_OK"}]}},
            ]
            history.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
            result = read_native_turn(profile, {"session_id": self.session_id, "workspace": self.workspace,
                                                "process_start_identity": {"pid": 89033, "started_at": 1790036340000}})
            self.assertTrue(result["completed"])
            self.assertEqual(result["model_observed"], "claude-sonnet-4-6")
            self.assertEqual(result["final_output"], "CLAUDE_NATIVE_CANARY_OK")
            self.assertTrue(result["native_user_id"])
            self.assertEqual(result["native_user_text_sha256"], hashlib.sha256(b"x").hexdigest())
            self.assertEqual(result["post_start_user_count"], 1)

    def test_native_jsonl_requires_post_start_user_and_does_not_parse_ansi_logs(self):
        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory)
            history = profile / "projects" / "workspace" / f"{self.session_id}.jsonl"
            history.parent.mkdir(parents=True)
            history.write_text("\x1b[32mcompleted\x1b[0m\n", encoding="utf-8")
            result = read_native_turn(profile, {"session_id": self.session_id, "workspace": self.workspace,
                                                "process_start_identity": self.identity})
            self.assertFalse(result["completed"])
            self.assertEqual(result["state"], "needs_reconcile")


if __name__ == "__main__":
    unittest.main()
