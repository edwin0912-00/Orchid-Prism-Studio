"""Tests for Orchid P05 project setup and questionnaire planning foundation."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from board import Store
from projects import ProjectSetup, MAX_DECISIONS_BYTES


def _hash_directory_tree(directory: Path) -> dict:
    """Hash all files in a directory to detect any workspace mutations."""
    hashes = {}
    for root, _, files in os.walk(directory):
        for f in files:
            p = Path(root) / f
            try:
                content = p.read_bytes()
                hashes[str(p.relative_to(directory))] = hashlib.sha256(content).hexdigest()
            except OSError:
                pass
    return hashes


class ProjectSetupTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        # Use canonical resolved path on macOS
        self.root = Path(self.temp_dir.name).resolve()
        self.db_path = self.root / "state.sqlite"
        self.store = Store(self.db_path)
        self.setup = ProjectSetup(self.store)

        # Set up a canonical workspace directory
        self.ws_dir = self.root / "workspace"
        self.ws_dir.mkdir(parents=True, exist_ok=True)
        self.canonical_ws = str(self.ws_dir)

    def _init_git_workspace(self, path: Path) -> None:
        subprocess.run(["git", "init", str(path)], check=True, capture_output=True)

    # --- 1. Workspace path validation tests ---

    def test_inspect_rejects_non_canonical_or_invalid_workspace(self):
        # Non-existent path
        with self.assertRaises(ValueError):
            self.setup.inspect(self.root / "nonexistent")

        # File instead of directory
        file_path = self.root / "a_file.txt"
        file_path.write_text("hello")
        with self.assertRaises(ValueError):
            self.setup.inspect(file_path)

        # Relative path
        with self.assertRaises(ValueError):
            self.setup.inspect("relative/path")

        # Empty or blank string
        with self.assertRaises(ValueError):
            self.setup.inspect("")
        with self.assertRaises(ValueError):
            self.setup.inspect("   ")

        # Trailing slash
        with self.assertRaises(ValueError):
            self.setup.inspect(self.canonical_ws + "/")

        # Non-normalized path with ..
        with self.assertRaises(ValueError):
            self.setup.inspect(str(self.ws_dir.parent / "workspace" / ".." / "workspace"))

        # Symlink workspace
        symlink_dir = self.root / "ws_symlink"
        symlink_dir.symlink_to(self.ws_dir)
        with self.assertRaises(ValueError):
            self.setup.inspect(symlink_dir)

    # --- 2. Clean, Non-Git, and Dirty Detection ---

    def test_inspect_non_git_workspace(self):
        # ws_dir has no .git directory
        result = self.setup.inspect(self.canonical_ws)
        self.assertEqual(result["git_status"], "non_git")
        self.assertEqual(result["git_state"], "non_git")
        self.assertFalse(result["is_git"])
        self.assertIsNone(result["dirty"])
        self.assertFalse(result["is_dirty"])
        self.assertIsNone(result["git_error"])

    def test_inspect_clean_git_workspace(self):
        self._init_git_workspace(self.ws_dir)
        result = self.setup.inspect(self.canonical_ws)
        self.assertEqual(result["git_status"], "clean")
        self.assertEqual(result["git_state"], "clean")
        self.assertTrue(result["is_git"])
        self.assertFalse(result["dirty"])
        self.assertFalse(result["is_dirty"])
        self.assertIsNone(result["git_error"])

    def test_inspect_dirty_git_workspace_with_untracked_file(self):
        self._init_git_workspace(self.ws_dir)
        (self.ws_dir / "untracked.txt").write_text("dirty content")
        result = self.setup.inspect(self.canonical_ws)
        self.assertEqual(result["git_status"], "dirty")
        self.assertEqual(result["git_state"], "dirty")
        self.assertTrue(result["is_git"])
        self.assertTrue(result["dirty"])
        self.assertTrue(result["is_dirty"])
        self.assertIsNone(result["git_error"])

    def test_inspect_dirty_git_workspace_with_modified_file(self):
        self._init_git_workspace(self.ws_dir)
        tracked = self.ws_dir / "tracked.txt"
        tracked.write_text("initial")
        subprocess.run(["git", "-C", str(self.ws_dir), "add", "tracked.txt"], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(self.ws_dir), "-c", "user.name=Test", "-c", "user.email=test@test.com", "commit", "-m", "init"],
            check=True,
            capture_output=True,
        )
        # Verify initially clean
        res_clean = self.setup.inspect(self.canonical_ws)
        self.assertEqual(res_clean["git_status"], "clean")
        self.assertFalse(res_clean["dirty"])

        # Modify tracked file
        tracked.write_text("modified content")
        res_dirty = self.setup.inspect(self.canonical_ws)
        self.assertEqual(res_dirty["git_status"], "dirty")
        self.assertTrue(res_dirty["dirty"])
        self.assertTrue(res_dirty["is_dirty"])

    def test_inspect_git_error_handling_safely(self):
        # Fake runner simulating timeout
        def timeout_runner(*args, **kwargs):
            raise subprocess.TimeoutExpired(cmd=args[0], timeout=10)

        setup_timeout = ProjectSetup(self.store, git_runner=timeout_runner)
        res = setup_timeout.inspect(self.canonical_ws)
        self.assertEqual(res["git_status"], "error")
        self.assertIn("timed out", res["git_error"])

        # Fake runner simulating missing git binary
        def missing_runner(*args, **kwargs):
            raise FileNotFoundError("git not found")

        setup_missing = ProjectSetup(self.store, git_runner=missing_runner)
        res2 = setup_missing.inspect(self.canonical_ws)
        self.assertEqual(res2["git_status"], "error")
        self.assertIn("executable not found", res2["git_error"])

    # --- 3. DECISIONS.md Bounded Reads and Read Errors ---

    def test_inspect_decisions_read_standard(self):
        decisions_file = self.ws_dir / "DECISIONS.md"
        content = "# Project Decisions\n- Decision 1: standard split"
        decisions_file.write_text(content, encoding="utf-8")

        result = self.setup.inspect(self.canonical_ws)
        self.assertEqual(result["decisions"], content)
        self.assertIsNone(result["decisions_error"])
        self.assertFalse(result["decisions_capped"])

    def test_inspect_decisions_missing(self):
        result = self.setup.inspect(self.canonical_ws)
        self.assertIsNone(result["decisions"])
        self.assertIsNone(result["decisions_error"])
        self.assertFalse(result["decisions_capped"])

    def test_inspect_decisions_bounded_read_capped_at_64kib(self):
        decisions_file = self.ws_dir / "DECISIONS.md"
        large_content = "A" * (MAX_DECISIONS_BYTES + 4096)  # 68 KiB
        decisions_file.write_text(large_content, encoding="utf-8")

        result = self.setup.inspect(self.canonical_ws)
        self.assertTrue(result["decisions_capped"])
        self.assertEqual(len(result["decisions"].encode("utf-8")), MAX_DECISIONS_BYTES)
        self.assertEqual(result["decisions"], "A" * MAX_DECISIONS_BYTES)
        self.assertIsNone(result["decisions_error"])

    def test_inspect_decisions_read_errors_handled_safely(self):
        # 1. DECISIONS.md is a directory
        decisions_dir = self.ws_dir / "DECISIONS.md"
        decisions_dir.mkdir()
        res = self.setup.inspect(self.canonical_ws)
        self.assertIsNone(res["decisions"])
        self.assertIsNotNone(res["decisions_error"])
        self.assertIn("not a regular file", res["decisions_error"])
        decisions_dir.rmdir()

        # 2. DECISIONS.md contains invalid UTF-8 bytes
        decisions_file = self.ws_dir / "DECISIONS.md"
        decisions_file.write_bytes(b"\xff\xfe\x00\x00\x80\x81")
        res2 = self.setup.inspect(self.canonical_ws)
        self.assertIsNone(res2["decisions"])
        self.assertIsNotNone(res2["decisions_error"])
        self.assertIn("decoding error", res2["decisions_error"])
        decisions_file.unlink()

        # 3. DECISIONS.md is a symlink
        target_file = self.root / "external_decisions.md"
        target_file.write_text("external")
        decisions_file.symlink_to(target_file)
        res3 = self.setup.inspect(self.canonical_ws)
        self.assertIsNone(res3["decisions"])
        self.assertIsNotNone(res3["decisions_error"])
        self.assertIn("symlink", res3["decisions_error"])

    # --- 4. Idempotency, Content Immutability, and Optimistic Concurrency ---

    def test_configure_idempotency_and_immutable_conflict(self):
        streams = [
            {"id": "stream-backend", "responsibility": "API backend", "paths": ["backend"]},
            {"id": "stream-frontend", "responsibility": "Web UI", "paths": ["frontend"]},
        ]
        routes = {
            "stream-backend": {"provider": "codex", "model": "example-codex-model-a", "effort": "high"},
            "stream-frontend": {"provider": "antigravity", "model": "example-antigravity-model", "effort": "low"},
        }

        # First configure creates plan
        plan1 = self.setup.configure(
            key="proj-1",
            workspace=self.canonical_ws,
            split=True,
            streams=streams,
            routes=routes,
            integration="review_then_apply",
        )
        self.assertEqual(plan1["key"], "proj-1")
        self.assertEqual(plan1["state"], "planned")
        self.assertEqual(plan1["version"], 1)
        self.assertTrue(plan1["split"])
        self.assertEqual(plan1["integration"], "review_then_apply")

        # Same key + identical content: idempotent replay returns original record
        plan2 = self.setup.configure(
            key="proj-1",
            workspace=self.canonical_ws,
            split=True,
            streams=streams,
            routes=routes,
            integration="review_then_apply",
        )
        self.assertEqual(plan1, plan2)

        # Same key + changed integration -> immutable conflict error
        with self.assertRaises(ValueError):
            self.setup.configure(
                key="proj-1",
                workspace=self.canonical_ws,
                split=True,
                streams=streams,
                routes=routes,
                integration="manual",
            )

        # Same key + changed routes -> immutable conflict error
        changed_routes = dict(routes)
        changed_routes["stream-backend"] = {"provider": "claude", "model": "claude-3-5-sonnet", "effort": "medium"}
        with self.assertRaises(ValueError):
            self.setup.configure(
                key="proj-1",
                workspace=self.canonical_ws,
                split=True,
                streams=streams,
                routes=changed_routes,
                integration="review_then_apply",
            )

        # Same key + changed split -> immutable conflict error
        with self.assertRaises(ValueError):
            self.setup.configure(
                key="proj-1",
                workspace=self.canonical_ws,
                split=False,
                streams=streams,
                routes=routes,
                integration="review_then_apply",
            )

        # Same key + changed streams -> immutable conflict error
        changed_streams = [
            {"id": "stream-backend", "responsibility": "API backend updated", "paths": ["backend"]},
            {"id": "stream-frontend", "responsibility": "Web UI", "paths": ["frontend"]},
        ]
        with self.assertRaises(ValueError):
            self.setup.configure(
                key="proj-1",
                workspace=self.canonical_ws,
                split=True,
                streams=changed_streams,
                routes=routes,
                integration="review_then_apply",
            )

    def test_configure_optimistic_version(self):
        streams = [{"id": "stream-core", "responsibility": "Core", "paths": ["src"]}]
        routes = {"stream-core": {"provider": "antigravity", "model": "example-antigravity-model", "effort": "low"}}

        # Matching expected_version=1 on new creation succeeds
        plan = self.setup.configure(
            key="proj-v1",
            workspace=self.canonical_ws,
            split=False,
            streams=streams,
            routes=routes,
            integration="manual",
            expected_version=1,
        )
        self.assertEqual(plan["version"], 1)

        # Replaying with expected_version=1 succeeds
        plan_replay = self.setup.configure(
            key="proj-v1",
            workspace=self.canonical_ws,
            split=False,
            streams=streams,
            routes=routes,
            integration="manual",
            expected_version=1,
        )
        self.assertEqual(plan, plan_replay)

        # Replaying with wrong expected_version fails
        with self.assertRaises(ValueError):
            self.setup.configure(
                key="proj-v1",
                workspace=self.canonical_ws,
                split=False,
                streams=streams,
                routes=routes,
                integration="manual",
                expected_version=2,
            )

        # New record with unexpected version != 1 fails
        with self.assertRaises(ValueError):
            self.setup.configure(
                key="proj-new",
                workspace=self.canonical_ws,
                split=False,
                streams=streams,
                routes=routes,
                integration="manual",
                expected_version=2,
            )

    # --- 5. Malicious Paths and Parent/Child Overlap ---

    def test_configure_rejects_malicious_paths(self):
        routes_template = lambda sid: {sid: {"provider": "codex", "model": "gpt-5", "effort": "1"}}

        bad_paths = [
            "../outside.py",
            "foo/../../bar.py",
            ".git",
            ".git/config",
            "src/.git/HEAD",
            "/etc/passwd",
            "/var/folders",
            ".",
            "src/.",
            "src/./sub",
            "foo/\0/bar",
            "",
            "   ",
        ]

        for bad_path in bad_paths:
            streams = [{"id": "s1", "responsibility": "test", "paths": [bad_path]}]
            with self.assertRaises(ValueError, msg=f"Should reject bad path: {bad_path!r}"):
                self.setup.configure(
                    key=f"key-{hash(bad_path)}",
                    workspace=self.canonical_ws,
                    split=False,
                    streams=streams,
                    routes=routes_template("s1"),
                    integration="manual",
                )

    def test_configure_rejects_overlapping_paths(self):
        routes = {
            "s1": {"provider": "p", "model": "m", "effort": "1"},
            "s2": {"provider": "p", "model": "m", "effort": "1"},
        }

        # Case 1: Exact duplicate path across streams
        with self.assertRaises(ValueError):
            self.setup.configure(
                key="overlap-1",
                workspace=self.canonical_ws,
                split=True,
                streams=[
                    {"id": "s1", "responsibility": "A", "paths": ["src/app.py"]},
                    {"id": "s2", "responsibility": "B", "paths": ["src/app.py"]},
                ],
                routes=routes,
                integration="manual",
            )

        # Case 2: Parent and child across streams (s1 owns src, s2 owns src/utils.py)
        with self.assertRaises(ValueError):
            self.setup.configure(
                key="overlap-2",
                workspace=self.canonical_ws,
                split=True,
                streams=[
                    {"id": "s1", "responsibility": "A", "paths": ["src"]},
                    {"id": "s2", "responsibility": "B", "paths": ["src/utils.py"]},
                ],
                routes=routes,
                integration="manual",
            )

        # Case 3: Child and parent reversed (s1 owns a/b/c, s2 owns a/b)
        with self.assertRaises(ValueError):
            self.setup.configure(
                key="overlap-3",
                workspace=self.canonical_ws,
                split=True,
                streams=[
                    {"id": "s1", "responsibility": "A", "paths": ["a/b/c"]},
                    {"id": "s2", "responsibility": "B", "paths": ["a/b"]},
                ],
                routes=routes,
                integration="manual",
            )

        # Case 4: Parent and child within the same stream
        with self.assertRaises(ValueError):
            self.setup.configure(
                key="overlap-4",
                workspace=self.canonical_ws,
                split=False,
                streams=[
                    {"id": "s1", "responsibility": "A", "paths": ["src", "src/nested.py"]},
                ],
                routes={"s1": routes["s1"]},
                integration="manual",
            )

        # Case 5: Sibling paths do NOT overlap (should succeed)
        plan = self.setup.configure(
            key="no-overlap",
            workspace=self.canonical_ws,
            split=True,
            streams=[
                {"id": "s1", "responsibility": "A", "paths": ["src/app.py", "pkg_a"]},
                {"id": "s2", "responsibility": "B", "paths": ["src/cli.py", "pkg_b"]},
            ],
            routes=routes,
            integration="manual",
        )
        self.assertEqual(plan["key"], "no-overlap")

    # --- 6. Input Validation: JSON Primitives and Schema Strictness ---

    def test_configure_validates_json_primitives(self):
        streams = [{"id": "s1", "responsibility": "r", "paths": ["src"]}]
        routes = {"s1": {"provider": "p", "model": "m", "effort": "1"}}

        # Non-primitive stream set
        with self.assertRaises(ValueError):
            self.setup.configure("k1", self.canonical_ws, True, {"not", "a", "list"}, routes, "manual")

        # Non-primitive route object
        with self.assertRaises(ValueError):
            self.setup.configure("k2", self.canonical_ws, True, streams, {"s1": object()}, "manual")

        # Non-bool split (int 1 instead of bool True)
        with self.assertRaises(ValueError):
            self.setup.configure("k3", self.canonical_ws, 1, streams, routes, "manual")

        # Invalid integration policy
        with self.assertRaises(ValueError):
            self.setup.configure("k4", self.canonical_ws, True, streams, routes, "auto_apply")

        # Non-conservative stream ID
        with self.assertRaises(ValueError):
            bad_streams = [{"id": "s 1 with spaces", "responsibility": "r", "paths": ["src"]}]
            bad_routes = {"s 1 with spaces": {"provider": "p", "model": "m", "effort": "1"}}
            self.setup.configure("k5", self.canonical_ws, True, bad_streams, bad_routes, "manual")

        # Duplicate stream IDs
        with self.assertRaises(ValueError):
            dup_streams = [
                {"id": "s1", "responsibility": "r1", "paths": ["src1"]},
                {"id": "s1", "responsibility": "r2", "paths": ["src2"]},
            ]
            self.setup.configure("k6", self.canonical_ws, True, dup_streams, routes, "manual")

        # Incomplete route mapping (missing stream)
        with self.assertRaises(ValueError):
            multi_streams = [
                {"id": "s1", "responsibility": "r1", "paths": ["src1"]},
                {"id": "s2", "responsibility": "r2", "paths": ["src2"]},
            ]
            self.setup.configure("k7", self.canonical_ws, True, multi_streams, {"s1": routes["s1"]}, "manual")

    # --- 7. Plan Structure, Provision Plan, and Invariants ---

    def test_plan_structure_invariants_and_provision_plan(self):
        streams = [{"id": "s1", "responsibility": "task", "paths": ["file.py"]}]
        routes = {"s1": {"provider": "mock-provider", "model": "mock-model", "effort": "standard"}}

        plan = self.setup.configure(
            key="proj-invariants",
            workspace=self.canonical_ws,
            split=False,
            streams=streams,
            routes=routes,
            integration="review_then_apply",
        )

        # Plan state planned
        self.assertEqual(plan["state"], "planned")

        # Provision plan explicit requirement
        prov = plan.get("provision_plan")
        self.assertIsInstance(prov, dict)
        self.assertTrue(prov.get("manual_approval_required"))
        self.assertIn("Manual approval is required before any native session or Git worktree creation", prov.get("message", ""))

        # Must contain no chats, worktree records, or native run IDs
        self.assertNotIn("chats", plan)
        self.assertNotIn("worktrees", plan)
        self.assertNotIn("worktree_records", plan)
        self.assertNotIn("native_runs", plan)
        self.assertNotIn("native_run_ids", plan)
        self.assertNotIn("native_id", plan)

        # Provision plan itself contains no chats or worktrees
        self.assertNotIn("chats", prov)
        self.assertNotIn("worktrees", prov)
        self.assertNotIn("native_run_ids", prov)

        # Must not contain any token
        self.assertNotIn("token", plan)
        self.assertNotIn("owner_token", plan)

        # Must not have mark_provisioned
        self.assertFalse(hasattr(self.setup, "mark_provisioned"))

    # --- 8. No Subprocess Write and No Workspace Filesystem Mutations ---

    def test_no_workspace_mutation_and_no_subprocess_write(self):
        self._init_git_workspace(self.ws_dir)
        (self.ws_dir / "code.py").write_text("print('hello')\n")
        (self.ws_dir / "untracked.txt").write_text("initial untracked")
        (self.ws_dir / "DECISIONS.md").write_text("# Decisions\nKeep original")

        # Take pre-inspection hash of entire workspace
        pre_hashes = _hash_directory_tree(self.ws_dir)

        # Execute inspect
        insp = self.setup.inspect(self.canonical_ws)
        self.assertTrue(insp["dirty"])

        # Execute configure
        streams = [{"id": "s1", "responsibility": "code", "paths": ["code.py"]}]
        routes = {"s1": {"provider": "antigravity", "model": "example-antigravity-model", "effort": "low"}}
        plan = self.setup.configure(
            key="proj-no-mutate",
            workspace=self.canonical_ws,
            split=False,
            streams=streams,
            routes=routes,
            integration="review_then_apply",
        )
        self.assertTrue(plan["workspace_dirty"])

        # Take post-configuration hash of entire workspace
        post_hashes = _hash_directory_tree(self.ws_dir)

        # Assert zero mutations on the workspace filesystem
        self.assertEqual(pre_hashes, post_hashes)

    # --- 9. No Routing or Model Authenticity Claims ---

    def test_no_routing_model_authenticity_claims(self):
        # Pass fictional and unauthenticated providers and models
        streams = [{"id": "s-fictional", "responsibility": "AI R&D", "paths": ["ai"]}]
        routes = {
            "s-fictional": {
                "provider": "unauthenticated-sandbox-provider",
                "model": "fictional-neural-matrix-9000",
                "effort": "hyper",
            }
        }

        # Must succeed without attempting to probe network or verify provider credentials
        plan = self.setup.configure(
            key="proj-fictional",
            workspace=self.canonical_ws,
            split=False,
            streams=streams,
            routes=routes,
            integration="manual",
        )
        self.assertEqual(plan["routes"]["s-fictional"]["provider"], "unauthenticated-sandbox-provider")
        self.assertEqual(plan["routes"]["s-fictional"]["model"], "fictional-neural-matrix-9000")

    # --- 10. Store Reopen and Durability ---

    def test_store_reopen_durability(self):
        streams = [{"id": "s1", "responsibility": "module", "paths": ["mod"]}]
        routes = {"s1": {"provider": "codex", "model": "example-codex-model-a", "effort": "high"}}

        original_plan = self.setup.configure(
            key="durable-proj",
            workspace=self.canonical_ws,
            split=False,
            streams=streams,
            routes=routes,
            integration="review_then_apply",
        )

        # Close and dereference current store and setup
        del self.setup
        del self.store

        # Reopen store from SQLite path
        reopened_store = Store(self.db_path)
        reopened_setup = ProjectSetup(reopened_store)

        # Plan must be retrievable
        fetched = reopened_setup.get("durable-proj")
        self.assertIsNotNone(fetched)
        self.assertEqual(fetched, original_plan)

        # Replay configure on reopened store with same content is idempotent
        replayed = reopened_setup.configure(
            key="durable-proj",
            workspace=self.canonical_ws,
            split=False,
            streams=streams,
            routes=routes,
            integration="review_then_apply",
        )
        self.assertEqual(replayed, original_plan)

        # Conflicting content on reopened store fails
        with self.assertRaises(ValueError):
            reopened_setup.configure(
                key="durable-proj",
                workspace=self.canonical_ws,
                split=False,
                streams=streams,
                routes=routes,
                integration="manual",
            )

    # --- 11. Get and List Conceal Tokens ---

    def test_get_and_list_conceal_tokens(self):
        streams = [{"id": "s1", "responsibility": "core", "paths": ["core"]}]
        routes = {"s1": {"provider": "claude", "model": "claude-3-5-sonnet", "effort": "medium"}}

        self.setup.configure("p-1", self.canonical_ws, False, streams, routes, "manual")
        self.setup.configure("p-2", self.canonical_ws, False, streams, routes, "manual")

        # get
        p1 = self.setup.get("p-1")
        self.assertIsNotNone(p1)
        self.assertEqual(p1["key"], "p-1")
        self.assertNotIn("token", p1)

        # get missing key
        self.assertIsNone(self.setup.get("missing-key"))

        # list
        all_plans = self.setup.list()
        self.assertEqual(len(all_plans), 2)
        keys = [p["key"] for p in all_plans]
        self.assertIn("p-1", keys)
        self.assertIn("p-2", keys)
        for p in all_plans:
            self.assertNotIn("token", p)
            self.assertNotIn("owner_token", p)


if __name__ == "__main__":
    unittest.main()
