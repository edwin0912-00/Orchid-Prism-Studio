"""Unit tests for Orchid-1 Antigravity provider adapter."""
from __future__ import annotations

import json
import unittest

from adapters.antigravity import (
    REASON_AWAITING_REVIEW,
    REASON_EMPTY_STDOUT,
    REASON_MALFORMED_OUTPUT,
    REASON_RECONCILE_REQUIRED,
    REASON_RUN_FAILED,
    REASON_TIMED_OUT,
    REQUIRED_EFFORT,
    VALID_STATES,
    build_command,
    classify_result,
)


class TestBuildCommand(unittest.TestCase):
    """Test validation and command-line construction in build_command."""

    def setUp(self):
        self.executable = "/opt/prism-fixtures/bin/provider-runtime"
        self.workspace = "/tmp/prism-test-project"
        self.prompt_file = "/tmp/prism-prompt.txt"
        self.model = "example-antigravity-model"
        self.effort = REQUIRED_EFFORT

    def test_model_is_explicit_and_safe(self):
        """A configured model is passed through; an empty or unsafe one is rejected."""
        invalid_models = ["", "   ", "model\nother", "model\0other"]
        for model in invalid_models:
            with self.subTest(model=model):
                with self.assertRaises(ValueError):
                    build_command(
                        executable=self.executable,
                        model=model,
                        effort=self.effort,
                        workspace=self.workspace,
                        prompt_file=self.prompt_file,
                    )

    def test_configured_model_is_passed_through(self):
        cmd = build_command(
            executable=self.executable,
            model="custom-configured-model",
            effort=self.effort,
            workspace=self.workspace,
            prompt_file=self.prompt_file,
        )
        self.assertEqual(cmd[cmd.index("--model") + 1], "custom-configured-model")

    def test_strict_effort_pin(self):
        """Effort != 'high' must raise ValueError."""
        invalid_efforts = ["low", "medium", "default", "HIGH", "", "   ", None]
        for effort in invalid_efforts:
            with self.subTest(effort=effort):
                with self.assertRaises(ValueError):
                    build_command(
                        executable=self.executable,
                        model=self.model,
                        effort=effort,  # type: ignore[arg-type]
                        workspace=self.workspace,
                        prompt_file=self.prompt_file,
                    )

    def test_executable_validation(self):
        """Blank or non-string executable must raise ValueError."""
        for exe in ["", "   ", None]:
            with self.subTest(exe=exe):
                with self.assertRaises(ValueError):
                    build_command(
                        executable=exe,  # type: ignore[arg-type]
                        model=self.model,
                        effort=self.effort,
                        workspace=self.workspace,
                        prompt_file=self.prompt_file,
                    )

    def test_workspace_absolute_path_validation(self):
        """Relative workspace path must raise ValueError."""
        for ws in ["relative/path", "./ws", "../ws", "ws", ""]:
            with self.subTest(workspace=ws):
                with self.assertRaises(ValueError):
                    build_command(
                        executable=self.executable,
                        model=self.model,
                        effort=self.effort,
                        workspace=ws,
                        prompt_file=self.prompt_file,
                    )

    def test_prompt_file_absolute_path_validation(self):
        """Relative prompt_file path must raise ValueError."""
        for pf in ["prompt.txt", "./prompt.txt", "../prompt.txt", ""]:
            with self.subTest(prompt_file=pf):
                with self.assertRaises(ValueError):
                    build_command(
                        executable=self.executable,
                        model=self.model,
                        effort=self.effort,
                        workspace=self.workspace,
                        prompt_file=pf,
                    )

    def test_session_id_validation_when_provided(self):
        """Blank session_id when provided must raise ValueError."""
        for sid in ["", "   "]:
            with self.subTest(session_id=sid):
                with self.assertRaises(ValueError):
                    build_command(
                        executable=self.executable,
                        model=self.model,
                        effort=self.effort,
                        workspace=self.workspace,
                        prompt_file=self.prompt_file,
                        session_id=sid,
                    )

    def test_session_id_starting_with_dash_raises_value_error(self):
        """session_id beginning with '-' must raise ValueError to prevent CLI option injection."""
        invalid_session_ids = ["-bad", "--option", "-rf", "  -leading_dash", "-s"]
        for sid in invalid_session_ids:
            with self.subTest(session_id=sid):
                with self.assertRaises(ValueError):
                    build_command(
                        executable=self.executable,
                        model=self.model,
                        effort=self.effort,
                        workspace=self.workspace,
                        prompt_file=self.prompt_file,
                        session_id=sid,
                    )

    def test_input_strings_with_nul_or_newlines_raise_value_error(self):
        """Input strings containing NUL ('\\0') or newlines ('\\n', '\\r') must raise ValueError."""
        bad_controls = ["with\0nul", "with\nnewline", "with\rcarriage"]

        for bad in bad_controls:
            with self.subTest(executable=bad):
                with self.assertRaises(ValueError):
                    build_command(
                        executable=f"/path/{bad}",
                        model=self.model,
                        effort=self.effort,
                        workspace=self.workspace,
                        prompt_file=self.prompt_file,
                    )

            with self.subTest(workspace=bad):
                with self.assertRaises(ValueError):
                    build_command(
                        executable=self.executable,
                        model=self.model,
                        effort=self.effort,
                        workspace=f"/workspace/{bad}",
                        prompt_file=self.prompt_file,
                    )

            with self.subTest(prompt_file=bad):
                with self.assertRaises(ValueError):
                    build_command(
                        executable=self.executable,
                        model=self.model,
                        effort=self.effort,
                        workspace=self.workspace,
                        prompt_file=f"/prompt/{bad}",
                    )

            with self.subTest(session_id=bad):
                with self.assertRaises(ValueError):
                    build_command(
                        executable=self.executable,
                        model=self.model,
                        effort=self.effort,
                        workspace=self.workspace,
                        prompt_file=self.prompt_file,
                        session_id=f"session_{bad}",
                    )

            with self.subTest(model=bad):
                with self.assertRaises(ValueError):
                    build_command(
                        executable=self.executable,
                        model=f"{self.model}{bad}",
                        effort=self.effort,
                        workspace=self.workspace,
                        prompt_file=self.prompt_file,
                    )

            with self.subTest(effort=bad):
                with self.assertRaises(ValueError):
                    build_command(
                        executable=self.executable,
                        model=self.model,
                        effort=f"{self.effort}{bad}",
                        workspace=self.workspace,
                        prompt_file=self.prompt_file,
                    )

    def test_start_command_argv_structure(self):
        """Start command argv has start, --workspace, --prompt-file, --model example-antigravity-model, --agents 1."""
        cmd = build_command(
            executable=self.executable,
            model=self.model,
            effort=self.effort,
            workspace=self.workspace,
            prompt_file=self.prompt_file,
            session_id=None,
        )
        expected = [
            self.executable,
            "start",
            "--workspace",
            self.workspace,
            "--prompt-file",
            self.prompt_file,
            "--model",
            "example-antigravity-model",
            "--agents",
            "1",
        ]
        self.assertEqual(cmd, expected)

    def test_revise_command_argv_structure(self):
        """Revise command argv has revise RUN_ID --prompt-file."""
        cmd = build_command(
            executable=self.executable,
            model=self.model,
            effort=self.effort,
            workspace=self.workspace,
            prompt_file=self.prompt_file,
            session_id="run-orchid-999",
        )
        expected = [
            self.executable,
            "revise",
            "run-orchid-999",
            "--prompt-file",
            self.prompt_file,
        ]
        self.assertEqual(cmd, expected)

    def test_shell_metacharacters_remain_literal(self):
        """Shell metacharacters in paths must remain literal argv elements."""
        tricky_workspace = "/tmp/dir with spaces/$ENV;rm -rf * & | `echo hi`"
        tricky_prompt = "/tmp/prompt with 'quotes' and \"double quotes\"/p.txt"
        cmd = build_command(
            executable=self.executable,
            model=self.model,
            effort=self.effort,
            workspace=tricky_workspace,
            prompt_file=tricky_prompt,
        )
        self.assertIn(tricky_workspace, cmd)
        self.assertIn(tricky_prompt, cmd)
        self.assertEqual(cmd[3], tricky_workspace)
        self.assertEqual(cmd[5], tricky_prompt)


