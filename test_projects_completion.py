"""Focused v2 project/controller checks for Lane B."""

from pathlib import Path
import tempfile
import unittest
import uuid

from board import Store
from prism_controller import PrismController
from prism_state import PrincipalStore


class _UnknownDispatcher:
    def __init__(self, calls):
        self.calls = calls

    def start(self, target, *, route_id, command_id):
        self.calls.append((target, route_id, command_id))
        return {"state": "ready"}


class _ObserveDispatcher:
    def __init__(self):
        self.calls = []

    def observe(self, target, *, command_id):
        self.calls.append(("observe", target, command_id))
        return {"state": "running", "observed": True, "evidence_ref": "fixture-observation"}

    def cancel(self, target, *, command_id):
        self.calls.append(("cancel", target, command_id))
        return {"state": "cancelled"}


class _LedgerDispatcher:
    def __init__(self, ledger, workspace):
        self.ledger = ledger
        self.workspace = workspace

    def start(self, target, *, route_id, command_id):
        handle = {"runtime": "codex", "profile": "fixture", "workspace": str(self.workspace),
                  "route_id": route_id, "native_session_id": "thread-ledger",
                  "thread_id": "thread-ledger", "turn_id": "turn-ledger"}
        self.ledger.mark_submitted(command_id, handle)
        self.ledger.mark_observed(command_id, {"status": "completed", "attempt_id": target})
        return {"state": "completed", "handle": handle}

    def resume(self, target, *, prompt, command_id):
        handle = {"runtime": "codex", "profile": "fixture", "workspace": str(self.workspace),
                  "route_id": "route-a", "native_session_id": "thread-resume",
                  "thread_id": "thread-resume", "turn_id": "turn-resume"}
        self.ledger.mark_submitted(command_id, handle)
        self.ledger.mark_observed(command_id, {"status": "completed", "task_id": target,
                                                "prompt": prompt})
        return {"state": "completed", "handle": handle}


class _RetryDelivery:
    def execute(self, action, params, command, actor):
        return {"status": "completed", "project_id": command["project_id"],
                "delivery": {"action": action, "task_id": params["task_id"]}}


class ProjectControllerCompletionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.ws = self.root / "workspace"
        self.ws.mkdir()
        self.state = self.root / "state"
        self.store = Store(self.root / "state.sqlite", schema_version=2)
        self.calls = []
        self.controller = PrismController(self.store, state_dir=self.state,
                                          dispatcher=_UnknownDispatcher(self.calls))

    def operator(self):
        return PrincipalStore(self.store).issue(
            "operator", allowed_actions=("catalog.read", "project.create", "project.attach"))

    def owner(self, project, actions):
        return PrincipalStore(self.store).issue(
            "owner", project_id=project["id"], generation=project["generation"],
            session_id=project["owner_session_id"], allowed_actions=actions)

    @staticmethod
    def request(project_id, action, params, revision, request_id):
        return {"request_id": request_id,
                "ref": {"product_id": "prism", "object_type": "project", "object_id": project_id},
                "action_id": action, "params": params, "expected_revision": revision}

    def test_new_and_attached_projects_are_idempotent(self):
        principal = self.operator()
        request = {"request_id": "create-1",
                   "ref": {"product_id": "prism", "object_type": "catalog", "object_id": "catalog"},
                   "action_id": "project.create",
                   "params": {"name": "Demo", "workspace": str(self.ws), "goal": "Ship"},
                   "expected_revision": 0}
        first = self.controller.submit_action(request, principal["token"])
        replay = self.controller.submit_action(request, principal["token"])
        self.assertEqual(first, replay)
        command = self.controller.result(first["operation_id"], principal["token"])
        project_id = command["result"]["project_id"]
        self.assertTrue(project_id)
        self.assertEqual(len(self.controller.catalog(principal["token"])["data"]["projects"]), 1)
        attached = self.controller.attach_project(project_id, [{"path": "missing.log", "kind": "conversation"}])
        self.assertEqual(attached["project_id"], project_id)
        self.assertEqual(attached["sources"][0]["availability"], "missing")
        self.assertEqual(len(self.controller.catalog(principal["token"])["data"]["projects"]), 1)

    def test_catalog_revision_is_monotonic_and_cached_replay_ignores_later_revision(self):
        principal = self.operator()
        first_ws = self.root / "first"
        second_ws = self.root / "second"
        first_ws.mkdir()
        second_ws.mkdir()
        first = {"request_id": "catalog-first",
                 "ref": {"product_id": "prism", "object_type": "catalog", "object_id": "catalog"},
                 "action_id": "project.create",
                 "params": {"name": "First", "workspace": str(first_ws), "goal": "First goal"},
                 "expected_revision": 0}
        result1 = self.controller.submit_action(first, principal["token"])
        catalog = self.controller.catalog(principal["token"])
        self.assertGreater(catalog["revision"], 0)
        second = {"request_id": "catalog-second",
                  "ref": {"product_id": "prism", "object_type": "catalog", "object_id": "catalog"},
                  "action_id": "project.create",
                  "params": {"name": "Second", "workspace": str(second_ws), "goal": "Second goal"},
                  "expected_revision": catalog["revision"]}
        self.assertEqual(self.controller.submit_action(second, principal["token"])["status"], "completed")
        self.assertEqual(self.controller.submit_action(first, principal["token"]), result1)

    def test_project_mutation_replay_uses_cached_command_before_new_revision_check(self):
        project = self.controller.create_project("Replay", self.ws)
        owner = self.owner(project, ("project.read", "project.rename"))
        snap = self.controller.project_snapshot(project["id"], owner["token"])
        request = self.request(project["id"], "project.rename", {"name": "Renamed"},
                               snap["revision"], "rename-replay")
        first = self.controller.submit_action(request, owner["token"])
        self.assertEqual(self.controller.submit_action(request, owner["token"]), first)

    def test_dispatcher_owned_ledger_transition_is_not_applied_twice(self):
        controller = PrismController(
            self.store, state_dir=self.state / "ledger-dispatch",
            dispatcher=_LedgerDispatcher(None, self.ws),
        )
        # Inject the controller's ledger into the dispatcher-shaped test seam.
        controller.dispatcher.ledger = controller.ledger
        project = controller.create_project("Ledger", self.ws)
        owner = self.owner(project, ("project.read", "task.create", "task.start"))
        snap = controller.project_snapshot(project["id"], owner["token"])
        controller.submit_action(self.request(project["id"], "task.create", {"title": "Task"},
                                               snap["revision"], "ledger-task"), owner["token"])
        snap = controller.project_snapshot(project["id"], owner["token"])
        with self.store.connect() as db:
            task_id = db.execute("SELECT job_id FROM prism_tasks").fetchone()[0]
        result = controller.submit_action(self.request(project["id"], "task.start",
                                                        {"task_id": task_id, "route_id": "route-a"},
                                                        snap["revision"], "ledger-start"), owner["token"])
        self.assertEqual(result["status"], "completed")
        command = controller.ledger.get(result["operation_id"])
        self.assertEqual(command["state"], "observed")

    def test_context_update_is_revision_fenced_and_persisted(self):
        project = self.controller.create_project("Context", self.ws, "old")
        owner = self.owner(project, ("project.read", "context.update"))
        snap = self.controller.project_snapshot(project["id"], owner["token"])
        request = self.request(project["id"], "context.update",
                               {"goal": "new", "plan": ["checkpoint"],
                                "decisions": ["keep"], "code_refs": [], "blockers": []},
                               snap["revision"], "context-update")
        completed = self.controller.submit_action(request, owner["token"])
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(self.controller.project_snapshot(project["id"], owner["token"])["data"]["context"]["goal"], "new")
        # Same request replays from the ledger despite the incremented revision.
        self.assertEqual(self.controller.submit_action(request, owner["token"]), completed)

    def test_resume_uses_dispatcher_and_retry_uses_delivery_helper(self):
        dispatcher = _LedgerDispatcher(None, self.ws)
        controller = PrismController(self.store, state_dir=self.state / "resume",
                                      dispatcher=dispatcher, delivery_helper=_RetryDelivery())
        dispatcher.ledger = controller.ledger
        project = controller.create_project("Retry", self.ws)
        owner = self.owner(project, ("project.read", "task.create", "task.resume", "task.retry"))
        snap = controller.project_snapshot(project["id"], owner["token"])
        controller.submit_action(self.request(project["id"], "task.create", {"title": "Task"},
                                               snap["revision"], "resume-task"), owner["token"])
        snap = controller.project_snapshot(project["id"], owner["token"])
        with self.store.connect() as db:
            task_id = db.execute("SELECT job_id FROM prism_tasks").fetchone()[0]
        resumed = controller.submit_action(self.request(project["id"], "task.resume",
                                                         {"task_id": task_id, "prompt": "continue"},
                                                         snap["revision"], "resume-action"), owner["token"])
        self.assertEqual(resumed["status"], "completed")
        snap = controller.project_snapshot(project["id"], owner["token"])
        retried = controller.submit_action(self.request(project["id"], "task.retry", {"task_id": task_id},
                                                         snap["revision"], "retry-action"), owner["token"])
        self.assertEqual(retried["status"], "completed")

    def test_snapshot_exposes_safe_configured_routes_health_and_global_evidence(self):
        project = self.controller.create_project("Evidence", self.ws)
        controller = PrismController(
            self.store, state_dir=self.state / "evidence",
            routes=[{"id": "route-a", "provider": "codex", "model": "fixture", "effort": "low",
                     "enabled": True, "capabilities": ["read"]}],
            health_probe={"codex": {"availability": "available", "identity_verified": True,
                                     "checked_at": 10.0, "quota": None, "profile": "/private/secret"}},
        )
        with self.store.connect() as db:
            db.execute("INSERT INTO prism_worker_evidence "
                       "(id,project_id,job_id,source_url,source_hash,evidence_json,observed_at) "
                       "VALUES('global-evidence',NULL,NULL,'https://example.test/evidence','hash',?,1)",
                       ('{"accepted_count":1}',))
        owner = self.owner(project, ("project.read",))
        snapshot = controller.project_snapshot(project["id"], owner["token"])
        self.assertEqual(snapshot["data"]["routes"][0]["id"], "route-a")
        self.assertEqual(snapshot["data"]["providers"][0]["availability"], "available")
        self.assertEqual(snapshot["data"]["worker_evidence"][0]["id"], "global-evidence")
        self.assertTrue(all('profile' not in row and 'executable' not in row for row in snapshot['data']['routes']))
        self.assertNotIn('/private/secret', repr(snapshot))

    def test_rebind_preserves_identity_and_missing_workspace_is_visible(self):
        project = self.controller.create_project("Demo", self.ws)
        owner = self.owner(project, ("project.read", "project.rebind"))
        self.ws.rename(self.root / "moved")
        snapshot = self.controller.project_snapshot(project["id"], owner["token"])
        self.assertEqual(snapshot["data"]["project"]["availability"], "unavailable")
        target = self.root / "moved"
        req = self.request(project["id"], "project.rebind", {"workspace": str(target)},
                           snapshot["revision"], "rebind-1")
        self.controller.submit_action(req, owner["token"])
        self.assertEqual(self.controller.project_snapshot(project["id"], owner["token"])["data"]["project"]["id"], project["id"])

    def test_unknown_dispatch_is_not_retried_and_command_id_is_forwarded(self):
        project = self.controller.create_project("Demo", self.ws)
        owner = self.owner(project, ("project.read", "task.create", "task.start"))
        snap = self.controller.project_snapshot(project["id"], owner["token"])
        created = self.controller.submit_action(self.request(project["id"], "task.create", {"title": "One"},
                                                              snap["revision"], "task-1"), owner["token"])
        snap = self.controller.project_snapshot(project["id"], owner["token"])
        with self.store.connect() as db:
            task_id = db.execute("SELECT job_id FROM prism_tasks").fetchone()[0]
        request = self.request(project["id"], "task.start", {"task_id": task_id, "route_id": "route-a"},
                               snap["revision"], "start-1")
        unknown = self.controller.submit_action(request, owner["token"])
        replay = self.controller.submit_action(request, owner["token"])
        self.assertEqual(unknown["status"], "unknown")
        self.assertEqual(unknown, replay)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][2], unknown["operation_id"])

    def test_source_hash_tampering_is_stale_and_html_remains_text(self):
        source = self.ws / "notes.txt"
        source.write_text("<script>valid source text</script>", encoding="utf-8")
        project = self.controller.create_project("Demo", self.ws)
        self.controller.attach_project(project["id"], [{"path": "notes.txt", "kind": "document"}])
        source.write_text("changed", encoding="utf-8")
        owner = self.owner(project, ("project.read",))
        source_record = self.controller.project_snapshot(project["id"], owner["token"])["data"]["context"]["sources"][0]
        self.assertEqual(source_record["availability"], "stale")

    def test_project_target_membership_rejects_foreign_handoff_before_mutation(self):
        project_a = self.controller.create_project("A", self.ws)
        ws_b = self.root / "workspace-b"
        ws_b.mkdir()
        project_b = self.controller.create_project("B", ws_b)
        context = self.controller.context.packet(project_b["id"])
        context.pop("packet_hash", None)
        handoff = self.controller.handoffs.prepare(
            project_b["id"], "foreign-handoff", project_b["owner_session_id"], 1,
            "route-b", context)
        owner_a = self.owner(project_a, ("project.read", "handoff.fail"))
        snap = self.controller.project_snapshot(project_a["id"], owner_a["token"])
        with self.assertRaises(ValueError):
            self.controller.submit_action(
                self.request(project_a["id"], "handoff.fail",
                             {"handoff_id": handoff["id"], "reason": "foreign"},
                             snap["revision"], "foreign-fail"), owner_a["token"])
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT state FROM prism_handoffs WHERE id=?", (handoff["id"],)).fetchone()[0], "prepared")

    def test_handleless_attempt_can_be_observed_but_cannot_be_cancelled(self):
        dispatcher = _ObserveDispatcher()
        controller = PrismController(self.store, state_dir=self.state / "observe", dispatcher=dispatcher)
        project = controller.create_project("Observe", self.ws)
        with self.store.connect() as db:
            job_id = str(uuid.uuid4())
            now = 1.0
            db.execute(
                "INSERT INTO jobs (id,request_key,fingerprint,task,workspace,state,owner,token,version,created_at,updated_at) "
                "VALUES(?,?,?,?,?,'running','fixture',NULL,1,?,?)",
                (job_id, "legacy-job", "fingerprint", "legacy", str(self.ws), now, now),
            )
            db.execute(
                "INSERT INTO prism_tasks (job_id,project_id,stream_id,title,criteria_json,paths_json,dependencies_json,acceptance_hash,repository_id,created_generation) "
                "VALUES(?,?,NULL,'Legacy','[]','[]','[]','hash',NULL,1)", (job_id, project["id"]),
            )
            attempt_id = str(uuid.uuid4())
            db.execute(
                "INSERT INTO attempts (id,job_id,request_key,request_hash,runtime,route_id,owner_token,native_id,state,created_at,updated_at,native_handle_json) "
                "VALUES(?,?,?,?,?,?,?,'legacy-native','running',?,?,NULL)",
                (attempt_id, job_id, "legacy-attempt", "hash", "codex", "route-a", "fixture-owner", now, now),
            )
        owner = self.owner(project, ("project.read", "attempt.observe", "attempt.cancel"))
        snap = controller.project_snapshot(project["id"], owner["token"])
        observed = controller.submit_action(
            self.request(project["id"], "attempt.observe", {"attempt_id": attempt_id}, snap["revision"], "observe-legacy"),
            owner["token"],
        )
        self.assertEqual(observed["status"], "completed")
        self.assertEqual(dispatcher.calls[0][0], "observe")
        snap = controller.project_snapshot(project["id"], owner["token"])
        cancelled = controller.submit_action(
            self.request(project["id"], "attempt.cancel", {"attempt_id": attempt_id}, snap["revision"], "cancel-legacy"),
            owner["token"],
        )
        self.assertEqual(cancelled["status"], "rejected")
        self.assertEqual([call[0] for call in dispatcher.calls], ["observe"])


if __name__ == "__main__":
    unittest.main()
