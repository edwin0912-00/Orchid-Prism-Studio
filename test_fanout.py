"""Comprehensive tests for P08 fanout contract manifest planner (fanout.py).

Verifies all contract specifications:
- Valid 100-task 5x20 manifest and ready_for_live criteria
- Fewer tasks handling and structured blockers
- Dependencies (DAG) and cycle detection
- Ownership collisions (duplicate paths, parent/child overlaps)
- Noncanonical paths (.git, traversal, absolute, trailing slashes, symlinks)
- Malicious and malformed prompts (NUL bytes, control characters, oversize >16 KiB)
- Shell-injection and list-rejection in checks
- Model and lane/worker bounds
- Deterministic manifest generation and JSON stability
- Dry-run validate_manifest with zero subprocess execution
- Pure offline boundary: zero subprocess, network, or provider execution
"""

from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import urllib.request

import fanout


class TestFanoutContract(unittest.TestCase):
    """Test suite for fanout.py manifest planning and validation."""

    def setUp(self) -> None:
        self._model_env = patch.dict(os.environ, {"PRISM_ANTIGRAVITY_MODEL": "example-antigravity-model"})
        self._model_env.start()
        # Create a canonical temporary workspace directory
        self._temp_dir = tempfile.TemporaryDirectory()
        self.workspace = Path(self._temp_dir.name).resolve()
        # On macOS, ensure canonical path without /var symlink
        self.canonical_ws = Path(os.path.realpath(str(self.workspace)))

    def tearDown(self) -> None:
        self._temp_dir.cleanup()
        self._model_env.stop()

    def _make_valid_task(
        self,
        task_id: str,
        owned_file: str | None = None,
        depends_on: list[str] | None = None,
        checks: list[list[str]] | None = None,
        **kwargs,
    ) -> dict:
        """Helper to create a valid task record."""
        target_file = owned_file or f"pkg/{task_id}.py"
        task = {
            "id": task_id,
            "prompt": f"Implement module for {task_id}",
            "owned_paths": [target_file],
            "checks": checks if checks is not None else [["python3", "-m", "unittest", f"test_{task_id}.py"]],
            "depends_on": depends_on or [],
        }
        task.update(kwargs)
        return task

    # =========================================================================
    # 1. Valid 100-task 5x20 Manifest
    # =========================================================================

    def test_valid_100_task_5x20_manifest(self) -> None:
        """Valid 100-task 5x20 manifest produces ready_for_live=True with 0 blockers."""
        tasks = [
            self._make_valid_task(f"task_{idx:03d}", f"src/module_{idx:03d}.py")
            for idx in range(100)
        ]
        manifest = fanout.build_fanout_manifest(
            workspace=self.canonical_ws,
            tasks=tasks,
            requested_lanes=5,
            workers_per_lane=20,
            model="example-antigravity-model",
            max_parallel=None,
            timeout_seconds=900,
        )

        # Core assertions
        self.assertEqual(manifest["workspace"], str(self.canonical_ws))
        self.assertEqual(manifest["model"], "example-antigravity-model")
        self.assertEqual(manifest["max_parallel"], 5)
        self.assertEqual(manifest["max_attempts"], 3)
        self.assertEqual(manifest["timeout_seconds"], 900)
        self.assertEqual(manifest["simulation"], True)
        self.assertEqual(manifest["live_census_claim"], False)
        self.assertEqual(manifest["ready_for_live"], True)
        self.assertEqual(manifest["blockers"], [])
        self.assertEqual(
            manifest["requested"],
            {"lanes": 5, "workers_per_lane": 20, "target_workers": 100},
        )
        self.assertEqual(len(manifest["tasks"]), 100)

        # Verify task fields
        for t in manifest["tasks"]:
            self.assertIn("id", t)
            self.assertIn("prompt", t)
            self.assertIn("owned_paths", t)
            self.assertIn("checks", t)
            self.assertIn("depends_on", t)
            self.assertIn("lane", t)
            self.assertIn("model", t)
            self.assertIn("timeout_seconds", t)
            self.assertIn("max_attempts", t)
            self.assertIn(t["lane"], {1, 2, 3, 4, 5})
            self.assertEqual(t["model"], "example-antigravity-model")
            self.assertEqual(t["timeout_seconds"], 900)
            self.assertEqual(t["max_attempts"], 3)

        # Verify launch instructions are textual commands
        self.assertIsInstance(manifest["launch_instructions"], list)
        self.assertGreater(len(manifest["launch_instructions"]), 0)
        for inst in manifest["launch_instructions"]:
            self.assertIsInstance(inst, str)
            self.assertFalse(inst.startswith("\0"))

        # Verify dry-run validate_manifest passes
        self.assertTrue(fanout.validate_manifest(manifest))

    def test_valid_manifest_custom_parallel_and_timeout(self) -> None:
        """Manifest respects explicit max_parallel and timeout_seconds."""
        tasks = [self._make_valid_task(f"t_{i:02d}", f"p_{i:02d}.py") for i in range(4)]
        manifest = fanout.build_fanout_manifest(
            workspace=self.canonical_ws,
            tasks=tasks,
            requested_lanes=2,
            workers_per_lane=2,
            max_parallel=1,
            timeout_seconds=300,
        )
        self.assertEqual(manifest["max_parallel"], 1)
        self.assertEqual(manifest["timeout_seconds"], 300)
        self.assertEqual(manifest["ready_for_live"], True)
        self.assertTrue(fanout.validate_manifest(manifest))

    # =========================================================================
    # 2. Fewer Tasks & Ready-for-Live Criteria
    # =========================================================================

    def test_fewer_tasks_ready_for_live_false_with_blockers(self) -> None:
        """Fewer tasks than requested_lanes * workers_per_lane yields ready_for_live=False."""
        # 50 tasks for a 5x20 (100 target) fanout
        tasks = [self._make_valid_task(f"t_{i:03d}", f"f_{i:03d}.py") for i in range(50)]
        manifest = fanout.build_fanout_manifest(
            workspace=self.canonical_ws,
            tasks=tasks,
            requested_lanes=5,
            workers_per_lane=20,
        )
        self.assertFalse(manifest["ready_for_live"])
        self.assertGreater(len(manifest["blockers"]), 0)
        self.assertTrue(any("Task count (50)" in b for b in manifest["blockers"]))
        self.assertTrue(fanout.validate_manifest(manifest))

    def test_more_tasks_ready_for_live_false_with_blockers(self) -> None:
        """More tasks than requested target also yields ready_for_live=False."""
        tasks = [self._make_valid_task(f"t_{i:03d}", f"f_{i:03d}.py") for i in range(101)]
        manifest = fanout.build_fanout_manifest(
            workspace=self.canonical_ws,
            tasks=tasks,
            requested_lanes=5,
            workers_per_lane=20,
        )
        self.assertFalse(manifest["ready_for_live"])
        self.assertTrue(any("Task count (101)" in b for b in manifest["blockers"]))
        self.assertTrue(fanout.validate_manifest(manifest))

    def test_declared_resource_conflict_yields_blockers(self) -> None:
        """Task declaring a resource conflict sets ready_for_live=False with blockers."""
        tasks = [self._make_valid_task(f"t_{i:02d}", f"f_{i:02d}.py") for i in range(4)]
        tasks[1]["resource_conflict"] = True
        manifest = fanout.build_fanout_manifest(
            workspace=self.canonical_ws,
            tasks=tasks,
            requested_lanes=2,
            workers_per_lane=2,
        )
        self.assertFalse(manifest["ready_for_live"])
        self.assertTrue(any("resource conflicts" in b for b in manifest["blockers"]))
        self.assertTrue(fanout.validate_manifest(manifest))

    # =========================================================================
    # 3. Dependencies and Cycles
    # =========================================================================

    def test_dependencies_block_ready_for_live_in_valid_dag(self) -> None:
        """Tasks with dependencies form a valid DAG but block live 5x20 fanout readiness."""
        tasks = [self._make_valid_task(f"t_{i:02d}", f"f_{i:02d}.py") for i in range(4)]
        # t_01 depends on t_00
        tasks[1]["depends_on"] = ["t_00"]
        manifest = fanout.build_fanout_manifest(
            workspace=self.canonical_ws,
            tasks=tasks,
            requested_lanes=2,
            workers_per_lane=2,
        )
        self.assertFalse(manifest["ready_for_live"])
        self.assertTrue(any("Tasks have dependencies" in b for b in manifest["blockers"]))
        self.assertTrue(fanout.validate_manifest(manifest))

    def test_self_dependency_raises_value_error(self) -> None:
        """Task depending on itself raises ValueError."""
        tasks = [self._make_valid_task("t_01", depends_on=["t_01"])]
        with self.assertRaises(ValueError) as ctx:
            fanout.build_fanout_manifest(self.canonical_ws, tasks, requested_lanes=1, workers_per_lane=1)
        self.assertIn("cannot depend on itself", str(ctx.exception))

    def test_unknown_dependency_raises_value_error(self) -> None:
        """Dependency on non-existent task ID raises ValueError."""
        tasks = [self._make_valid_task("t_01", depends_on=["t_missing"])]
        with self.assertRaises(ValueError) as ctx:
            fanout.build_fanout_manifest(self.canonical_ws, tasks, requested_lanes=1, workers_per_lane=1)
        self.assertIn("unknown task ID", str(ctx.exception))

    def test_direct_2_task_cycle_raises_value_error(self) -> None:
        """Direct circular dependency (A -> B -> A) raises ValueError."""
        tasks = [
            self._make_valid_task("t_01", "a.py", depends_on=["t_02"]),
            self._make_valid_task("t_02", "b.py", depends_on=["t_01"]),
        ]
        with self.assertRaises(ValueError) as ctx:
            fanout.build_fanout_manifest(self.canonical_ws, tasks, requested_lanes=1, workers_per_lane=2)
        self.assertIn("cyclic dependency detected", str(ctx.exception))

    def test_transitive_3_task_cycle_raises_value_error(self) -> None:
        """Transitive circular dependency (A -> B -> C -> A) raises ValueError."""
        tasks = [
            self._make_valid_task("t_01", "a.py", depends_on=["t_02"]),
            self._make_valid_task("t_02", "b.py", depends_on=["t_03"]),
            self._make_valid_task("t_03", "c.py", depends_on=["t_01"]),
        ]
        with self.assertRaises(ValueError) as ctx:
            fanout.build_fanout_manifest(self.canonical_ws, tasks, requested_lanes=1, workers_per_lane=3)
        self.assertIn("cyclic dependency detected", str(ctx.exception))

    def test_duplicate_dependency_id_raises_value_error(self) -> None:
        """Duplicate dependency ID in depends_on raises ValueError."""
        tasks = [
            self._make_valid_task("t_00", "a.py"),
            self._make_valid_task("t_01", "b.py", depends_on=["t_00", "t_00"]),
        ]
        with self.assertRaises(ValueError) as ctx:
            fanout.build_fanout_manifest(self.canonical_ws, tasks, requested_lanes=1, workers_per_lane=2)
        self.assertIn("duplicate dependency", str(ctx.exception))

    # =========================================================================
    # 4. Ownership Collisions
    # =========================================================================

    def test_duplicate_path_in_single_task_raises_value_error(self) -> None:
        """Duplicate path inside the same task owned_paths raises ValueError."""
        task = self._make_valid_task("t_01")
        task["owned_paths"] = ["src/file.py", "src/file.py"]
        with self.assertRaises(ValueError) as ctx:
            fanout.build_fanout_manifest(self.canonical_ws, [task], requested_lanes=1, workers_per_lane=1)
        self.assertIn("duplicate owned path", str(ctx.exception))

    def test_duplicate_path_across_tasks_raises_value_error(self) -> None:
        """Identical path claimed by two tasks raises ValueError."""
        tasks = [
            self._make_valid_task("t_01", "shared/core.py"),
            self._make_valid_task("t_02", "shared/core.py"),
        ]
        with self.assertRaises(ValueError) as ctx:
            fanout.build_fanout_manifest(self.canonical_ws, tasks, requested_lanes=1, workers_per_lane=2)
        self.assertIn("overlapping path ownership", str(ctx.exception))

    def test_parent_child_collision_raises_value_error(self) -> None:
        """Parent directory claimed by one task and child by another raises ValueError."""
        tasks = [
            self._make_valid_task("t_01", "src/models"),
            self._make_valid_task("t_02", "src/models/user.py"),
        ]
        with self.assertRaises(ValueError) as ctx:
            fanout.build_fanout_manifest(self.canonical_ws, tasks, requested_lanes=1, workers_per_lane=2)
        self.assertIn("overlapping parent/child ownership", str(ctx.exception))

    def test_child_parent_collision_reversed_raises_value_error(self) -> None:
        """Child file claimed first, then parent directory raises ValueError."""
        tasks = [
            self._make_valid_task("t_01", "src/models/user.py"),
            self._make_valid_task("t_02", "src/models"),
        ]
        with self.assertRaises(ValueError) as ctx:
            fanout.build_fanout_manifest(self.canonical_ws, tasks, requested_lanes=1, workers_per_lane=2)
        self.assertIn("overlapping parent/child ownership", str(ctx.exception))

    def test_empty_owned_paths_raises_value_error(self) -> None:
        """Empty owned_paths list raises ValueError."""
        task = self._make_valid_task("t_01")
        task["owned_paths"] = []
        with self.assertRaises(ValueError) as ctx:
            fanout.build_fanout_manifest(self.canonical_ws, [task], requested_lanes=1, workers_per_lane=1)
        self.assertIn("owned_paths cannot be empty", str(ctx.exception))

    # =========================================================================
    # 5. Noncanonical Paths (.git, traversal, absolute)
    # =========================================================================

    def test_rejects_malicious_and_traversal_paths(self) -> None:
        """Rejects relative traversal (..), dot segments, .git components, and absolute paths."""
        bad_paths = [
            "../outside.py",
            "src/../../outside.py",
            "..",
            ".",
            "src/.",
            "src/./sub.py",
            "src/../sub.py",
            ".git",
            ".git/config",
            "src/.git/HEAD",
            "/etc/passwd",
            "/tmp/file.py",
            "C:\\windows\\file.py",
            "src/\0/file.py",
            "src/\n/file.py",
            "",
            "   ",
        ]
        for bad in bad_paths:
            with self.subTest(bad_path=bad):
                task = self._make_valid_task("t_bad")
                task["owned_paths"] = [bad]
                with self.assertRaises(ValueError):
                    fanout.build_fanout_manifest(self.canonical_ws, [task], requested_lanes=1, workers_per_lane=1)

    def test_workspace_canonical_validation(self) -> None:
        """Workspace must be an existing canonical absolute directory."""
        # Non-existent directory
        with self.assertRaises(ValueError):
            fanout.build_fanout_manifest(
                self.canonical_ws / "does_not_exist",
                [self._make_valid_task("t1")],
                requested_lanes=1,
            )

        # Relative path
        with self.assertRaises(ValueError):
            fanout.build_fanout_manifest(
                "./relative_path",
                [self._make_valid_task("t1")],
                requested_lanes=1,
            )

        # Trailing slash
        with self.assertRaises(ValueError):
            fanout.build_fanout_manifest(
                str(self.canonical_ws) + "/",
                [self._make_valid_task("t1")],
                requested_lanes=1,
            )

        # Non-directory (regular file)
        regular_file = self.canonical_ws / "regular.txt"
        regular_file.write_text("content", encoding="utf-8")
        with self.assertRaises(ValueError):
            fanout.build_fanout_manifest(
                regular_file,
                [self._make_valid_task("t1")],
                requested_lanes=1,
            )

        # NUL byte in workspace
        with self.assertRaises(ValueError):
            fanout.build_fanout_manifest(
                f"{self.canonical_ws}\0evil",
                [self._make_valid_task("t1")],
                requested_lanes=1,
            )

    # =========================================================================
    # 6. Malicious and Malformed Prompts
    # =========================================================================

    def test_prompt_with_nul_byte_raises_value_error(self) -> None:
        """Prompt containing NUL byte raises ValueError."""
        task = self._make_valid_task("t_01")
        task["prompt"] = "Valid prompt with \0 NUL character"
        with self.assertRaises(ValueError) as ctx:
            fanout.build_fanout_manifest(self.canonical_ws, [task], requested_lanes=1, workers_per_lane=1)
        self.assertIn("NUL", str(ctx.exception))

    def test_prompt_with_forbidden_control_characters_raises_value_error(self) -> None:
        """Prompt containing ASCII control characters (e.g. ANSI escape, bell) raises ValueError."""
        for control_char in ("\x1b", "\x07", "\x08", "\x00"):
            with self.subTest(char=ord(control_char)):
                task = self._make_valid_task("t_01")
                task["prompt"] = f"Prompt with control {control_char} character"
                with self.assertRaises(ValueError) as ctx:
                    fanout.build_fanout_manifest(self.canonical_ws, [task], requested_lanes=1, workers_per_lane=1)
                self.assertTrue("control character" in str(ctx.exception) or "NUL" in str(ctx.exception))

    def test_oversize_prompt_exceeding_16kib_raises_value_error(self) -> None:
        """Prompt exceeding 16 KiB (16384 bytes) raises ValueError."""
        task = self._make_valid_task("t_01")
        task["prompt"] = "x" * 16385
        with self.assertRaises(ValueError) as ctx:
            fanout.build_fanout_manifest(self.canonical_ws, [task], requested_lanes=1, workers_per_lane=1)
        self.assertIn("exceeds 16 KiB limit", str(ctx.exception))

    def test_prompt_at_boundary_16kib_succeeds(self) -> None:
        """Prompt exactly 16384 bytes succeeds."""
        task = self._make_valid_task("t_01")
        task["prompt"] = "x" * 16384
        manifest = fanout.build_fanout_manifest(self.canonical_ws, [task], requested_lanes=1, workers_per_lane=1)
        self.assertEqual(len(manifest["tasks"]), 1)

    def test_empty_or_whitespace_prompt_raises_value_error(self) -> None:
        """Empty or whitespace-only prompt raises ValueError."""
        for empty_val in ("", "   ", "\n\t  \n"):
            with self.subTest(val=repr(empty_val)):
                task = self._make_valid_task("t_01")
                task["prompt"] = empty_val
                with self.assertRaises(ValueError):
                    fanout.build_fanout_manifest(self.canonical_ws, [task], requested_lanes=1, workers_per_lane=1)

    # =========================================================================
    # 7. Shell-Injection & List-Rejection in Checks
    # =========================================================================

    def test_checks_as_shell_string_raises_value_error(self) -> None:
        """Passing checks as a string (shell command string) raises ValueError."""
        task = self._make_valid_task("t_01")
        task["checks"] = "pytest tests/test_module.py"
        with self.assertRaises(ValueError) as ctx:
            fanout.build_fanout_manifest(self.canonical_ws, [task], requested_lanes=1, workers_per_lane=1)
        self.assertIn("never a shell string", str(ctx.exception))

    def test_checks_as_list_of_strings_raises_value_error(self) -> None:
        """Passing checks as a list of strings instead of list of argv arrays raises ValueError."""
        task = self._make_valid_task("t_01")
        task["checks"] = ["pytest", "tests/"]
        with self.assertRaises(ValueError) as ctx:
            fanout.build_fanout_manifest(self.canonical_ws, [task], requested_lanes=1, workers_per_lane=1)
        self.assertIn("must be an argv array (list of strings)", str(ctx.exception))

    def test_checks_shell_interpreters_strictly_forbidden(self) -> None:
        """Direct invocation of shell interpreters (sh, bash, zsh, etc.) raises ValueError."""
        for interp in ("sh", "/bin/sh", "bash", "/bin/bash", "zsh", "dash"):
            with self.subTest(interp=interp):
                task = self._make_valid_task("t_01")
                task["checks"] = [[interp, "-c", "pytest tests/"]]
                with self.assertRaises(ValueError) as ctx:
                    fanout.build_fanout_manifest(self.canonical_ws, [task], requested_lanes=1, workers_per_lane=1)
                self.assertTrue(
                    "shell interpreter" in str(ctx.exception) or "shell evaluation flag" in str(ctx.exception)
                )

    def test_checks_shell_metacharacters_injection_raises_value_error(self) -> None:
        """Unquoted shell metacharacters (;, |, &&, ||, `, $(...)) in argv raise ValueError."""
        injections = [
            ["pytest; rm -rf /"],
            ["cat", "file | grep pass"],
            ["echo", "`whoami`"],
            ["echo", "$(whoami)"],
            ["test", "&&", "evil"],
        ]
        for inj in injections:
            with self.subTest(inj=inj):
                task = self._make_valid_task("t_01")
                task["checks"] = [inj]
                with self.assertRaises(ValueError) as ctx:
                    fanout.build_fanout_manifest(self.canonical_ws, [task], requested_lanes=1, workers_per_lane=1)
                self.assertIn("shell injection characters", str(ctx.exception))

    def test_checks_option_injection_on_executable_raises_value_error(self) -> None:
        """Executable starting with '-' (option injection) raises ValueError."""
        task = self._make_valid_task("t_01")
        task["checks"] = [["--version", "arg"]]
        with self.assertRaises(ValueError) as ctx:
            fanout.build_fanout_manifest(self.canonical_ws, [task], requested_lanes=1, workers_per_lane=1)
        self.assertIn("executable cannot start with '-'", str(ctx.exception))

    # =========================================================================
    # 8. Model and Lane Bounds
    # =========================================================================

    def test_model_must_be_explicit_and_safe(self) -> None:
        """Model configuration accepts arbitrary safe IDs and rejects empty/control input."""
        tasks = [self._make_valid_task("t_01")]
        for bad_model in ("", "   ", "model\nother", "model\0other"):
            with self.subTest(model=bad_model):
                with self.assertRaises(ValueError) as ctx:
                    fanout.build_fanout_manifest(
                        self.canonical_ws, tasks, requested_lanes=1, workers_per_lane=1, model=bad_model
                    )
                self.assertIn("configured", str(ctx.exception))
        with patch.dict(os.environ, {"PRISM_ANTIGRAVITY_MODEL": ""}):
            with self.assertRaises(ValueError):
                fanout.build_fanout_manifest(
                    self.canonical_ws, tasks, requested_lanes=1, workers_per_lane=1, model=None
                )

    def test_requested_lanes_bounds(self) -> None:
        """requested_lanes must be strict int 1..5."""
        tasks = [self._make_valid_task("t_01")]
        for bad_lanes in (0, 6, -1, 10, "1", 2.0, True, False):
            with self.subTest(lanes=bad_lanes):
                with self.assertRaises(ValueError):
                    fanout.build_fanout_manifest(
                        self.canonical_ws, tasks, requested_lanes=bad_lanes, workers_per_lane=1
                    )

    def test_workers_per_lane_bounds(self) -> None:
        """workers_per_lane must be strict int 1..20."""
        tasks = [self._make_valid_task("t_01")]
        for bad_workers in (0, 21, -1, 100, "20", 5.0, True, False):
            with self.subTest(workers=bad_workers):
                with self.assertRaises(ValueError):
                    fanout.build_fanout_manifest(
                        self.canonical_ws, tasks, requested_lanes=1, workers_per_lane=bad_workers
                    )

    def test_max_parallel_bounds(self) -> None:
        """max_parallel must be strict int 1..requested_lanes."""
        tasks = [self._make_valid_task("t_01")]
        # requested_lanes = 3 -> valid max_parallel is 1..3
        for bad_parallel in (0, 4, -1, "2", 1.5, True):
            with self.subTest(parallel=bad_parallel):
                with self.assertRaises(ValueError):
                    fanout.build_fanout_manifest(
                        self.canonical_ws, tasks, requested_lanes=3, workers_per_lane=1, max_parallel=bad_parallel
                    )

    def test_timeout_seconds_bounds(self) -> None:
        """timeout_seconds must be a positive strict int."""
        tasks = [self._make_valid_task("t_01")]
        for bad_timeout in (0, -100, "900", 30.5, True, False):
            with self.subTest(timeout=bad_timeout):
                with self.assertRaises(ValueError):
                    fanout.build_fanout_manifest(
                        self.canonical_ws, tasks, requested_lanes=1, workers_per_lane=1, timeout_seconds=bad_timeout
                    )

    # =========================================================================
    # 9. Conservative Task IDs
    # =========================================================================

    def test_task_conservative_id_validation(self) -> None:
        """Task ID must be 1-64 alphanumeric, '_', '-'; no leading '-' or NUL."""
        bad_ids = [
            "-leading-hyphen",
            "with space",
            "with$dollar",
            "with!bang",
            "with\0nul",
            "",
            "   ",
            "x" * 65,
        ]
        for bad in bad_ids:
            with self.subTest(bad_id=bad):
                task = self._make_valid_task("dummy")
                task["id"] = bad
                with self.assertRaises(ValueError):
                    fanout.build_fanout_manifest(self.canonical_ws, [task], requested_lanes=1, workers_per_lane=1)

    def test_duplicate_task_ids_rejected(self) -> None:
        """Duplicate task IDs across input list raise ValueError."""
        tasks = [
            self._make_valid_task("task_same", "file1.py"),
            self._make_valid_task("task_same", "file2.py"),
        ]
        with self.assertRaises(ValueError) as ctx:
            fanout.build_fanout_manifest(self.canonical_ws, tasks, requested_lanes=1, workers_per_lane=2)
        self.assertIn("Duplicate task id", str(ctx.exception))

    # =========================================================================
    # 10. Deterministic Manifest Generation
    # =========================================================================

    def test_deterministic_manifest_ordering(self) -> None:
        """Manifest generation produces identical deterministic output regardless of task input order."""
        t1 = self._make_valid_task("alpha", "alpha.py")
        t2 = self._make_valid_task("beta", "beta.py")
        t3 = self._make_valid_task("gamma", "gamma.py")

        m1 = fanout.build_fanout_manifest(self.canonical_ws, [t1, t2, t3], requested_lanes=3, workers_per_lane=1)
        m2 = fanout.build_fanout_manifest(self.canonical_ws, [t3, t1, t2], requested_lanes=3, workers_per_lane=1)
        m3 = fanout.build_fanout_manifest(self.canonical_ws, [t2, t3, t1], requested_lanes=3, workers_per_lane=1)

        # JSON serialization must be byte-for-byte identical
        json1 = json.dumps(m1, sort_keys=True)
        json2 = json.dumps(m2, sort_keys=True)
        json3 = json.dumps(m3, sort_keys=True)
        self.assertEqual(json1, json2)
        self.assertEqual(json2, json3)

        # Task order must always be sorted by id
        self.assertEqual([t["id"] for t in m1["tasks"]], ["alpha", "beta", "gamma"])

    # =========================================================================
    # 11. Dry-Run validate_manifest
    # =========================================================================

    def test_validate_manifest_accepts_valid_and_rejects_tampered(self) -> None:
        """validate_manifest validates structure, ready_for_live consistency, and catches tampering."""
        tasks = [self._make_valid_task(f"t_{i:02d}", f"f_{i:02d}.py") for i in range(4)]
        manifest = fanout.build_fanout_manifest(self.canonical_ws, tasks, requested_lanes=2, workers_per_lane=2)
        self.assertTrue(fanout.validate_manifest(manifest))

        # Tamper: claim live census
        bad = dict(manifest)
        bad["live_census_claim"] = True
        with self.assertRaises(ValueError) as ctx:
            fanout.validate_manifest(bad)
        self.assertIn("live_census_claim", str(ctx.exception))

        # Tamper: claim simulation=False
        bad = dict(manifest)
        bad["simulation"] = False
        with self.assertRaises(ValueError) as ctx:
            fanout.validate_manifest(bad)
        self.assertIn("simulation", str(ctx.exception))

        # Tamper: claim ready_for_live=True when task count does not match
        bad = dict(manifest)
        bad["tasks"] = bad["tasks"][:2]
        bad["ready_for_live"] = True
        with self.assertRaises(ValueError) as ctx:
            fanout.validate_manifest(bad)
        self.assertIn("claims ready_for_live=True", str(ctx.exception))

        # Tamper: claim ready_for_live=False but empty blockers
        bad = dict(manifest)
        bad["ready_for_live"] = False
        bad["blockers"] = []
        with self.assertRaises(ValueError) as ctx:
            fanout.validate_manifest(bad)
        self.assertIn("blockers list is empty", str(ctx.exception))

    def test_validate_manifest_from_json_string_and_file(self) -> None:
        """validate_manifest parses JSON strings and file paths."""
        tasks = [self._make_valid_task("t_01", "a.py")]
        manifest = fanout.build_fanout_manifest(self.canonical_ws, tasks, requested_lanes=1, workers_per_lane=1)

        # As JSON string
        manifest_json = json.dumps(manifest)
        self.assertTrue(fanout.validate_manifest(manifest_json))

        # As file path
        manifest_file = self.canonical_ws / "manifest.json"
        manifest_file.write_text(manifest_json, encoding="utf-8")
        self.assertTrue(fanout.validate_manifest(manifest_file))

    def _live_manifest(self, tasks, *, max_parallel=2, timeout_seconds=1):
        lanes = max_parallel if len(tasks) % max_parallel == 0 else min(len(tasks), 5)
        manifest = fanout.build_fanout_manifest(
            self.canonical_ws, tasks, requested_lanes=lanes,
            workers_per_lane=len(tasks) // lanes, max_parallel=max_parallel,
            timeout_seconds=timeout_seconds,
        )
        manifest["simulation"] = False
        return manifest

    def test_execute_fanout_waits_for_terminal_dependencies_and_respects_limit(self) -> None:
        tasks = [
            self._make_valid_task("a", "a.py"),
            self._make_valid_task("b", "b.py", depends_on=["a"]),
            self._make_valid_task("c", "c.py"),
        ]
        manifest = self._live_manifest(tasks, max_parallel=2)
        launches = []
        active = 0
        max_active = 0

        def launch(task):
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            launches.append(task["id"])
            return {"native_id": f"run-{task['id']}", "state": "running", "evidence_provenance": "fixture"}

        def observe(receipt):
            nonlocal active
            active -= 1
            return {"state": "completed", "status": "success"}

        result = fanout.execute_fanout(manifest, launch, observe=observe, poll_interval_seconds=0)
        self.assertLessEqual(max_active, 2)
        self.assertLess(launches.index("a"), launches.index("b"))
        self.assertEqual(set(launches), {"a", "b", "c"})
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["census"]["evidence_provenance"], "fixture")

    def test_execute_fanout_blocks_dependents_after_terminal_failure(self) -> None:
        manifest = self._live_manifest([
            self._make_valid_task("a", "a.py"),
            self._make_valid_task("b", "b.py", depends_on=["a"]),
        ], max_parallel=2)
        launches = []

        def launch(task):
            launches.append(task["id"])
            return {"native_id": "run-a", "state": "running", "evidence_provenance": "fixture"}

        result = fanout.execute_fanout(
            manifest, launch,
            observe=lambda receipt: {"state": "failed", "error": "worker failed"},
            poll_interval_seconds=0,
        )
        self.assertEqual(launches, ["a"])
        self.assertEqual(result["task_states"]["a"], "failed")
        self.assertEqual(result["task_states"]["b"], "blocked")
        self.assertTrue(any(error["task_id"] == "b" and error["error"] == "dependency_failed"
                            for error in result["errors"]))

    def test_execute_fanout_timeout_does_not_relaunch(self) -> None:
        manifest = self._live_manifest([self._make_valid_task("a", "a.py")], max_parallel=1, timeout_seconds=1)
        launches = []

        def launch(task):
            launches.append(task["id"])
            return {"native_id": "run-a", "state": "running", "evidence_provenance": "fixture"}

        result = fanout.execute_fanout(
            manifest, launch,
            observe=lambda receipt: {"state": "running"},
            poll_interval_seconds=0,
            deadline_seconds=0.01,
        )
        self.assertEqual(launches, ["a"])
        self.assertEqual(result["task_states"]["a"], "timed_out")
        self.assertEqual(result["census"]["observed"], 1)

    def test_census_does_not_call_arbitrary_native_ids_real_evidence(self) -> None:
        census = fanout.fanout_census([{"native_id": "run-1", "state": "completed"}])
        self.assertEqual(census["evidence_provenance"], "unverified")
        self.assertEqual(census["real_or_simulated"], "unverified")
        native = fanout.fanout_census([{
            "native_id": "run-2", "state": "completed", "evidence_provenance": "native",
        }])
        self.assertEqual(native["evidence_provenance"], "native")
        self.assertEqual(native["real_or_simulated"], "real")

    # =========================================================================
    # 12. No Subprocess or Network Execution
    # =========================================================================

    def test_pure_offline_zero_subprocess_or_network(self) -> None:
        """Assert zero subprocess or network calls occur during build and validate."""
        forbidden_called = []

        def fail_call(*args, **kwargs):
            forbidden_called.append(args)
            raise AssertionError(f"Subprocess or network execution strictly forbidden: {args}")

        tasks = [
            self._make_valid_task(f"task_{idx:03d}", f"src/m_{idx:03d}.py")
            for idx in range(100)
        ]

        with patch("subprocess.run", side_effect=fail_call), \
             patch("subprocess.Popen", side_effect=fail_call), \
             patch("subprocess.call", side_effect=fail_call), \
             patch("subprocess.check_output", side_effect=fail_call), \
             patch("os.system", side_effect=fail_call), \
             patch("socket.socket", side_effect=fail_call), \
             patch("urllib.request.urlopen", side_effect=fail_call), \
             patch("http.client.HTTPConnection", side_effect=fail_call):

            manifest = fanout.build_fanout_manifest(
                workspace=self.canonical_ws,
                tasks=tasks,
                requested_lanes=5,
                workers_per_lane=20,
            )
            self.assertTrue(fanout.validate_manifest(manifest))

        self.assertEqual(forbidden_called, [], "Forbidden subprocess or network calls were made!")


if __name__ == "__main__":
    unittest.main()
