"""Tests for Orchid-1 LaunchAgent packaging and local service installer."""
import importlib.util
import io
import json
import os
from pathlib import Path
import plistlib
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent
PKG_DIR = REPO_ROOT / "packaging"
INSTALLER_SCRIPT = PKG_DIR / "install-local-service.py"
TEMPLATE_PLIST = PKG_DIR / "local-service.plist"

# Import installer module dynamically despite hyphenated filename
spec = importlib.util.spec_from_file_location("install_local_service", INSTALLER_SCRIPT)
installer = importlib.util.module_from_spec(spec)
sys.modules["install_local_service"] = installer
spec.loader.exec_module(installer)


class LaunchAgentPackagingTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.fixture_root = Path(self.temp_dir.name).resolve()
        self.source_root = self.fixture_root / "source"
        self.source_root.mkdir(mode=0o700)
        self.service_py = self.source_root / "service.py"
        self.service_py.write_text("#!/usr/bin/env python3\n# Orchid service stub\n")
        self.state_dir = self.fixture_root / "state"
        self.plist_path = self.fixture_root / "Library" / "LaunchAgents" / "com.orchid-1.service.plist"
        self.backup_dir = self.fixture_root / "backups"

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_no_actual_launchctl_during_install_and_uninstall_plan(self):
        """Prove that launchctl is never called during installation or uninstall planning."""
        calls = []

        def forbidden_subprocess(*args, **kwargs):
            cmd = args[0] if args else kwargs.get("args", [])
            cmd_str = " ".join(str(c) for c in cmd) if isinstance(cmd, (list, tuple)) else str(cmd)
            calls.append(cmd_str)
            if "launchctl" in cmd_str:
                raise AssertionError(f"launchctl execution strictly forbidden: {cmd_str}")
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

        with patch("subprocess.run", side_effect=forbidden_subprocess), \
             patch("subprocess.Popen", side_effect=forbidden_subprocess), \
             patch("os.system", side_effect=lambda c: calls.append(c) or 0):

            # Run install
            result = installer.install(
                source_root=self.source_root,
                state_dir=self.state_dir,
                plist_path=self.plist_path,
                template_path=TEMPLATE_PLIST,
            )
            self.assertTrue(result["plist_path"].exists())

            # Run uninstall plan
            plan = installer.generate_uninstall_plan(
                plist_path=self.plist_path,
                state_dir=self.state_dir,
                policy_path=self.state_dir / "policy.json",
                backup_dir=self.backup_dir,
            )
            self.assertIn("launchctl bootout", plan)

        # Assert no launchctl calls were attempted
        for call in calls:
            self.assertNotIn("launchctl", call)

    def test_backup_semantics_exact_bytes_and_mode_0600(self):
        """Prove existing plist is backed up with exact bytes and mode 0600 before replacement."""
        self.plist_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        old_content = b"<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n<!-- OLD_PLIST_DATA_v1 -->\n"
        self.plist_path.write_bytes(old_content)
        os.chmod(self.plist_path, 0o600)

        result = installer.install(
            source_root=self.source_root,
            state_dir=self.state_dir,
            plist_path=self.plist_path,
            backup_dir=self.backup_dir,
            template_path=TEMPLATE_PLIST,
        )

        backup_file = result["backup_dest"]
        self.assertIsNotNone(backup_file)
        self.assertTrue(backup_file.exists())
        self.assertEqual(backup_file.read_bytes(), old_content)
        self.assertEqual(stat.S_IMODE(backup_file.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.backup_dir.stat().st_mode), 0o700)
        self.assertNotEqual(self.plist_path.read_bytes(), old_content)
        self.assertEqual(stat.S_IMODE(self.plist_path.stat().st_mode), 0o600)

    def test_no_overwrite_without_backup(self):
        """Prove refusal to overwrite existing plist when backup directory is absent."""
        self.plist_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        original_bytes = b"ORIGINAL_LAUNCHAGENT_BYTES"
        self.plist_path.write_bytes(original_bytes)
        os.chmod(self.plist_path, 0o600)

        with self.assertRaises(RuntimeError) as ctx:
            installer.install(
                source_root=self.source_root,
                state_dir=self.state_dir,
                plist_path=self.plist_path,
                backup_dir=None,
                template_path=TEMPLATE_PLIST,
            )
        self.assertIn("Refusing to overwrite without backup", str(ctx.exception))
        # Ensure original file was not altered
        self.assertEqual(self.plist_path.read_bytes(), original_bytes)

    def test_strict_permissions_on_created_directories_and_files(self):
        """Prove state dir and logs dir are 0700, and plist and policy are 0600."""
        result = installer.install(
            source_root=self.source_root,
            state_dir=self.state_dir,
            plist_path=self.plist_path,
            template_path=TEMPLATE_PLIST,
        )

        state_dir = result["state_dir"]
        logs_dir = state_dir / "logs"
        policy_path = result["policy_path"]
        plist_path = result["plist_path"]

        self.assertEqual(stat.S_IMODE(state_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(logs_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(policy_path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(plist_path.stat().st_mode), 0o600)

    def test_source_symlink_refusal(self):
        """Prove installer refuses symlinked service.py and symlinked source-root."""
        # Case A: symlinked service.py
        sym_src = self.fixture_root / "sym_src"
        sym_src.mkdir(mode=0o700)
        (sym_src / "service.py").symlink_to(self.service_py)

        with self.assertRaises(ValueError) as ctx:
            installer.validate_source_root(sym_src)
        self.assertIn("service.py must not be a symlink", str(ctx.exception))

        # Case B: symlinked source root directory
        sym_root = self.fixture_root / "sym_root"
        sym_root.symlink_to(self.source_root)

        with self.assertRaises(ValueError) as ctx:
            installer.validate_source_root(sym_root)
        self.assertIn("--source-root must not be a symlink", str(ctx.exception))

        # Case C: relative source root
        with self.assertRaises(ValueError) as ctx:
            installer.validate_source_root("relative/path/to/source")
        self.assertIn("must be an absolute path", str(ctx.exception))

        # Case D: missing service.py
        empty_dir = self.fixture_root / "empty_src"
        empty_dir.mkdir(mode=0o700)
        with self.assertRaises(ValueError) as ctx:
            installer.validate_source_root(empty_dir)
        self.assertIn("service.py not found", str(ctx.exception))

        # Case E: service.py is directory
        dir_service = self.fixture_root / "dir_src"
        dir_service.mkdir(mode=0o700)
        (dir_service / "service.py").mkdir(mode=0o700)
        with self.assertRaises(ValueError) as ctx:
            installer.validate_source_root(dir_service)
        self.assertIn("service.py must be a regular file", str(ctx.exception))

    def test_policy_preserves_operator_config(self):
        """Prove existing operator policy remains unchanged and absent policy writes default."""
        # Test 1: absent writes a fully inert default policy.
        self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        policy_path, created = installer.ensure_policy(self.state_dir)
        self.assertTrue(created)
        self.assertTrue(policy_path.exists())
        data = json.loads(policy_path.read_text(encoding="utf-8"))
        self.assertEqual(data, {"enabled": False, "monitor_enabled": False})

        # Test 2: existing custom operator config remains unchanged
        custom_config = {
            "enabled": True,
            "monitor_enabled": False,
            "monitor_interval": 15,
            "operator_tag": "custom-retention",
        }
        policy_path.write_text(json.dumps(custom_config), encoding="utf-8")
        os.chmod(policy_path, 0o600)

        # Run install on existing policy
        result = installer.install(
            source_root=self.source_root,
            state_dir=self.state_dir,
            plist_path=self.plist_path,
            template_path=TEMPLATE_PLIST,
        )
        self.assertFalse(result["policy_created"])
        loaded = json.loads(result["policy_path"].read_text(encoding="utf-8"))
        self.assertEqual(loaded, custom_config)

    def test_policy_validation_rejects_untrusted(self):
        """Prove invalid policy files (symlink, open mode, malformed JSON) are rejected."""
        self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        pol = self.state_dir / "policy.json"

        # Overly permissive permissions (0644)
        pol.write_text("{\"enabled\": true}", encoding="utf-8")
        os.chmod(pol, 0o644)
        with self.assertRaises(PermissionError):
            installer.validate_policy_file(pol)

        # Symlink
        pol.unlink()
        target = self.fixture_root / "real_policy.json"
        target.write_text("{\"enabled\": true}", encoding="utf-8")
        os.chmod(target, 0o600)
        pol.symlink_to(target)
        with self.assertRaises(ValueError):
            installer.validate_policy_file(pol)

        # Malformed JSON
        pol.unlink()
        pol.write_text("MALFORMED JSON {{{", encoding="utf-8")
        os.chmod(pol, 0o600)
        with self.assertRaises(ValueError):
            installer.validate_policy_file(pol)

        # Non-object JSON (array)
        pol.write_text("[1, 2, 3]", encoding="utf-8")
        os.chmod(pol, 0o600)
        with self.assertRaises(ValueError):
            installer.validate_policy_file(pol)

    def test_emitted_plist_exact_local_arguments_no_remote_url(self):
        """Prove emitted plist has exact local arguments, starts with /usr/bin/env, and no remote URL."""
        result = installer.install(
            source_root=self.source_root,
            state_dir=self.state_dir,
            plist_path=self.plist_path,
            template_path=TEMPLATE_PLIST,
        )

        plist_bytes = self.plist_path.read_bytes()
        plist_str = plist_bytes.decode("utf-8")
        data = plistlib.loads(plist_bytes)

        # Invariant checks
        self.assertEqual(data["Label"], "com.orchid-1.service")
        self.assertIs(data["RunAtLoad"], True)
        self.assertIs(data["KeepAlive"], False)

        args = data["ProgramArguments"]
        self.assertEqual(args[0], "/usr/bin/env")
        self.assertEqual(args[1], sys.executable)
        self.assertEqual(args[2], str(self.source_root / "service.py"))
        self.assertEqual(args[3], "--state-dir")
        self.assertEqual(args[4], str(self.state_dir))
        self.assertEqual(args[5], "--policy-file")
        self.assertEqual(args[6], str(self.state_dir / "policy.json"))

        logs_dir = self.state_dir / "logs"
        self.assertEqual(Path(data["StandardOutPath"]), logs_dir / "stdout.log")
        self.assertEqual(Path(data["StandardErrorPath"]), logs_dir / "stderr.log")

        # No generic /tmp in log paths
        out_path = Path(data["StandardOutPath"])
        err_path = Path(data["StandardErrorPath"])
        self.assertNotEqual(out_path.parent.resolve(), Path("/tmp"))
        self.assertNotEqual(out_path.parent.resolve(), Path("/private/tmp"))
        self.assertNotEqual(err_path.parent.resolve(), Path("/tmp"))
        self.assertNotEqual(err_path.parent.resolve(), Path("/private/tmp"))

        # No remote endpoints, shell expansions, credentials
        sanitized = plist_str.replace(installer.APPLE_DTD_URL, "").replace(installer.APPLE_DTD_URL_HTTPS, "")
        self.assertNotRegex(sanitized, r"https?://")
        self.assertNotRegex(sanitized, r"ftp://")
        self.assertNotRegex(sanitized, r"wss?://")
        self.assertNotRegex(plist_str, r"\$[A-Za-z0-9_]+")
        self.assertNotRegex(plist_str, r"\$\{[^}]+\}")
        self.assertNotIn("~", plist_str)
        self.assertNotRegex(plist_str, r"access[-_]token|reviewer[-_]token|bearer")

        # No network socket listeners
        for key in ("Sockets", "inetdCompatibility", "Port", "ListenStream"):
            self.assertNotIn(key, data)

    def test_template_plist_invariants(self):
        """Prove packaged template plist complies with all packaging rules."""
        self.assertTrue(TEMPLATE_PLIST.exists())
        raw = TEMPLATE_PLIST.read_text(encoding="utf-8")
        data = plistlib.loads(raw.encode("utf-8"))

        self.assertEqual(data["Label"], "com.orchid-1.service")
        self.assertIs(data["RunAtLoad"], True)
        self.assertIs(data["KeepAlive"], False)
        self.assertEqual(data["ProgramArguments"][0], "/usr/bin/env")

        sanitized = raw.replace(installer.APPLE_DTD_URL, "").replace(installer.APPLE_DTD_URL_HTTPS, "")
        self.assertNotRegex(sanitized, r"https?://")
        self.assertNotRegex(raw, r"\$[A-Za-z0-9_]+")
        self.assertNotIn("~", raw)
        self.assertNotRegex(raw, r"access[-_]token|reviewer[-_]token|bearer")

    def test_uninstall_plan_prints_only_never_deletes(self):
        """Prove --uninstall-plan prints planned steps and never deletes any file."""
        self.plist_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.plist_path.write_bytes(b"EXISTING_PLIST")
        self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        pol = self.state_dir / "policy.json"
        pol.write_text("{\"enabled\": false}", encoding="utf-8")

        stdout_capture = io.StringIO()
        with patch("sys.stdout", stdout_capture):
            exit_code = installer.main([
                "--uninstall-plan",
                "--plist-path", str(self.plist_path),
                "--state-dir", str(self.state_dir),
                "--policy-file", str(pol),
                "--backup-dir", str(self.backup_dir),
            ])

        output = stdout_capture.getvalue()
        self.assertEqual(exit_code, 0)
        self.assertIn("Orchid-1 LaunchAgent Uninstall Plan (DRY RUN ONLY)", output)
        self.assertIn("launchctl bootout", output)
        self.assertIn("launchctl disable", output)
        self.assertIn("rm -f", output)
        self.assertIn("Notice: Dry run only. No files were removed and launchctl was NOT executed.", output)

        # Files remain intact
        self.assertTrue(self.plist_path.exists())
        self.assertEqual(self.plist_path.read_bytes(), b"EXISTING_PLIST")
        self.assertTrue(pol.exists())
        self.assertTrue(self.state_dir.exists())

    def test_cli_invocation_end_to_end(self):
        """Prove CLI interface runs cleanly via subprocess with exact arguments and exit codes."""
        # Clean run
        res = subprocess.run([
            sys.executable,
            str(INSTALLER_SCRIPT),
            "--source-root", str(self.source_root),
            "--state-dir", str(self.state_dir),
            "--plist-path", str(self.plist_path),
            "--template", str(TEMPLATE_PLIST),
        ], capture_output=True, text=True)

        self.assertEqual(res.returncode, 0, f"CLI execution failed:\n{res.stderr}")
        self.assertIn("Orchid-1 LaunchAgent Packaging Status", res.stdout)
        self.assertIn("LaunchAgent packaged and written. launchctl was NOT executed.", res.stdout)
        self.assertTrue(self.plist_path.exists())

        # Overwrite without backup should fail with non-zero exit code
        res_fail = subprocess.run([
            sys.executable,
            str(INSTALLER_SCRIPT),
            "--source-root", str(self.source_root),
            "--state-dir", str(self.state_dir),
            "--plist-path", str(self.plist_path),
        ], capture_output=True, text=True)
        self.assertNotEqual(res_fail.returncode, 0)
        self.assertIn("Refusing to overwrite without backup", res_fail.stderr)

    def test_generic_tmp_state_dir_refusal(self):
        """Prove refusal when state directory resolves to generic /tmp or /private/tmp."""
        with self.assertRaises(ValueError) as ctx:
            installer.render_plist(
                template_path=TEMPLATE_PLIST,
                source_root=self.source_root,
                state_dir=Path("/tmp"),
                policy_path=Path("/tmp/policy.json"),
                python_exe=sys.executable,
            )
        self.assertIn("generic /tmp", str(ctx.exception))

    def test_multiple_backups_unique_timestamping(self):
        """Prove sequential backups in the same backup directory receive distinct filenames."""
        self.plist_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.plist_path.write_bytes(b"VERSION_1")
        b1 = installer.backup_file(self.plist_path, self.backup_dir)

        self.plist_path.write_bytes(b"VERSION_2")
        b2 = installer.backup_file(self.plist_path, self.backup_dir)

        self.assertNotEqual(b1, b2)
        self.assertTrue(b1.exists())
        self.assertTrue(b2.exists())
        self.assertEqual(b1.read_bytes(), b"VERSION_1")
        self.assertEqual(b2.read_bytes(), b"VERSION_2")
        self.assertEqual(stat.S_IMODE(b1.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(b2.stat().st_mode), 0o600)

    def test_policy_replacement_with_and_without_backup(self):
        """Prove policy replacement requires backup and preserves exact previous policy bytes."""
        self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        pol = self.state_dir / "policy.json"
        old_pol = json.dumps({"enabled": True, "custom_setting": 999})
        pol.write_text(old_pol, encoding="utf-8")
        os.chmod(pol, 0o600)

        # Without backup dir -> raises RuntimeError
        with self.assertRaises(RuntimeError) as ctx:
            installer.ensure_policy(self.state_dir, backup_dir=None, replace=True)
        self.assertIn("Refusing to overwrite without backup", str(ctx.exception))

        # With backup dir -> backs up old policy and writes default
        p_path, replaced = installer.ensure_policy(self.state_dir, backup_dir=self.backup_dir, replace=True)
        self.assertTrue(replaced)
        backups = list(self.backup_dir.glob("policy.json*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(encoding="utf-8"), old_pol)
        self.assertEqual(stat.S_IMODE(backups[0].stat().st_mode), 0o600)
        new_data = json.loads(p_path.read_text(encoding="utf-8"))
        self.assertEqual(new_data, {"enabled": False, "monitor_enabled": False})

    def test_forbidden_patterns_rejection(self):
        """Prove validation detects and rejects credentials, remote URLs, and shell variables."""
        # Shell variable
        with self.assertRaises(ValueError) as ctx:
            installer.validate_forbidden_patterns("<string>$HOME/service</string>")
        self.assertIn("shell variable", str(ctx.exception))

        # Remote URL
        with self.assertRaises(ValueError) as ctx:
            installer.validate_forbidden_patterns("<string>https://api.orchid.remote</string>")
        self.assertIn("remote endpoint or URL", str(ctx.exception))

        # Credential
        with self.assertRaises(ValueError) as ctx:
            installer.validate_forbidden_patterns("<string>Bearer 1234567890abcdef</string>")
        self.assertIn("credential pattern", str(ctx.exception))

    def test_atomic_write_cleans_up_on_failure(self):
        """Prove atomic write unlinks temporary file and leaves target untouched on error."""
        self.plist_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.plist_path.write_bytes(b"ORIGINAL_TARGET_CONTENT")

        with patch("os.replace", side_effect=OSError("Disk full or simulated failure")):
            with self.assertRaises(OSError):
                installer.write_plist_atomic(
                    plist_path=self.plist_path,
                    content=b"NEW_PLIST_DATA",
                    backup_dir=self.backup_dir,
                )

        # Target file must remain untouched
        self.assertEqual(self.plist_path.read_bytes(), b"ORIGINAL_TARGET_CONTENT")
        # No temp files lingering in parent directory
        temp_files = [f for f in self.plist_path.parent.iterdir() if f.name.startswith(f".{self.plist_path.name}.")]
        self.assertEqual(temp_files, [])


if __name__ == "__main__":
    unittest.main()
