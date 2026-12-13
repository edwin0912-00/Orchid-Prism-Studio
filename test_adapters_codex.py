"""Tests for adapters/codex.py."""

import json
import unittest

from adapters.codex import (
    REASON_AUTH_REQUIRED,
    REASON_EMPTY_STDOUT,
    REASON_INCONSISTENT_SIGNAL,
    REASON_MALFORMED_OUTPUT,
    REASON_PROCESS_FAILED,
    REASON_QUOTA_EXHAUSTED,
    REASON_TIMED_OUT,
    REASON_TURN_COMPLETED,
    REASON_WAITING_ON_APPROVAL,
    build_command,
    classify_result,
)


class CodexAdapterCommandTests(unittest.TestCase):
    def test_build_command_new_session(self):
        cmd = build_command(
            executable="codex",
            model="example-codex-model-a",
            effort="high",
            workspace="/abs/path/to/workspace",
            prompt_file="/abs/path/to/prompt.txt",
            session_id=None,
        )
        self.assertEqual(
            cmd,
            [
                "codex",
                "exec",
                "--json",
                "--cd",
                "/abs/path/to/workspace",
                "--model",
                "example-codex-model-a",
                "-c",
                'model_reasoning_effort="high"',
                "-",
            ],
        )

    def test_build_command_resume_session(self):
        cmd = build_command(
            executable="/usr/local/bin/codex",
            model="gpt-5.6",
            effort="medium",
            workspace="/abs/path/to/workspace",
            prompt_file="/abs/path/to/prompt.txt",
            session_id="019460a8-b99d-7f51-8a90-348dfcb29188",
        )
        self.assertEqual(
            cmd,
            [
                "/usr/local/bin/codex",
                "exec",
                "--json",
                "--cd",
                "/abs/path/to/workspace",
                "resume",
                "--model",
                "gpt-5.6",
                "-c",
                'model_reasoning_effort="medium"',
                "019460a8-b99d-7f51-8a90-348dfcb29188",
                "-",
            ],
        )
        self.assertIn("--cd", cmd)

    def test_build_command_allowed_efforts(self):
        for effort in ("low", "medium", "high", "xhigh", "max", "ultra"):
            cmd = build_command("codex", "example-codex-model-b", effort, "/abs/workspace", "/abs/prompt.txt")
            self.assertIn(f'model_reasoning_effort="{effort}"', cmd)

    def test_build_command_validation_rejects_empty_executable(self):
        for bad in ("", "   ", None):
            with self.assertRaises(ValueError):
                build_command(bad, "gpt-5.6", "high", "/abs/workspace", "/abs/prompt.txt")

    def test_build_command_validation_rejects_empty_model(self):
        for bad in ("", "   ", None):
            with self.assertRaises(ValueError):
                build_command("codex", bad, "high", "/abs/workspace", "/abs/prompt.txt")

    def test_build_command_validation_rejects_relative_workspace(self):
        for bad in ("workspace", "./workspace", "../workspace", ""):
            with self.assertRaises(ValueError):
                build_command("codex", "gpt-5.6", "high", bad, "/abs/prompt.txt")

    def test_build_command_validation_rejects_relative_prompt_file(self):
        for bad in ("prompt.txt", "./prompt.txt", "../prompt.txt", ""):
            with self.assertRaises(ValueError):
                build_command("codex", "gpt-5.6", "high", "/abs/workspace", bad)

    def test_build_command_validation_rejects_unsupported_effort(self):
        for bad in ("super", "extreme", "HIGH", "MAX", "none", "", 42):
            with self.assertRaises(ValueError):
                build_command("codex", "gpt-5.6", bad, "/abs/workspace", "/abs/prompt.txt")

    def test_build_command_validation_rejects_blank_session_id(self):
        for bad in ("", "   "):
            with self.assertRaises(ValueError):
                build_command("codex", "gpt-5.6", "high", "/abs/workspace", "/abs/prompt.txt", session_id=bad)

    def test_build_command_rejects_session_id_starting_with_dash(self):
        for bad in ("--flag", "-f", "  --flag", " -s", "---"):
            with self.assertRaises(ValueError):
                build_command(
                    "codex",
                    "example-codex-model-b",
                    "high",
                    "/abs/workspace",
                    "/abs/prompt.txt",
                    session_id=bad,
                )

    def test_build_command_rejects_nul_or_newlines_in_arguments(self):
        bad_chars = ("\0", "\n", "\r")
        for ch in bad_chars:
            with self.assertRaises(ValueError):
                build_command(f"codex{ch}", "example-codex-model-b", "high", "/abs/workspace", "/abs/prompt.txt")
            with self.assertRaises(ValueError):
                build_command("codex", f"gpt-6{ch}astra", "high", "/abs/workspace", "/abs/prompt.txt")
            with self.assertRaises(ValueError):
                build_command("codex", "example-codex-model-b", "high", f"/abs/work{ch}space", "/abs/prompt.txt")
            with self.assertRaises(ValueError):
                build_command("codex", "example-codex-model-b", "high", "/abs/workspace", f"/abs/{ch}prompt.txt")
            with self.assertRaises(ValueError):
                build_command(
                    "codex",
                    "example-codex-model-b",
                    "high",
                    "/abs/workspace",
                    "/abs/prompt.txt",
                    session_id=f"sess{ch}id",
                )

    def test_build_command_shell_metacharacters_remain_literal(self):
        complex_ws = '/abs/path with spaces/"quotes"/$ENV_VAR;rm -rf /`whoami`'
        complex_prompt = "/abs/prompts/file with spaces & symbols $PATH.md"
        cmd = build_command("codex", "gpt-5.6", "low", complex_ws, complex_prompt)
        self.assertEqual(cmd[4], complex_ws)
        self.assertEqual(cmd[-1], "-")
        self.assertEqual(len(cmd), 10)

    def test_build_command_pure_builder_no_disk_check(self):
        cmd = build_command(
            "/nonexistent/bin/fake-codex",
            "fake-model",
            "low",
            "/nonexistent/virtual/workspace",
            "/nonexistent/virtual/prompt.txt",
        )
        self.assertEqual(cmd[0], "/nonexistent/bin/fake-codex")
        self.assertEqual(cmd[4], "/nonexistent/virtual/workspace")