class TestClassifyResult(unittest.TestCase):
    """Test classification of execution outcomes into Orchid states."""

    def test_exact_keys_in_result(self):
        """Returned dictionary must contain exactly the 4 required keys."""
        payload = json.dumps({"status": "completed", "run_id": "r-1"})
        res = classify_result(returncode=0, stdout=payload, stderr="")
        self.assertEqual(
            set(res.keys()),
            {"state", "session_id", "model_observed", "reason"},
        )
        self.assertIn(res["state"], VALID_STATES)

    def test_root_probe_3_completed_result_with_report_is_awaiting_review(self):
        """Probe 3 regression: classify_result must NOT regex scan success output for auth/quota."""
        stdout_json = '{"status":"completed","result":"Implemented unauthorized-error handling and quota exceeded tests."}'
        res = classify_result(returncode=0, stdout=stdout_json, stderr="")
        self.assertEqual(res["state"], "awaiting_review")
        self.assertEqual(res["reason"], REASON_AWAITING_REVIEW)
        self.assertIsNone(res["model_observed"])

    def test_root_probe_4_start_ack_running_reports_no_model_observed(self):
        """Probe 4 regression: start ack requested model must NOT be reported as model_observed."""
        stdout_json = '{"status":"running","model":"example-antigravity-model","run_id":"demo"}'
        res = classify_result(returncode=0, stdout=stdout_json, stderr="")
        self.assertEqual(res["state"], "needs_reconcile")
        self.assertEqual(res["session_id"], "demo")
        self.assertIsNone(res["model_observed"])
        self.assertEqual(res["reason"], REASON_RECONCILE_REQUIRED)

    def test_antigravity_start_ack_running_status(self):
        """Start ack / running status -> needs_reconcile with model_observed=None."""
        for st in ["running", "started", "queued", "ack", "in_progress", "pending"]:
            with self.subTest(status=st):
                payload = json.dumps({
                    "status": st,
                    "model": "example-antigravity-model",
                    "run_id": "run-ack-100",
                })
                res = classify_result(returncode=0, stdout=payload, stderr="")
                self.assertEqual(res["state"], "needs_reconcile")
                self.assertEqual(res["session_id"], "run-ack-100")
                self.assertIsNone(res["model_observed"])
                self.assertEqual(res["reason"], REASON_RECONCILE_REQUIRED)

    def test_structured_terminal_success(self):
        """Structured terminal success -> awaiting_review with fixed bounded reason."""
        for st in ["completed", "awaiting_review", "finished", "success"]:
            with self.subTest(status=st):
                payload = json.dumps({
                    "status": st,
                    "run_id": "run-term-200",
                    "actual_model": "example-antigravity-model",
                    "reason": "All tasks finished cleanly",
                })
                res = classify_result(returncode=0, stdout=payload, stderr="")
                self.assertEqual(res["state"], "awaiting_review")
                self.assertEqual(res["session_id"], "run-term-200")
                self.assertEqual(res["model_observed"], "example-antigravity-model")
                self.assertEqual(res["reason"], REASON_AWAITING_REVIEW)

    def test_inconsistent_terminal_signal_fails(self):
        """Structured success with non-zero returncode -> failed."""
        payload = json.dumps({"status": "completed", "run_id": "run-err-1"})
        res = classify_result(returncode=1, stdout=payload, stderr="")
        self.assertEqual(res["state"], "failed")
        self.assertEqual(res["reason"], REASON_RUN_FAILED)

    def test_permission_denial_and_approval_status(self):
        """Permission denial / approval status -> waiting_on_approval."""
        payload = json.dumps({"status": "permission_denied", "run_id": "run-perm-1"})
        res = classify_result(returncode=1, stdout=payload, stderr="")
        self.assertEqual(res["state"], "waiting_on_approval")
        self.assertEqual(res["session_id"], "run-perm-1")

        payload2 = json.dumps({"status": "waiting_on_approval", "run_id": "run-perm-2"})
        res2 = classify_result(returncode=0, stdout=payload2, stderr="")
        self.assertEqual(res2["state"], "waiting_on_approval")

        # Stderr text when failing
        res3 = classify_result(
            returncode=1,
            stdout="",
            stderr="Error: permission denied. User approval required before write.",
        )
        self.assertEqual(res3["state"], "waiting_on_approval")

    def test_auth_error_classification(self):
        """Auth errors -> auth_required."""
        # HTTP 401 in JSON error payload
        payload = json.dumps({"code": 401, "error": "Unauthorized", "run_id": "run-auth-1"})
        res = classify_result(returncode=1, stdout=payload, stderr="")
        self.assertEqual(res["state"], "auth_required")
        self.assertEqual(res["session_id"], "run-auth-1")

        # Auth patterns in failing stderr
        auth_stderrs = [
            "HTTP 401 Unauthorized: token expired",
            "Authentication failure: invalid token provided",
            "Error: login required to access resource",
            "Please log in using agy auth login",
            "Token has expired. Re-authenticate to continue.",
            "Invalid API key detected",
        ]
        for err in auth_stderrs:
            with self.subTest(err=err):
                res = classify_result(returncode=1, stdout="", stderr=err)
                self.assertEqual(res["state"], "auth_required")

    def test_quota_error_classification(self):
        """Quota errors -> quota_exhausted."""
        # HTTP 429 in JSON error payload
        payload = json.dumps({"code": 429, "error": "Rate limit exceeded", "run_id": "run-quota-1"})
        res = classify_result(returncode=1, stdout=payload, stderr="")
        self.assertEqual(res["state"], "quota_exhausted")
        self.assertEqual(res["session_id"], "run-quota-1")

        # Quota patterns in failing stderr
        quota_stderrs = [
            "HTTP 429 Too Many Requests: quota exceeded",
            "Error: quota exhausted for current billing cycle",
            "Rate limit exceeded: 60 requests per minute allowed",
            "Resource exhausted: out of quota for example-antigravity-model",
            "Insufficient quota to complete request",
        ]
        for err in quota_stderrs:
            with self.subTest(err=err):
                res = classify_result(returncode=1, stdout="", stderr=err)
                self.assertEqual(res["state"], "quota_exhausted")

    def test_timeout_classification(self):
        """Timeout -> needs_reconcile even with partial data."""
        # Timeout with empty output
        res1 = classify_result(returncode=None, stdout="", stderr="", timed_out=True)
        self.assertEqual(res1["state"], "needs_reconcile")
        self.assertIsNone(res1["session_id"])
        self.assertIsNone(res1["model_observed"])
        self.assertEqual(res1["reason"], REASON_TIMED_OUT)

        # Timeout with partial start ack output (status=running) -> model_observed must be None
        partial_stdout = json.dumps({
            "status": "running",
            "run_id": "run-timeout-500",
            "model": "example-antigravity-model",
        })
        res2 = classify_result(
            returncode=None,
            stdout=partial_stdout,
            stderr="execution interrupted by timer",
            timed_out=True,
        )
        self.assertEqual(res2["state"], "needs_reconcile")
        self.assertEqual(res2["session_id"], "run-timeout-500")
        self.assertIsNone(res2["model_observed"])
        self.assertEqual(res2["reason"], REASON_TIMED_OUT)

        # Timeout with explicit response model_observed field
        partial_stdout_explicit = json.dumps({
            "status": "completed",
            "run_id": "run-timeout-501",
            "model_observed": "example-antigravity-model",
        })
        res3 = classify_result(
            returncode=None,
            stdout=partial_stdout_explicit,
            stderr="execution interrupted by timer",
            timed_out=True,
        )
        self.assertEqual(res3["state"], "needs_reconcile")
        self.assertEqual(res3["session_id"], "run-timeout-501")
        self.assertEqual(res3["model_observed"], "example-antigravity-model")
        self.assertEqual(res3["reason"], REASON_TIMED_OUT)

    def test_strict_json_malformed_text_with_success_substring_fails(self):
        """Strict JSON: malformed text with success substring must not pass."""
        malformed_inputs = [
            'bad prefix {"status":"completed"}',
            '{"status":"completed"} bad suffix',
            'random text {"status":"completed"} more text',
            '{"status":"completed"}\ncorrupted line',
            'corrupted line\n{"status":"completed"}',
            '{"status": "completed"',
            'Plain text log without json',
        ]
        for bad_stdout in malformed_inputs:
            with self.subTest(stdout=bad_stdout):
                res = classify_result(returncode=0, stdout=bad_stdout, stderr="")
                self.assertEqual(res["state"], "failed")
                self.assertEqual(res["reason"], REASON_MALFORMED_OUTPUT)

    def test_empty_stdout_on_exit_zero(self):
        """Empty or whitespace stdout with returncode 0 -> failed with REASON_EMPTY_STDOUT."""
        for empty_out in ["", "   ", "\n\t  \n"]:
            with self.subTest(stdout=empty_out):
                res = classify_result(returncode=0, stdout=empty_out, stderr="")
                self.assertEqual(res["state"], "failed")
                self.assertEqual(res["reason"], REASON_EMPTY_STDOUT)

    def test_model_evidence_absent_sets_none(self):
        """When output does not explicitly observe a model, model_observed is None."""
        payload = json.dumps({"status": "completed", "run_id": "run-no-model"})
        res = classify_result(returncode=0, stdout=payload, stderr="")
        self.assertIsNone(res["model_observed"])

    def test_model_evidence_observed_via_model_observed_field(self):
        """Explicit model_observed or actual_model field is extracted."""
        payload = json.dumps({
            "status": "completed",
            "run_id": "run-explicit-model",
            "model_observed": "example-antigravity-model",
        })
        res = classify_result(returncode=0, stdout=payload, stderr="")
        self.assertEqual(res["model_observed"], "example-antigravity-model")

        payload2 = json.dumps({
            "status": "completed",
            "run_id": "run-actual-model",
            "actual_model": "example-antigravity-model",
        })
        res2 = classify_result(returncode=0, stdout=payload2, stderr="")
        self.assertEqual(res2["model_observed"], "example-antigravity-model")

    def test_ordinary_prose_containing_token_or_limit(self):
        """Ordinary prose/test output containing words 'token' or 'limit' does NOT trigger auth/quota states."""
        payload = json.dumps({
            "status": "completed",
            "run_id": "run-tokens-1",
            "message": "Processed 1500 tokens. The upper limit of batch processing was respected.",
        })
        res1 = classify_result(
            returncode=0,
            stdout=payload,
            stderr="Token counter test completed. Memory limit verified.",
        )
        self.assertEqual(res1["state"], "awaiting_review")
        self.assertNotEqual(res1["state"], "auth_required")
        self.assertNotEqual(res1["state"], "quota_exhausted")

        # Prose in non-zero failure without auth/quota triggers
        res2 = classify_result(
            returncode=1,
            stdout="Syntax error: invalid token '+' at index 42",
            stderr="Exceeded recursion depth limit in AST parser",
        )
        self.assertEqual(res2["state"], "failed")
        self.assertNotEqual(res2["state"], "auth_required")
        self.assertNotEqual(res2["state"], "quota_exhausted")

    def test_jsonl_event_stream_parsing(self):
        """JSON Lines (JSONL) multi-event streaming properly resolves terminal status."""
        jsonl = (
            '{"type": "init", "run_id": "run-jsonl-1"}\n'
            '{"type": "status", "status": "running"}\n'
            '{"type": "result", "status": "completed", "actual_model": "example-antigravity-model"}\n'
        )
        res = classify_result(returncode=0, stdout=jsonl, stderr="")
        self.assertEqual(res["state"], "awaiting_review")
        self.assertEqual(res["session_id"], "run-jsonl-1")
        self.assertEqual(res["model_observed"], "example-antigravity-model")
        self.assertEqual(res["reason"], REASON_AWAITING_REVIEW)

    def test_fixed_bounded_reasons_no_raw_stdout_copied(self):
        """Reasons are fixed bounded strings and do NOT copy raw stdout or leak secrets."""
        secret_msg = "Error with key sk-abcdef1234567890abcdef and Bearer 1234567890abcdef12345678" + "x" * 200
        payload = json.dumps({"status": "failed", "error": secret_msg})
        res = classify_result(returncode=1, stdout=payload, stderr="")
        self.assertEqual(res["state"], "failed")
        self.assertEqual(res["reason"], REASON_RUN_FAILED)
        self.assertNotIn("sk-abcdef", res["reason"])
        self.assertNotIn("Bearer", res["reason"])
        self.assertLessEqual(len(res["reason"]), 120)


if __name__ == "__main__":
    unittest.main()
