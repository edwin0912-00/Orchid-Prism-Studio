"""Installer, active-candidate launcher, and Prism URL/CLI checks."""

import importlib.util
from contextlib import closing, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import plistlib
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import uuid
from unittest.mock import patch


ROOT = Path(__file__).resolve().parent


def load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


installer = load(ROOT / "packaging" / "install-prism.py", "prism_install")
launcher = load(ROOT / "packaging" / "prism-launcher.py", "prism_launcher")
import prism_cli
import service
from board import Store
from updater import UpdateError, Updater


class InstallCompletionTests(unittest.TestCase):
    def test_installer_cli_imports_from_another_working_directory(self):
        result = subprocess.run([sys.executable, str(ROOT / 'packaging/install-prism.py'), '--help'],
                                cwd=self.root, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('--validation-receipt', result.stdout)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.state = self.root / "state"
        self.install_root = self.root / "install"
        self.plist = self.root / "LaunchAgents" / "com.orchid-1.service.plist"
        self.app = self.install_root / "Prism URL Handler.app"

    def install(self, version="prism-test-1", activate=True):
        kwargs = dict(
            source_root=ROOT,
            state_dir=self.state,
            install_root=self.install_root,
            version=version,
            plist_path=self.plist,
            url_handler=self.app,
            service_python=sys.executable,
            mcp_python=sys.executable,
            use_osacompile=False,
            require_native_url=False,
        )
        if not activate:
            return installer.install(activate=False, **kwargs)
        staged = installer.install(activate=False, **kwargs)
        receipt = self.root / f"{version}.validation.json"
        receipt.write_text(json.dumps({
            "candidate_version": version,
            "source_hash": staged["candidate"]["source_hash"],
            "status": "verified",
            "checks": {"verified": True, "runtime_smoke": True},
        }), encoding="utf-8")
        os.chmod(receipt, 0o600)
        return installer.install(activate=True, validation_receipt=receipt, **kwargs)

    def old_v3_candidate(self):
        old_source = self.root / 'old-source'
        old_source.mkdir()
        for relative in ('service.py', 'orchid_mcp.py', *installer.BOOTSTRAP_FILES):
            target = old_source / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / relative, target)
        old = Updater(self.state, schema_version=3)
        staged = old.stage_candidate(old_source, 'old-v3', schema_version=3,
                                     provenance={'source': 'test', 'revision': 'old'},
                                     checks={'verified': True}, runtime=old.runtime,
                                     product_versions=old.product_versions)
        old.promote('old-v3')
        bootstrap = installer._materialize_bootstrap(
            self.install_root, 'old-v3', Path(staged['path']))
        installer._set_current_bootstrap(self.install_root, bootstrap)
        return old, bootstrap

    def test_installer_records_clean_linked_worktree_commit(self):
        repo = self.root / 'revision-repo'
        repo.mkdir()
        subprocess.run(['git', 'init', '-q', str(repo)], check=True, capture_output=True)
        subprocess.run(['git', '-C', str(repo), 'config', 'user.name', 'Prism Test'], check=True)
        subprocess.run(['git', '-C', str(repo), 'config', 'user.email', 'prism@example.test'], check=True)
        (repo / 'tracked.txt').write_text('source\n')
        subprocess.run(['git', '-C', str(repo), 'add', 'tracked.txt'], check=True)
        subprocess.run(['git', '-C', str(repo), 'commit', '-q', '-m', 'baseline'], check=True)
        linked = self.root / 'linked'
        subprocess.run(['git', '-C', str(repo), 'worktree', 'add', '-q', '-b', 'fixture', str(linked)],
                       check=True)
        commit = subprocess.check_output(['git', '-C', str(linked), 'rev-parse', 'HEAD'], text=True).strip()
        self.assertTrue((linked / '.git').is_file())
        self.assertEqual(installer._revision(linked), commit)

    def test_mcp_runtime_default_is_user_local_and_portable(self):
        expected = str(Path.home() / ".local/share/orchid-prism/mcp-runtime/bin/python")
        self.assertEqual((installer.DEFAULT_MCP_PYTHON, launcher.DEFAULT_MCP_PYTHON,
                          prism_cli.DEFAULT_MCP_PYTHON, service.DEFAULT_MCP_PYTHON),
                         (expected, expected, expected, expected))
        self.assertFalse((ROOT / "plugins/prism/.mcp.json").exists())

    def test_installer_stages_and_launcher_execs_only_active_candidate(self):
        result = self.install()
        self.assertEqual(result["candidate"]["metadata"]["schema_version"], 6)
        for relative in ('prism_deliberation.py', 'migrations/004_peer_deliberation.sql',
                         'migrations/005_reviewed_peer_tasks.sql',
                         'migrations/006_worker_usage.sql', 'prism_resources.py', 'prism_usage.py'):
            self.assertTrue((Path(result['candidate']['path']) / relative).is_file(), relative)
        self.assertEqual(result["promoted"]["version"], "prism-test-1")
        self.assertTrue(result["bootstrap"].is_dir())
        self.assertIn("bootstrap", str(result["bootstrap"]))
        active = json.loads((self.state / "active.json").read_text(encoding="utf-8"))
        self.assertEqual(active["version"], "prism-test-1")
        current = self.install_root / 'bootstrap' / 'current'
        self.assertTrue(current.is_symlink())
        self.assertEqual(current.resolve(), result['bootstrap'])
        with patch.object(launcher.os, "execv") as execv:
            launcher.exec_service(self.state, result["policy_file"], service_python=sys.executable)
        argv = execv.call_args.args[1]
        self.assertEqual(argv[0], sys.executable)
        self.assertEqual(argv[1], active["candidate_path"] + "/service.py")
        self.assertIn("--prism", argv)
        self.assertNotIn("launchctl", " ".join(argv))

    def test_tampered_candidate_and_pointer_are_refused(self):
        result = self.install()
        candidate = Path(result["candidate"]["path"])
        service = candidate / "service.py"
        service.write_text(service.read_text(encoding="utf-8") + "\n# tampered\n", encoding="utf-8")
        with self.assertRaises(UpdateError):
            launcher.resolve_active_candidate(self.state)

        # Restore a clean candidate in a fresh state, then tamper the managed path.
        self.tearDown()
        self.setUp()
        result = self.install()
        active_path = self.state / "active.json"
        pointer = json.loads(active_path.read_text(encoding="utf-8"))
        pointer["candidate_path"] = str(self.root / "outside")
        active_path.write_text(json.dumps(pointer), encoding="utf-8")
        with self.assertRaises(UpdateError):
            launcher.resolve_active_candidate(self.state)

    def test_rollback_backup_tampering_is_refused_and_new_candidate_remains(self):
        self.install("prism-test-1")
        self.install("prism-test-2")
        updater = Updater(self.state, schema_version=3)
        active = updater.active()
        backup = Path(active["previous_backup"])
        payload = json.loads(backup.read_text(encoding="utf-8"))
        payload["pointer"]["version"] = "tampered"
        backup.write_text(json.dumps(payload), encoding="utf-8")
        with self.assertRaises(UpdateError):
            updater.rollback()
        self.assertEqual(updater.active()["version"], "prism-test-2")
        self.assertTrue(Path(updater.active()["candidate_path"]).is_dir())

    def test_v3_database_refuses_v2_candidate_until_backup_is_restored(self):
        old_source = self.root / 'old-source'
        old_source.mkdir()
        for name in ('service.py', 'orchid_mcp.py'):
            (old_source / name).write_text('# old candidate\n', encoding='utf-8')
        old_updater = Updater(self.state, schema_version=2)
        old_updater.stage_candidate(old_source, 'old-v2',
            provenance={'source': 'test', 'revision': 'old'},
            runtime={'python': f'{sys.version_info.major}.{sys.version_info.minor}'},
            product_versions={'orchid': '0.0.1', 'prism': '0.0.1'},
            schema_version=2, checks={'verified': True})
        old_updater.promote('old-v2')
        self.install('new-v3')
        database = self.state / 'state.sqlite'
        Store(database, schema_version=2)
        v2_backup = self.root / 'v2-backup.sqlite'
        with closing(sqlite3.connect(database)) as source, closing(sqlite3.connect(v2_backup)) as target:
            source.backup(target)
        os.chmod(v2_backup, 0o600)
        Store(database, schema_version=3)
        self.assertEqual(launcher.resolve_active_candidate(self.state)['version'], 'new-v3')
        old_updater.rollback()
        with self.assertRaisesRegex(UpdateError, 'cannot read'):
            launcher.resolve_active_candidate(self.state)
        os.replace(v2_backup, database)
        self.assertEqual(launcher.resolve_active_candidate(self.state)['version'], 'old-v2')

    def test_cross_schema_host_write_failure_restores_old_candidate(self):
        old, bootstrap = self.old_v3_candidate()
        self.plist.parent.mkdir(parents=True)
        self.plist.write_bytes(b'old plist')
        self.app.mkdir(parents=True)
        (self.app / 'existing').write_text('keep', encoding='utf-8')

        build_url_handler = installer.build_url_handler

        def fail_live_url(path, **kwargs):
            if path == self.app:
                raise RuntimeError('simulated host write failure')
            return build_url_handler(path, **kwargs)

        with patch.object(installer, 'build_url_handler', side_effect=fail_live_url):
            with self.assertRaisesRegex(RuntimeError, 'simulated host write failure'):
                self.install('new-v5')

        self.assertEqual(old.active()['version'], 'old-v3')
        self.assertEqual((self.install_root / 'bootstrap/current').resolve(), bootstrap)
        self.assertEqual(self.plist.read_bytes(), b'old plist')
        self.assertEqual((self.app / 'existing').read_text(encoding='utf-8'), 'keep')
        self.assertEqual(launcher.resolve_active_candidate(self.state)['version'], 'old-v3')

    def test_v5_database_refuses_v3_candidate_until_paired_backup_is_restored(self):
        old, old_bootstrap = self.old_v3_candidate()
        old.pin_run('active-run', runtime=old.runtime, policy={'mode': 'read-only'})
        database = self.state / 'state.sqlite'
        store = Store(database, schema_version=3)
        project_id = str(uuid.uuid4())
        job_id = store.submit('release-job', 'preserve this job', self.root)
        with store.connect() as db:
            db.execute('INSERT INTO prism_projects '
                       '(id,key,workspace,owner_session_id,generation,created_at) '
                       'VALUES(?,?,?,?,?,?)',
                       (project_id, 'release-project', str(self.root), 'owner-native', 1, 1.0))
            db.execute('INSERT INTO native_sessions '
                       '(id,runtime,profile,native_session_id,workspace,handle_json,created_at,updated_at) '
                       'VALUES(?,?,?,?,?,?,?,?)',
                       ('session-ref', 'codex', 'fixture', 'native-thread', str(self.root), '{}', 1.0, 1.0))
        v3_backup = self.root / 'v3-backup.sqlite'
        with closing(sqlite3.connect(database)) as source, closing(sqlite3.connect(v3_backup)) as target:
            source.backup(target)
        os.chmod(v3_backup, 0o600)

        self.install('new-v5')
        Store(database, schema_version=5)
        self.assertEqual(launcher.resolve_active_candidate(self.state)['version'], 'new-v5')
        old.rollback(target_version='old-v3')
        with self.assertRaisesRegex(UpdateError, 'cannot read'):
            launcher.resolve_active_candidate(self.state)
        v5_backup = self.root / 'v5-preserved.sqlite'
        with closing(sqlite3.connect(database)) as source, closing(sqlite3.connect(v5_backup)) as target:
            source.backup(target)
        os.chmod(v5_backup, 0o600)

        os.replace(v3_backup, database)
        installer._restore_current_bootstrap(self.install_root, 'old-v3', 'new-v5')
        self.assertEqual(launcher.resolve_active_candidate(self.state)['version'], 'old-v3')
        self.assertEqual((self.install_root / 'bootstrap/current').resolve(), old_bootstrap)
        self.assertEqual(old.resolve_run('active-run')['source_version'], 'old-v3')
        with closing(sqlite3.connect(database)) as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 3)
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
            self.assertEqual(db.execute('SELECT id FROM prism_projects').fetchone()[0], project_id)
            self.assertEqual(db.execute('SELECT id FROM jobs').fetchone()[0], job_id)
            self.assertEqual(db.execute('SELECT native_session_id FROM native_sessions').fetchone()[0],
                             'native-thread')
        with closing(sqlite3.connect(v5_backup)) as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 5)

    def test_plist_write_failure_keeps_existing_host_file_and_v3_candidate(self):
        old, old_bootstrap = self.old_v3_candidate()
        self.plist.parent.mkdir(parents=True)
        self.plist.write_bytes(b'old plist')
        self.app.mkdir(parents=True)
        (self.app / 'existing').write_text('keep', encoding='utf-8')
        write_plist = installer.INSTALLER.write_plist_atomic

        def fail_live_plist(path, content, backup_dir=None):
            if path == self.plist:
                path.write_bytes(b'partial new plist')
                raise OSError('simulated plist write failure')
            return write_plist(path, content, backup_dir=backup_dir)

        with patch.object(installer.INSTALLER, 'write_plist_atomic', side_effect=fail_live_plist):
            with self.assertRaisesRegex(OSError, 'simulated plist write failure'):
                self.install('new-v5')

        self.assertEqual(old.active()['version'], 'old-v3')
        self.assertEqual((self.install_root / 'bootstrap/current').resolve(), old_bootstrap)
        self.assertEqual(self.plist.read_bytes(), b'old plist')
        self.assertEqual((self.app / 'existing').read_text(encoding='utf-8'), 'keep')

    def test_plist_and_native_url_handler_are_reviewable_without_launchctl(self):
        result = self.install(activate=False)
        self.assertIsNone(result["promoted"])
        self.assertFalse(result["url_handler"]["supported"])
        self.assertFalse((self.state / "active.json").exists())
        self.assertEqual(result["plist_path"], result["staged_plist_path"])
        self.assertEqual(result["url_handler"]["path"], result["staged_url_handler"])
        self.assertFalse(self.plist.exists())
        self.assertFalse(self.app.exists())
        plist = plistlib.loads(result["plist_path"].read_bytes())
        self.assertEqual(plist["Label"], "com.orchid-1.service")
        args = plist["ProgramArguments"]
        self.assertEqual(args[0], sys.executable)
        self.assertIn("--mode", args)
        self.assertNotIn("launchctl", result["plist_path"].read_text(encoding="utf-8"))
        info = plistlib.loads((result["url_handler"]["path"] / "Contents" / "Info.plist").read_bytes())
        self.assertEqual(info["CFBundleIdentifier"], "local.prism.url-handler")
        self.assertEqual(info["CFBundleURLTypes"], [])

    def test_native_url_install_fails_clearly_without_osacompile(self):
        with self.assertRaises(RuntimeError):
            installer.install(
                source_root=ROOT, state_dir=self.state, install_root=self.install_root,
                version="needs-native-url", plist_path=self.plist, url_handler=self.app,
                service_python=sys.executable, mcp_python=sys.executable,
                use_osacompile=False, require_native_url=True, activate=False,
            )

    def test_activation_requires_a_hash_bound_validation_receipt(self):
        self.plist.parent.mkdir(parents=True, exist_ok=True)
        self.plist.write_bytes(b"existing plist")
        self.app.mkdir(parents=True)
        (self.app / "existing").write_text("keep", encoding="utf-8")
        with self.assertRaises(UpdateError):
            installer.install(
                source_root=ROOT, state_dir=self.state, install_root=self.install_root,
                version="needs-receipt", plist_path=self.plist, url_handler=self.app,
                service_python=sys.executable, mcp_python=sys.executable,
                use_osacompile=False, require_native_url=False, activate=True,
            )
        self.assertFalse((self.state / "active.json").exists())
        self.assertEqual(self.plist.read_bytes(), b"existing plist")
        self.assertEqual((self.app / "existing").read_text(encoding="utf-8"), "keep")

    def test_promotion_failure_leaves_requested_host_entrypoints_unchanged(self):
        staged = self.install("promotion-failure", activate=False)
        self.plist.parent.mkdir(parents=True, exist_ok=True)
        self.plist.write_bytes(b"existing plist")
        self.app.mkdir(parents=True)
        (self.app / "existing").write_text("keep", encoding="utf-8")
        receipt = self.root / "promotion-failure.validation.json"
        receipt.write_text(json.dumps({
            "candidate_version": "promotion-failure",
            "source_hash": staged["candidate"]["source_hash"],
            "status": "verified", "checks": {"verified": True},
        }), encoding="utf-8")
        with patch.object(installer.Updater, "promote", side_effect=UpdateError("simulated promotion failure")):
            with self.assertRaises(UpdateError):
                installer.install(
                    source_root=ROOT, state_dir=self.state, install_root=self.install_root,
                    version="promotion-failure", plist_path=self.plist, url_handler=self.app,
                    service_python=sys.executable, mcp_python=sys.executable,
                    use_osacompile=False, require_native_url=False, activate=True,
                    validation_receipt=receipt,
                )
        self.assertEqual(self.plist.read_bytes(), b"existing plist")
        self.assertEqual((self.app / "existing").read_text(encoding="utf-8"), "keep")
        self.assertFalse((self.state / "active.json").exists())

    def test_cli_open_validates_uuid_and_only_posts_selected_project(self):
        self.install()
        project = str(uuid.uuid4())

        class Client:
            def __init__(self):
                self.calls = []

            def request(self, method, path, data=None):
                self.calls.append((method, path, data))
                return {"project_id": data["project_id"], "surface": "local-browser"}

        client = Client()
        result = prism_cli.open_project(f"prism://project/{project}", self.state, client=client)
        self.assertEqual(result["project_id"], project)
        self.assertEqual(client.calls, [("POST", "/prism/open", {"project_id": project})])
        with self.assertRaises(ValueError):
            prism_cli.parse_project_target(f"prism://project/{project}?dispatch=true")
        with self.assertRaises(ValueError):
            prism_cli.parse_project_target("prism://project/../other")

    def test_cli_open_launches_only_validated_loopback_url(self):
        project = str(uuid.uuid4())
        url = f"http://127.0.0.1:43123/index.html?project_id={project}#bootstrap=0123456789abcdef"
        with patch.object(prism_cli, "open_project", return_value={"url": url, "project_id": project}), \
                patch.object(prism_cli, "open_browser") as browser:
            self.assertEqual(prism_cli.main(["--state-dir", str(self.state), "open", project]), 0)
        browser.assert_called_once_with(url)
        with self.assertRaises(ValueError):
            prism_cli.validate_loopback_url("https://example.com/index.html#bootstrap=0123456789abcdef")

    def test_monitor_opener_keeps_one_use_url_out_of_tool_result(self):
        project = str(uuid.uuid4())
        url = f"http://127.0.0.1:43123/index.html?project_id={project}#bootstrap=0123456789abcdef"
        with patch.object(prism_cli, "open_project", return_value={"url": url, "project_id": project}), \
                patch.object(prism_cli, "open_browser") as browser:
            result = prism_cli.open_monitor(project, self.state)
        launched = browser.call_args.args[0]
        self.assertIn("screen=workers", launched)
        self.assertEqual(prism_cli.validate_loopback_url(launched), launched)
        self.assertEqual(result, {"opened": True, "project_id": project, "surface": "local-browser-monitor"})
        self.assertNotIn("bootstrap", json.dumps(result))
        output = StringIO()
        with patch.object(prism_cli, "open_project", return_value={"url": url, "project_id": project}), \
                patch.object(prism_cli, "open_browser"), redirect_stdout(output):
            self.assertEqual(prism_cli.main(["--state-dir", str(self.state), "open", project, "--monitor"]), 0)
        self.assertNotIn("bootstrap", output.getvalue())
        with self.assertRaises(ValueError):
            prism_cli.monitor_url(url, str(uuid.uuid4()))
        with self.assertRaises(ValueError):
            prism_cli.validate_loopback_url(url.replace("#bootstrap", "&screen=admin#bootstrap"))

    def test_bootstrap_and_cli_survive_source_checkout_relocation(self):
        source = self.root / "source-copy"
        shutil.copytree(ROOT, source, symlinks=False,
                        ignore=shutil.ignore_patterns(".git", ".worktrees", ".artifacts", "__pycache__"))
        state = self.root / "relocated-state"
        install_root = self.root / "relocated-install"
        plist = self.root / "relocated.plist"
        app = install_root / "Prism URL Handler.app"
        staged = installer.install(
            source_root=source, state_dir=state, install_root=install_root,
            version="relocated-v1", plist_path=plist, url_handler=app,
            service_python=sys.executable, mcp_python=sys.executable,
            use_osacompile=False, require_native_url=False, activate=False,
        )
        receipt = self.root / "relocated.validation.json"
        receipt.write_text(json.dumps({
            "candidate_version": "relocated-v1",
            "source_hash": staged["candidate"]["source_hash"],
            "status": "verified", "checks": {"verified": True},
        }), encoding="utf-8")
        os.chmod(receipt, 0o600)
        staged = installer.install(
            source_root=source, state_dir=state, install_root=install_root,
            version="relocated-v1", plist_path=plist, url_handler=app,
            service_python=sys.executable, mcp_python=sys.executable,
            use_osacompile=False, require_native_url=False, activate=True,
            validation_receipt=receipt,
        )
        bootstrap = staged["bootstrap"]
        plist_data = plistlib.loads(plist.read_bytes())
        self.assertIn(str(bootstrap / "packaging" / "prism-launcher.py"), plist_data["ProgramArguments"])
        self.assertNotIn(str(source), plist_data["ProgramArguments"])
        relocated = self.root / "source-renamed"
        source.rename(relocated)
        bootstrap_launcher = load(bootstrap / "packaging" / "prism-launcher.py", "relocated_launcher")
        resolved = bootstrap_launcher.resolve_active_candidate(state)
        self.assertEqual(resolved["version"], "relocated-v1")

        bootstrap_cli = load(bootstrap / "prism_cli.py", "relocated_cli")
        project = str(uuid.uuid4())

        class Client:
            def request(self, method, path, data=None):
                self.call = (method, path, data)
                return {"project_id": data["project_id"]}

        client = Client()
        result = bootstrap_cli.open_project(project, state, client=client)
        self.assertEqual(result["project_id"], project)
        self.assertEqual(client.call, ("POST", "/prism/open", {"project_id": project}))


if __name__ == "__main__":
    unittest.main()
