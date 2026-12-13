"""Comprehensive unit tests for Orchid-1 reproducible release manifest generator and verifier.

Covers:
- Local fixture build and verify roundtrip
- Deterministic item ordering and documented timestamp behavior
- Mutation detection (content hash, byte size, file mode, missing file)
- Unrelated unlisted source files not causing release failures
- Symlink refusal (source root, output dir, parent directories, files)
- Hardlinked file refusal (nlink > 1)
- Sensitive credential-style filename refusal
- .git path and path traversal refusal
- Output directory inside source root refusal
- Max file size limits and large file allowlist override
- Atomic write with 0600 mode in 0700 dir, no partial manifest on failure
- Runtime and source-level plugin manifest gathering without dependencies
- Proof that no command or provider action occurs during build or verify
- CLI interface and exit codes
- Proof of standard library only (no zip/tar/archive modules)
"""
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import release


class ReleaseManifestTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        # Resolve to avoid symlink paths like macOS /var -> /private/var
        self.fixture_root = Path(self.temp_dir.name).resolve()
        self.source_root = self.fixture_root / "source"
        self.source_root.mkdir(mode=0o700)
        self.output_dir = self.fixture_root / "output"

    def tearDown(self):
        self.temp_dir.cleanup()

    def _create_fixture_file(self, rel_path: str, content: str = "print('hello')\n", mode: int = 0o644) -> Path:
        p = self.source_root / rel_path
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write(content)
        os.chmod(p, mode)
        return p

    def test_build_and_verify_clean_roundtrip(self):
        """Build manifest from fixture source and verify all items match."""
        self._create_fixture_file("service.py", "print('service')\n")
        self._create_fixture_file("board.py", "print('board')\n")
        self._create_fixture_file("pkg/helper.py", "def help(): pass\n")

        manifest_path = release.build(
            source_root=self.source_root,
            output_dir=self.output_dir,
            files=["service.py", "board.py", "pkg/helper.py"],
            timestamp="2026-09-21T00:00:00+00:00",
        )

        self.assertTrue(manifest_path.exists())
        self.assertEqual(stat.S_IMODE(self.output_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(manifest_path.stat().st_mode), 0o600)

        ok, mismatches = release.verify(manifest_path=manifest_path)
        self.assertTrue(ok)
        self.assertEqual(mismatches, [])

    def test_sorted_deterministic_item_order_and_byte_identity(self):
        """Items are sorted deterministically; fixed timestamp yields byte-identical manifests."""
        self._create_fixture_file("z_last.py", "z = 1\n")
        self._create_fixture_file("a_first.py", "a = 1\n")
        self._create_fixture_file("m_mid/nested.py", "m = 1\n")
        self._create_fixture_file("b_second.py", "b = 1\n")

        output1 = self.fixture_root / "out1"
        output2 = self.fixture_root / "out2"

        # Pass in unordered sequence
        m1 = release.build(
            source_root=self.source_root,
            output_dir=output1,
            files=["z_last.py", "a_first.py", "m_mid/nested.py", "b_second.py"],
            timestamp="2026-09-21T12:00:00+00:00",
        )

        # Pass in reverse sequence
        m2 = release.build(
            source_root=self.source_root,
            output_dir=output2,
            files=["b_second.py", "m_mid/nested.py", "a_first.py", "z_last.py"],
            timestamp="2026-09-21T12:00:00+00:00",
        )

        with open(m1, "r", encoding="utf-8") as f:
            data1 = json.load(f)
        with open(m2, "r", encoding="utf-8") as f:
            data2 = json.load(f)

        expected_paths = ["a_first.py", "b_second.py", "m_mid/nested.py", "z_last.py"]
        actual_paths1 = [item["relative_path"] for item in data1["items"]]
        actual_paths2 = [item["relative_path"] for item in data2["items"]]

        self.assertEqual(actual_paths1, expected_paths)
        self.assertEqual(actual_paths2, expected_paths)

        # Byte-identical content
        with open(m1, "rb") as f1, open(m2, "rb") as f2:
            self.assertEqual(f1.read(), f2.read())

    def test_timestamp_behavior(self):
        """Verify timestamp behavior: fixed timestamp vs wall-clock variation."""
        self._create_fixture_file("mod.py", "val = 42\n")

        output1 = self.fixture_root / "ts1"
        output2 = self.fixture_root / "ts2"

        m1 = release.build(
            source_root=self.source_root,
            output_dir=output1,
            files=["mod.py"],
            timestamp="2026-09-21T01:00:00+00:00",
        )
        m2 = release.build(
            source_root=self.source_root,
            output_dir=output2,
            files=["mod.py"],
            timestamp="2026-09-21T02:00:00+00:00",
        )

        with open(m1, "r", encoding="utf-8") as f:
            d1 = json.load(f)
        with open(m2, "r", encoding="utf-8") as f:
            d2 = json.load(f)

        # Items and hashes are identical
        self.assertEqual(d1["items"], d2["items"])
        # Timestamps differ as documented
        self.assertNotEqual(d1["generated_at"], d2["generated_at"])
        self.assertEqual(d1["generated_at"], "2026-09-21T01:00:00+00:00")
        self.assertEqual(d2["generated_at"], "2026-09-21T02:00:00+00:00")

    def test_mutation_detection_content_hash(self):
        """Mutating file content after build triggers a hash mismatch in verify."""
        target = self._create_fixture_file("app.py", "content_value = 100\n")
        manifest_path = release.build(
            source_root=self.source_root,
            output_dir=self.output_dir,
            files=["app.py"],
        )

        # Mutate content with identical byte length (20 bytes)
        with open(target, "w", encoding="utf-8") as f:
            f.write("content_value = 999\n")

        ok, mismatches = release.verify(manifest_path=manifest_path)
        self.assertFalse(ok)
        self.assertEqual(len(mismatches), 1)
        self.assertEqual(mismatches[0]["error"], "hash_mismatch")
        self.assertEqual(mismatches[0]["path"], "app.py")

    def test_mutation_detection_size(self):
        """Modifying file length triggers size and hash mismatch in verify."""
        target = self._create_fixture_file("app.py", "data\n")
        manifest_path = release.build(
            source_root=self.source_root,
            output_dir=self.output_dir,
            files=["app.py"],
        )

        # Append extra bytes
        with open(target, "a", encoding="utf-8") as f:
            f.write("extra_bytes\n")

        ok, mismatches = release.verify(manifest_path=manifest_path)
        self.assertFalse(ok)
        errors = {m["error"] for m in mismatches}
        self.assertIn("size_mismatch", errors)

    def test_mutation_detection_mode(self):
        """Changing file permissions triggers mode mismatch in verify."""
        target = self._create_fixture_file("script.py", "#!/bin/sh\n", mode=0o644)
        manifest_path = release.build(
            source_root=self.source_root,
            output_dir=self.output_dir,
            files=["script.py"],
        )

        # Change mode to executable
        os.chmod(target, 0o755)

        ok, mismatches = release.verify(manifest_path=manifest_path)
        self.assertFalse(ok)
        self.assertEqual(len(mismatches), 1)
        self.assertEqual(mismatches[0]["error"], "mode_mismatch")
        self.assertEqual(mismatches[0]["expected"], oct(0o644))
        self.assertEqual(mismatches[0]["actual"], oct(0o755))

    def test_mutation_detection_missing_file(self):
        """Deleting a manifest-listed file triggers a missing error in verify."""
        target = self._create_fixture_file("deleted.py", "to be deleted\n")
        manifest_path = release.build(
            source_root=self.source_root,
            output_dir=self.output_dir,
            files=["deleted.py"],
        )

        target.unlink()

        ok, mismatches = release.verify(manifest_path=manifest_path)
        self.assertFalse(ok)
        self.assertEqual(len(mismatches), 1)
        self.assertEqual(mismatches[0]["error"], "missing")
        self.assertEqual(mismatches[0]["path"], "deleted.py")

    def test_unrelated_unlisted_file_not_failure(self):
        """Adding unlisted source files does not cause release verification failure."""
        self._create_fixture_file("tracked.py", "tracked\n")
        manifest_path = release.build(
            source_root=self.source_root,
            output_dir=self.output_dir,
            files=["tracked.py"],
        )

        # Add an unlisted file to source
        self._create_fixture_file("untracked.py", "untracked\n")

        ok, mismatches = release.verify(manifest_path=manifest_path)
        self.assertTrue(ok)
        self.assertEqual(mismatches, [])

    def test_refuse_source_symlink_root(self):
        """Refuse source root when it is a symlink."""
        symlink_source = self.fixture_root / "symlink_source"
        os.symlink(self.source_root, symlink_source)

        with self.assertRaises(ValueError) as ctx:
            release.build(
                source_root=symlink_source,
                output_dir=self.output_dir,
                files=["test.py"],
            )
        self.assertIn("source_root cannot be a symlink", str(ctx.exception))

    def test_refuse_output_symlink_root(self):
        """Refuse output dir when it is a symlink."""
        real_output = self.fixture_root / "real_output"
        real_output.mkdir(mode=0o700)
        symlink_output = self.fixture_root / "symlink_output"
        os.symlink(real_output, symlink_output)

        self._create_fixture_file("test.py", "test\n")
        with self.assertRaises(ValueError) as ctx:
            release.build(
                source_root=self.source_root,
                output_dir=symlink_output,
                files=["test.py"],
            )
        self.assertIn("output_dir cannot be a symlink", str(ctx.exception))

    def test_refuse_symlink_file(self):
        """Refuse selected file when it is a symlink."""
        real_file = self._create_fixture_file("real.py", "real\n")
        symlink_file = self.source_root / "link.py"
        os.symlink(real_file, symlink_file)

        with self.assertRaises(ValueError) as ctx:
            release.build(
                source_root=self.source_root,
                output_dir=self.output_dir,
                files=["link.py"],
            )
        self.assertIn("Symlink file refused", str(ctx.exception))

    def test_refuse_symlink_directory_component(self):
        """Refuse files residing within a symlinked directory component."""
        real_dir = self.fixture_root / "real_dir"
        real_dir.mkdir(mode=0o700)
        target = real_dir / "target.py"
        with open(target, "w", encoding="utf-8") as f:
            f.write("target\n")

        sym_dir = self.source_root / "sym_dir"
        os.symlink(real_dir, sym_dir)

        with self.assertRaises(ValueError) as ctx:
            release.build(
                source_root=self.source_root,
                output_dir=self.output_dir,
                files=["sym_dir/target.py"],
            )
        self.assertIn("Symlink directory component refused", str(ctx.exception))

    def test_refuse_hardlinked_file(self):
        """Refuse files with nlink > 1 (hardlinked files)."""
        f1 = self._create_fixture_file("f1.py", "hardlink content\n")
        f2 = self.source_root / "f2.py"
        os.link(f1, f2)

        self.assertGreater(f1.stat().st_nlink, 1)

        with self.assertRaises(ValueError) as ctx:
            release.build(
                source_root=self.source_root,
                output_dir=self.output_dir,
                files=["f1.py"],
            )
        self.assertIn("Hardlinked file refused", str(ctx.exception))

    def test_refuse_sensitive_credential_files(self):
        """Refuse sensitive credential-style filenames."""
        sensitive_names = [
            ".env",
            ".env.local",
            "credentials.json",
            "api_key.txt",
            "server.key",
            "cert.pem",
            "id_rsa",
            "id_ed25519",
            "client_secret.json",
            "auth_token.txt",
            "password.txt",
        ]

        for s_name in sensitive_names:
            self._create_fixture_file(s_name, "sensitive data\n")
            with self.assertRaises(ValueError, msg=f"Should refuse {s_name}") as ctx:
                release.build(
                    source_root=self.source_root,
                    output_dir=self.output_dir,
                    files=[s_name],
                )
            self.assertIn("Sensitive credential-style name refused", str(ctx.exception))

    def test_refuse_dot_git_paths(self):
        """Refuse files containing .git components."""
        with self.assertRaises(ValueError) as ctx:
            release.build(
                source_root=self.source_root,
                output_dir=self.output_dir,
                files=[".git/config"],
            )
        self.assertIn(".git path refused", str(ctx.exception))

    def test_refuse_path_traversal(self):
        """Refuse relative paths with directory traversal."""
        with self.assertRaises(ValueError) as ctx:
            release.build(
                source_root=self.source_root,
                output_dir=self.output_dir,
                files=["../outside.py"],
            )
        self.assertIn("Path traversal refused", str(ctx.exception))

    def test_refuse_output_dir_inside_source_root(self):
        """Refuse output directory located inside or identical to source root."""
        inside_out = self.source_root / "dist"
        self._create_fixture_file("app.py", "app\n")

        # Subdirectory
        with self.assertRaises(ValueError) as ctx:
            release.build(
                source_root=self.source_root,
                output_dir=inside_out,
                files=["app.py"],
            )
        self.assertIn("cannot be inside or equal to source_root", str(ctx.exception))

        # Equal
        with self.assertRaises(ValueError) as ctx:
            release.build(
                source_root=self.source_root,
                output_dir=self.source_root,
                files=["app.py"],
            )
        self.assertIn("cannot be inside or equal to source_root", str(ctx.exception))

    def test_refuse_files_over_max_size_unless_allowlisted(self):
        """Refuse files over configured max size unless explicitly allowlisted."""
        big_content = "X" * 5000
        self._create_fixture_file("big_file.dat", big_content)

        # Without allowlisting large file: raises ValueError
        with self.assertRaises(ValueError) as ctx:
            release.build(
                source_root=self.source_root,
                output_dir=self.output_dir,
                files=["big_file.dat"],
                max_file_size=1000,
            )
        self.assertIn("exceeds max allowed 1000 bytes", str(ctx.exception))

        # With explicit allow_large_files: succeeds
        manifest_path = release.build(
            source_root=self.source_root,
            output_dir=self.output_dir,
            files=["big_file.dat"],
            max_file_size=1000,
            allow_large_files=["big_file.dat"],
        )
        self.assertTrue(manifest_path.exists())

    def test_atomic_no_partial_manifest_on_failure(self):
        """Ensure no partial or temporary manifest file remains in output dir on failure."""
        self._create_fixture_file("ok.py", "ok\n")
        self._create_fixture_file(".env", "SECRET=1\n")

        with self.assertRaises(ValueError):
            release.build(
                source_root=self.source_root,
                output_dir=self.output_dir,
                files=["ok.py", ".env"],
            )

        # Output dir should either not exist or have no manifest or tmp files
        if self.output_dir.exists():
            files = list(self.output_dir.iterdir())
            self.assertEqual(files, [])

    def test_runtime_and_plugin_discovery_fields(self):
        """Gather runtime information and source-level plugin manifests without dependencies."""
        self._create_fixture_file("core.py", "core\n")

        # Create plugin structure in fixture
        plugin_dir = self.source_root / "plugins" / "test-plugin"
        claude_dir = plugin_dir / ".claude-plugin"
        codex_dir = plugin_dir / ".codex-plugin"
        claude_dir.mkdir(parents=True, exist_ok=True)
        codex_dir.mkdir(parents=True, exist_ok=True)

        claude_json = claude_dir / "plugin.json"
        with open(claude_json, "w", encoding="utf-8") as f:
            json.dump({"name": "test-plugin", "version": "1.2.3"}, f)

        codex_json = codex_dir / "plugin.json"
        with open(codex_json, "w", encoding="utf-8") as f:
            json.dump({"name": "test-plugin", "version": "1.2.3"}, f)

        mcp_json = plugin_dir / ".mcp.json"
        with open(mcp_json, "w", encoding="utf-8") as f:
            json.dump({"mcpServers": {}}, f)

        mkt_dir = self.source_root / ".claude-plugin"
        mkt_dir.mkdir(parents=True, exist_ok=True)
        with open(mkt_dir / "marketplace.json", "w", encoding="utf-8") as f:
            json.dump({"name": "fixture-marketplace"}, f)

        manifest_path = release.build(
            source_root=self.source_root,
            output_dir=self.output_dir,
            files=["core.py"],
        )

        with open(manifest_path, "r", encoding="utf-8") as f:
            manifest = json.load(f)

        self.assertEqual(manifest["schema_version"], "orchid-release-manifest-v1")
        self.assertEqual(manifest["runtime"]["python_version"], sys.version)
        self.assertEqual(manifest["runtime"]["platform"], sys.platform)
        self.assertIsInstance(manifest["runtime"]["python_version_info"], list)

        plugins = manifest["plugins"]
        plugin_types = [p["type"] for p in plugins]
        self.assertIn("claude-plugin", plugin_types)
        self.assertIn("codex-plugin", plugin_types)
        self.assertIn("mcp", plugin_types)
        self.assertIn("claude-marketplace", plugin_types)

        # Informational validation commands
        val_cmds = manifest["validation_commands"]
        self.assertIsInstance(val_cmds, list)
        self.assertTrue(any("test_release" in cmd for cmd in val_cmds))

    def test_proof_no_command_or_provider_action_occurs(self):
        """Strictly prove that no subprocess, system command, or provider call occurs."""
        self._create_fixture_file("service.py", "pass\n")

        def forbidden_exec(*args, **kwargs):
            raise AssertionError(f"Subprocess/system execution is strictly prohibited: {args} {kwargs}")

        with patch("subprocess.run", side_effect=forbidden_exec), \
             patch("subprocess.Popen", side_effect=forbidden_exec), \
             patch("os.system", side_effect=forbidden_exec), \
             patch("socket.socket", side_effect=forbidden_exec):

            # Build must execute zero commands
            manifest_path = release.build(
                source_root=self.source_root,
                output_dir=self.output_dir,
                files=["service.py"],
            )

            # Verify must execute zero commands
            ok, mismatches = release.verify(manifest_path=manifest_path)
            self.assertTrue(ok)
            self.assertEqual(mismatches, [])

    def test_allowlist_file_reading(self):
        """Build using an allowlist file with comments and whitespace."""
        self._create_fixture_file("a.py", "a\n")
        self._create_fixture_file("b.py", "b\n")
        self._create_fixture_file("c.py", "c\n")

        allowlist_path = self.fixture_root / "allowlist.txt"
        with open(allowlist_path, "w", encoding="utf-8") as f:
            f.write("# Comment line\n\na.py\n  b.py  \n# Another comment\n")

        manifest_path = release.build(
            source_root=self.source_root,
            output_dir=self.output_dir,
            allowlist_file=allowlist_path,
        )

        with open(manifest_path, "r", encoding="utf-8") as f:
            data = json.load(f)

        paths = [item["relative_path"] for item in data["items"]]
        self.assertEqual(paths, ["a.py", "b.py"])

    def test_cli_build_and_verify_execution(self):
        """Test full CLI interface for build and verify with exit code verification."""
        import contextlib
        self._create_fixture_file("cli_test.py", "val = 123\n")

        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()

        with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
            # Build CLI
            rc = release.main([
                "build",
                "--source-root", str(self.source_root),
                "--output-dir", str(self.output_dir),
                "--files", "cli_test.py",
                "--timestamp", "2026-09-21T00:00:00+00:00",
            ])
            self.assertEqual(rc, 0)

            manifest_path = self.output_dir / "release-manifest.json"
            self.assertTrue(manifest_path.exists())

            # Verify CLI
            rc_verify = release.main([
                "verify",
                "--manifest", str(manifest_path),
            ])
            self.assertEqual(rc_verify, 0)

            # Mutate and expect verify CLI failure exit code 1
            with open(self.source_root / "cli_test.py", "w", encoding="utf-8") as f:
                f.write("val = 999\n")

            rc_failed = release.main([
                "verify",
                "--manifest", str(manifest_path),
            ])
            self.assertEqual(rc_failed, 1)

    def test_no_zip_tar_or_archive_modules_used(self):
        """Assert that release.py does not import zipfile, tarfile, or shutil archive tools."""
        with open(Path(release.__file__).resolve(), "r", encoding="utf-8") as f:
            content = f.read()

        forbidden = ["import zipfile", "import tarfile", "from zipfile", "from tarfile", "make_archive", "unpack_archive"]
        for term in forbidden:
            self.assertNotIn(term, content, f"Forbidden archive handling detected: {term}")

    def test_default_allowlist_covers_delivery_and_both_migrations(self):
        expected = {
            "github_lifecycle.py", "updater.py", "migrations/001_initial.sql",
            "migrations/002_prism.sql", "plugins/orchid/.codex-plugin/plugin.json",
            "plugins/prism/.codex-plugin/plugin.json", "prism_routes.py", "worker_evidence.py",
        }
        self.assertTrue(expected.issubset(set(release.DEFAULT_REPO_ALLOWLIST)))

    def test_private_runtime_paths_are_refused(self):
        self._create_fixture_file(".artifacts/private.json", "private\n")
        with self.assertRaises(ValueError) as ctx:
            release.build(self.source_root, self.output_dir, files=[".artifacts/private.json"])
        self.assertIn("Private/runtime artifact path refused", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