class CodexAdapterClassificationTests(unittest.TestCase):
    def test_classify_dotted_turn_completed_success(self):
        res = classify_result(0, '{"type":"turn.completed","usage":{}}', '')
        self.assertEqual(res["state"], "awaiting_review")
        self.assertEqual(res["reason"], REASON_TURN_COMPLETED)

    def test_classify_dotted_thread_started_extractions(self):
        # 1. thread_id directly
        out1 = (
            json.dumps({"type": "thread.started", "thread_id": "thr-001"})
            + "\n"
            + json.dumps({"type": "turn.completed"})
        )
        res1 = classify_result(0, out1, "")
        self.assertEqual(res1["session_id"], "thr-001")
        self.assertEqual(res1["state"], "awaiting_review")

        # 2. session_id directly
        out2 = (
            json.dumps({"type": "thread.started", "session_id": "sess-002"})
            + "\n"
            + json.dumps({"type": "turn.completed"})
        )
        res2 = classify_result(0, out2, "")
        self.assertEqual(res2["session_id"], "sess-002")

        # 3. thread.id nested object
        out3 = (
            json.dumps({"type": "thread.started", "thread": {"id": "thr-003"}})
            + "\n"
            + json.dumps({"type": "turn.completed"})
        )
        res3 = classify_result(0, out3, "")
        self.assertEqual(res3["session_id"], "thr-003")

        # 4. id attribute on thread.started
        out4 = (
            json.dumps({"type": "thread.started", "id": "thr-004"})
            + "\n"
            + json.dumps({"type": "turn.completed"})
        )
        res4 = classify_result(0, out4, "")
        self.assertEqual(res4["session_id"], "thr-004")

    def test_classify_dotted_turn_failed(self):
        out = json.dumps({"type": "turn.failed", "error": {"message": "Execution terminated"}})
        res = classify_result(1, out, "")
        self.assertEqual(res["state"], "failed")
        self.assertEqual(res["reason"], REASON_PROCESS_FAILED)

    def test_classify_dotted_item_completed_not_terminal(self):
        out = (
            json.dumps({"type": "thread.started", "thread_id": "thr-item"})
            + "\n"
            + json.dumps({"type": "item.completed", "item": {"type": "message", "text": "Task finished"}})
        )
        # Exit 0 without terminal success event is inconsistent terminal signal
        res = classify_result(0, out, "")
        self.assertEqual(res["state"], "needs_reconcile")
        self.assertEqual(res["reason"], REASON_INCONSISTENT_SIGNAL)

    def test_classify_strict_json_malformed_text_with_success_substring(self):
        # Text with valid JSON substring must fail
        res = classify_result(0, 'bad text {"type":"turn.completed"}', '')
        self.assertEqual(res["state"], "failed")
        self.assertEqual(res["reason"], REASON_MALFORMED_OUTPUT)

        # Multi-line with one non-JSON line must fail
        out = (
            json.dumps({"type": "thread.started", "thread_id": "t1"})
            + "\nnot a json line\n"
            + json.dumps({"type": "turn.completed"})
        )
        res2 = classify_result(0, out, "")
        self.assertEqual(res2["state"], "failed")
        self.assertEqual(res2["reason"], REASON_MALFORMED_OUTPUT)

    def test_classify_completed_turn_with_report_mentioning_unauthorized_or_quota(self):
        stdout = (
            json.dumps({"type": "thread.started", "thread_id": "thr-audit"})
            + "\n"
            + json.dumps({
                "type": "item.completed",
                "item": {
                    "type": "message",
                    "text": "Audited endpoints: handled 401 unauthorized and quota rate limits gracefully.",
                },
            })
            + "\n"
            + json.dumps({
                "type": "turn.completed",
                "usage": {
                    "quota_notes": "no quota exceeded",
                    "unauthorized_blocks": 0,
                    "tokens_used": 1500,
                },
            })
        )
        res = classify_result(returncode=0, stdout=stdout, stderr="")
        self.assertEqual(res["state"], "awaiting_review")
        self.assertEqual(res["session_id"], "thr-audit")
        self.assertEqual(res["reason"], REASON_TURN_COMPLETED)

    def test_classify_structured_success(self):
        stdout = (
            json.dumps({"type": "session_configured", "session_id": "sess-101", "model": "example-codex-model-a"})
            + "\n"
            + json.dumps({"type": "turn_complete"})
        )
        res = classify_result(returncode=0, stdout=stdout, stderr="")
        self.assertEqual(res["state"], "awaiting_review")
        self.assertEqual(res["session_id"], "sess-101")
        self.assertEqual(res["model_observed"], "example-codex-model-a")
        self.assertEqual(res["reason"], REASON_TURN_COMPLETED)

    def test_classify_model_evidence_absent(self):
        stdout = (
            json.dumps({"type": "session_configured", "session_id": "sess-no-model"})
            + "\n"
            + json.dumps({"type": "turn_complete"})
        )
        res = classify_result(returncode=0, stdout=stdout, stderr="")
        self.assertEqual(res["state"], "awaiting_review")
        self.assertEqual(res["session_id"], "sess-no-model")
        self.assertIsNone(res["model_observed"])

    def test_classify_approval_request_events(self):
        approval_events = [
            {"type": "exec_approval_request", "command": "git push origin main"},
            {"type": "apply_patch_approval_request", "path": "file.py"},
            {"type": "request_permissions", "permissions": ["network"]},
            {"type": "waiting_on_approval", "reason": "Requires review"},
        ]
        for event in approval_events:
            stdout = (
                json.dumps({"type": "session_configured", "session_id": "sess-appr"})
                + "\n"
                + json.dumps(event)
            )
            res = classify_result(returncode=0, stdout=stdout, stderr="")
            self.assertEqual(res["state"], "waiting_on_approval")
            self.assertEqual(res["session_id"], "sess-appr")
            self.assertEqual(res["reason"], REASON_WAITING_ON_APPROVAL)

    def test_classify_approval_in_stderr(self):
        res = classify_result(
            returncode=1,
            stdout=json.dumps({"type": "session_configured", "session_id": "sess-appr-err"}),
            stderr="Action blocked: exec_approval_request required for bash execution",
        )
        self.assertEqual(res["state"], "waiting_on_approval")
        self.assertEqual(res["session_id"], "sess-appr-err")
        self.assertEqual(res["reason"], REASON_WAITING_ON_APPROVAL)

    def test_classify_auth_error_event(self):
        stdout = json.dumps({
            "type": "error",
            "error": {"type": "reauthentication_required", "message": "Please sign in again"},
        })
        res = classify_result(returncode=1, stdout=stdout, stderr="")
        self.assertEqual(res["state"], "auth_required")
        self.assertEqual(res["reason"], REASON_AUTH_REQUIRED)

    def test_classify_auth_error_stderr(self):
        res = classify_result(
            returncode=1,
            stdout="",
            stderr="HTTP 401 Unauthorized: please log in again with codex login",
        )
        self.assertEqual(res["state"], "auth_required")
        self.assertEqual(res["reason"], REASON_AUTH_REQUIRED)

    def test_classify_auth_error_token_expired(self):
        res = classify_result(
            returncode=1,
            stdout="",
            stderr="Error: auth_required - token_expired for current profile",
        )
        self.assertEqual(res["state"], "auth_required")
        self.assertEqual(res["reason"], REASON_AUTH_REQUIRED)

    def test_classify_quota_error_event(self):
        stdout = json.dumps({
            "type": "error",
            "error": {"type": "insufficient_quota", "message": "Rate limit exceeded for tier"},
        })
        res = classify_result(returncode=1, stdout=stdout, stderr="")
        self.assertEqual(res["state"], "quota_exhausted")
        self.assertEqual(res["reason"], REASON_QUOTA_EXHAUSTED)

    def test_classify_quota_error_stderr(self):
        res = classify_result(
            returncode=1,
            stdout="",
            stderr="Error 429 Too Many Requests: usage_limit_reached, out of credits",
        )
        self.assertEqual(res["state"], "quota_exhausted")
        self.assertEqual(res["reason"], REASON_QUOTA_EXHAUSTED)

    def test_classify_timeout_preserves_partial_metadata(self):
        stdout = (
            json.dumps({"type": "session_configured", "session_id": "sess-timeout", "model": "gpt-5.6"})
            + "\n"
            + json.dumps({"type": "item_started"})
        )
        res = classify_result(returncode=None, stdout=stdout, stderr="", timed_out=True)
        self.assertEqual(res["state"], "needs_reconcile")
        self.assertEqual(res["session_id"], "sess-timeout")
        self.assertEqual(res["model_observed"], "gpt-5.6")
        self.assertEqual(res["reason"], REASON_TIMED_OUT)

    def test_classify_malformed_output(self):
        # Completely non-JSON output
        res = classify_result(returncode=0, stdout="This is non-JSON garbage text", stderr="")
        self.assertEqual(res["state"], "failed")
        self.assertEqual(res["reason"], REASON_MALFORMED_OUTPUT)

        # Corrupted / truncated JSON
        res2 = classify_result(returncode=0, stdout='{"type": "session_conf', stderr="")
        self.assertEqual(res2["state"], "failed")
        self.assertEqual(res2["reason"], REASON_MALFORMED_OUTPUT)

    def test_classify_empty_exit_zero(self):
        res1 = classify_result(returncode=0, stdout="", stderr="")
        self.assertEqual(res1["state"], "failed")
        self.assertEqual(res1["reason"], REASON_EMPTY_STDOUT)

        res2 = classify_result(returncode=0, stdout="   \n\t  ", stderr="")
        self.assertEqual(res2["state"], "failed")
        self.assertEqual(res2["reason"], REASON_EMPTY_STDOUT)

    def test_classify_inconsistent_terminal_signals(self):
        # turn_complete present but non-zero exit code
        stdout = (
            json.dumps({"type": "session_configured", "session_id": "sess-inc"})
            + "\n"
            + json.dumps({"type": "turn_complete"})
        )
        res = classify_result(returncode=1, stdout=stdout, stderr="unexpected crash after turn")
        self.assertEqual(res["state"], "needs_reconcile")
        self.assertEqual(res["session_id"], "sess-inc")
        self.assertEqual(res["reason"], REASON_INCONSISTENT_SIGNAL)

        # exit 0 but no terminal success event
        stdout2 = json.dumps({"type": "session_configured", "session_id": "sess-inc2"})
        res2 = classify_result(returncode=0, stdout=stdout2, stderr="")
        self.assertEqual(res2["state"], "needs_reconcile")
        self.assertEqual(res2["session_id"], "sess-inc2")
        self.assertEqual(res2["reason"], REASON_INCONSISTENT_SIGNAL)

    def test_classify_prose_containing_token_or_limit_does_not_false_trigger(self):
        # Non-JSON stdout fails with malformed output, NOT auth_required or quota_exhausted
        stdout = (
            "Ran 12 tests in 0.04s\n"
            "test_token_bucket: ok\n"
            "test_recursion_limit: ok\n"
            "test_token_serializer: ok\n"
        )
        res = classify_result(returncode=0, stdout=stdout, stderr="")
        self.assertNotEqual(res["state"], "auth_required")
        self.assertNotEqual(res["state"], "quota_exhausted")
        self.assertEqual(res["state"], "failed")
        self.assertEqual(res["reason"], REASON_MALFORMED_OUTPUT)

        # Legitimate turn complete with token/limit stats in stderr
        stdout_valid = (
            json.dumps({"type": "session_configured", "session_id": "sess-ok"})
            + "\n"
            + json.dumps({"type": "turn_complete"})
        )
        stderr_stats = "INFO: consumed 1250 tokens; search limit was 50 items"
        res_valid = classify_result(returncode=0, stdout=stdout_valid, stderr=stderr_stats)
        self.assertEqual(res_valid["state"], "awaiting_review")
        self.assertEqual(res_valid["session_id"], "sess-ok")
        self.assertEqual(res_valid["reason"], REASON_TURN_COMPLETED)

    def test_classify_generic_failure(self):
        res = classify_result(
            returncode=2,
            stdout="",
            stderr="fatal: failed to open configuration file",
        )
        self.assertEqual(res["state"], "failed")
        self.assertEqual(res["reason"], REASON_PROCESS_FAILED)
        self.assertNotIn("failed to open configuration file", res["reason"])

    def test_reason_bounding_and_secret_redaction(self):
        long_reason = "error: " + "a" * 500
        res = classify_result(returncode=1, stdout="", stderr=long_reason)
        self.assertEqual(res["reason"], REASON_PROCESS_FAILED)
        self.assertLessEqual(len(res["reason"]), 200)

        secret_stderr = "Unauthorized: Bearer secret_token_123456789 and sk-abcdef1234567890"
        res2 = classify_result(returncode=1, stdout="", stderr=secret_stderr)
        self.assertEqual(res2["reason"], REASON_AUTH_REQUIRED)
        self.assertNotIn("secret_token_123456789", res2["reason"])
        self.assertNotIn("sk-abcdef1234567890", res2["reason"])


if __name__ == "__main__":
    unittest.main()
