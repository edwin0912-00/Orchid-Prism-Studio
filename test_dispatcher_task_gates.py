"""Pre-claim Prism DAG and local-capacity gate regressions."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
import uuid

from attempts import Attempts
from board import Store
from dispatcher import DispatchRejected, Dispatcher
from migrations import migrate
from updater import Updater


class DispatcherTaskGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.store = Store(self.root / "state.sqlite", schema_version=2)
        self.state_dir = self.root / "state"
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.project_id = str(uuid.uuid4())
        now = time.time()
        with self.store.connect() as db:
            db.execute(
                "INSERT INTO prism_projects "
                "(id,key,workspace,owner_session_id,generation,created_at,name,goal,revision,policy_json,queue_paused,product_version) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (self.project_id, "gate-project", str(self.workspace), "owner-session", 1, now,
                 "Gate Project", "test", 1, "{}", 0, "0.0.1"),
            )

    def _job_task(self, key, *, dependencies=(), state="queued"):
        job_id = self.store.submit(key, key, str(self.workspace))
        with self.store.connect() as db:
            db.execute("UPDATE jobs SET state=?,version=version+1 WHERE id=?", (state, job_id))
            db.execute(
                "INSERT INTO prism_tasks "
                "(job_id,project_id,stream_id,title,criteria_json,paths_json,dependencies_json,acceptance_hash,repository_id,created_generation) "
                "VALUES(?,?,?,?,?,?,?,?,NULL,1)",
                (job_id, self.project_id, None, key, "[]", "[]", json.dumps(list(dependencies)), f"hash-{key}"),
            )
            db.execute("INSERT INTO prism_project_jobs(project_id,job_id) VALUES(?,?)", (self.project_id, job_id))
        return job_id

    def _dispatcher(self, runner, *, max_parallel=5, account_pool_id=None):
        route = {
            "id": "agy", "provider": "antigravity", "runtime": "antigravity",
            "executable": "/mock/bin/provider-runtime", "profile": "profile",
            "model": "example-antigravity-model", "effort": "high", "enabled": True,
            "trusted": True, "autostart_allowed": True,
            "mcp_config": {"mcpServers": {"prism": {"command": "/bin/prism"}}},
            "probe_native": lambda: {"provider": "antigravity", "identity_verified": True,
                                      "availability": "available", "raw_usage": {"windows": [{"usedPercent": 1}]},
                                      "observed": {"profile": "profile"},
                                      **({"account_pool_id": account_pool_id} if account_pool_id else {})},
            **({"account_pool_id": account_pool_id} if account_pool_id else {}),
        }
        dispatcher = Dispatcher(self.store, self.state_dir,
                                {"enabled": True, "routes": [route], "max_parallel": max_parallel},
                                runner=runner)
        # These focused tests exercise the pre-claim gate directly; controller
        # command admission is covered by the project API tests.
        dispatcher._command_for = lambda *_args, **_kwargs: None
        dispatcher._dependency_review_valid = lambda _job_id: True
        return dispatcher

    def test_active_v3_candidate_preflight_uses_v3_schema(self):
        migrate(self.store.path, version=3)
        self.store = Store(self.store.path, schema_version=3)
        self.state_dir.mkdir(mode=0o700)
        source = self.root / 'candidate-source'
        source.mkdir()
        (source / 'app.py').write_text('version = 3\n')
        updater = Updater(self.state_dir, schema_version=3)
        updater.stage_candidate(source, 'candidate-v3',
            provenance={'source': 'fixture', 'revision': 'v3'},
            runtime={'python': f'{sys.version_info.major}.{sys.version_info.minor}'},
            product_versions={'orchid': '0.0.1', 'prism': '0.0.1'},
            schema_version=3, checks={'verified': True})
        updater.promote('candidate-v3')
        dispatcher = self._dispatcher(lambda *_args, **_kwargs: self.fail('no native call expected'))
        self.assertEqual(dispatcher.updater.schema_version, 3)
        self.assertEqual(dispatcher.updater.validate_candidate('candidate-v3')['state'], 'valid')

    def test_unaccepted_dependency_rejects_before_claim_then_accepted_allows(self):
        dependency = self._job_task("dependency", state="running")
        target = self._job_task("target", dependencies=[dependency])
        calls = []

        def runner(argv, **kwargs):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, json.dumps({"run_id": "run-target", "status": "running"}), "")

        dispatcher = self._dispatcher(runner)
        with self.assertRaises(DispatchRejected) as error:
            dispatcher.start(target)
        self.assertEqual(error.exception.code, "dependency_not_ready")
        self.assertEqual(calls, [])
        with self.store.connect() as db:
            blocked = db.execute("SELECT state,owner,token FROM jobs WHERE id=?", (target,)).fetchone()
            self.assertEqual((blocked["state"], blocked["owner"], blocked["token"]), ("queued", None, None))
            db.execute("UPDATE jobs SET state='accepted',version=version+1 WHERE id=?", (dependency,))
        dispatcher._dependency_review_valid = lambda _job_id: False
        with self.assertRaises(DispatchRejected) as error:
            dispatcher.start(target)
        self.assertEqual(error.exception.code, "dependency_not_ready")
        dispatcher._dependency_review_valid = lambda _job_id: True
        result = dispatcher.start(target, route_id="agy")
        self.assertEqual(result["state"], "running")
        self.assertEqual(len(calls), 1)

    def test_uncertain_active_reservation_blocks_capacity_before_provider_call(self):
        active_job = self._job_task("uncertain", state="queued")
        target = self._job_task("target", state="queued")
        token = self.store.claim(active_job, "prism-dispatcher")
        attempts = Attempts(self.store)
        prepared = attempts.prepare(active_job, token, "uncertain-attempt", "hash", "antigravity", "agy")
        handle = {"runtime": "antigravity", "route_id": "agy", "profile": "profile",
                  "workspace": str(self.workspace), "run_id": "uncertain-run",
                  "requested_model": "example-antigravity-model", "effort": "high",
                  "account_pool_id": "pool-1"}
        attempts.acknowledge(prepared["id"], token, native_handle=handle)
        attempts.observe(prepared["id"], token, "needs_reconcile")
        calls = []
        dispatcher = self._dispatcher(lambda argv, **kwargs: calls.append(argv), max_parallel=1, account_pool_id="pool-1")
        with self.assertRaises(DispatchRejected) as error:
            dispatcher.start(target)
        self.assertEqual(error.exception.code, "capacity_exhausted")
        self.assertEqual(calls, [])
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT state FROM jobs WHERE id=?", (target,)).fetchone()["state"], "queued")

    def test_busy_other_route_does_not_consume_matching_route_limit(self):
        active_job = self._job_task("other-route", state="queued")
        target = self._job_task("route-target", state="queued")
        token = self.store.claim(active_job, "prism-dispatcher")
        attempts = Attempts(self.store)
        prepared = attempts.prepare(active_job, token, "other-route-attempt", "hash", "antigravity", "route-b")
        handle = {"runtime": "antigravity", "route_id": "route-b", "profile": "profile-b",
                  "workspace": str(self.workspace), "run_id": "other-route-run",
                  "requested_model": "example-antigravity-model", "effort": "high"}
        attempts.acknowledge(prepared["id"], token, native_handle=handle)
        route_b = {**self._dispatcher(lambda *_args, **_kwargs: None).routes["agy"],
                   "id": "route-b", "profile": "profile-b", "max_parallel": 1,
                   "probe_native": lambda: {"provider": "antigravity", "identity_verified": True,
                                             "availability": "available", "raw_usage": {"windows": [{"usedPercent": 1}]}}}
        calls = []
        dispatcher = self._dispatcher(lambda argv, **kwargs: calls.append(argv) or subprocess.CompletedProcess(
            argv, 0, json.dumps({"run_id": "target-run", "status": "running"}), ""))
        dispatcher.routes["agy"]["max_parallel"] = 1
        dispatcher.routes["route-b"] = route_b
        result = dispatcher.start(target, route_id="agy")
        self.assertEqual(result["state"], "running")
        self.assertEqual(len(calls), 1)

    def test_invalid_route_limit_rejects_before_provider_call(self):
        target = self._job_task("invalid-limit", state="queued")
        calls = []
        dispatcher = self._dispatcher(lambda argv, **kwargs: calls.append(argv), max_parallel=5)
        dispatcher.routes["agy"]["max_parallel"] = 0
        with self.assertRaises(DispatchRejected) as error:
            dispatcher.start(target)
        self.assertEqual(error.exception.code, "capacity_policy_invalid")
        self.assertEqual(calls, [])
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT state FROM jobs WHERE id=?", (target,)).fetchone()["state"], "queued")

    def test_dependency_is_project_scoped_for_read_only_work(self):
        unrelated_project = str(uuid.uuid4())
        other_workspace = self.root / "other-workspace"
        other_workspace.mkdir()
        now = time.time()
        with self.store.connect() as db:
            db.execute(
                "INSERT INTO prism_projects "
                "(id,key,workspace,owner_session_id,generation,created_at,name,goal,revision,policy_json,queue_paused,product_version) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (unrelated_project, "other-project", str(other_workspace), "owner-other", 1, now,
                 "Other", "test", 1, "{}", 0, "0.0.1"),
            )
        self._job_task("foreign-dependency", state="running")
        target = self.store.submit("other-target", "other-target", str(other_workspace))
        with self.store.connect() as db:
            db.execute(
                "INSERT INTO prism_tasks "
                "(job_id,project_id,stream_id,title,criteria_json,paths_json,dependencies_json,acceptance_hash,repository_id,created_generation) "
                "VALUES(?,?,?,?,?,?,?,?,NULL,1)",
                (target, unrelated_project, None, "other-target", "[]", "[]", "[]", "hash-other"),
            )
            db.execute("INSERT INTO prism_project_jobs(project_id,job_id) VALUES(?,?)", (unrelated_project, target))
        calls = []
        dispatcher = self._dispatcher(lambda argv, **kwargs: calls.append(argv) or subprocess.CompletedProcess(
            argv, 0, json.dumps({"run_id": "run-other", "status": "running"}), ""))
        result = dispatcher.start(target)
        self.assertEqual(result["state"], "running")
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
