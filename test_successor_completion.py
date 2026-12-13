"""Successor readiness and generation-fence checks."""

from pathlib import Path
import json
import tempfile
import unittest

from board import Store
from prism_controller import PrismController
from prism_state import CommandLedger, PrincipalStore


class _Runtime:
    def __init__(self, workspace, *, valid=True, proof="correct", states=None, resume_states=None):
        self.workspace = workspace
        self.valid = valid
        self.proof = proof
        self.states = list(states or ["awaiting_review"])
        self.starts = 0
        self.last_packet = None
        self.resume_states = list(resume_states or [])
        self.resumes = 0
        self.context_reader = None
        self.context_read = None

    def start(self, packet):
        self.starts += 1
        self.last_packet = packet
        if "prompt" not in packet or not packet.get("read_only"):
            raise AssertionError("read-only dispatch packet must contain prompt")
        if not self.valid:
            return {"state": "ready"}
        return {"state": "running", "handle": {
            "runtime": "codex", "profile": "fixture", "workspace": str(self.workspace),
            "route_id": "route-b", "native_session_id": "thread-b", "thread_id": "thread-b",
            "turn_id": "turn-b",
        }}

    def observe(self, handle):
        if self.context_reader is not None and self.context_read is None:
            token = Path(self.last_packet["principal_file"]).read_text(encoding="utf-8")
            self.context_read = self.context_reader(token)
        state = self.states.pop(0) if self.states else "awaiting_review"
        return {"state": state, "observed": True, "handle": handle}

    def result(self, handle):
        if self.proof == "wrong":
            output = {"packet_hash": "wrong", "source_revision": "wrong", "goal": "wrong", "read_only": True}
        elif self.proof == "missing":
            output = {"read_only": True}
        else:
            packet = self.last_packet["prompt"]
            challenge = json.loads(packet.split("\n", 1)[1])["challenge"]
            output = {"packet_hash": challenge["packet_hash"], "source_revision": challenge["source_revision"],
                      "goal": challenge["goal"], "read_only": True,
                      "context_read": {"project_id": self.context_read["data"]["project"]["id"],
                                       "generation": self.context_read["data"]["project"]["generation"],
                                       "revision": self.context_read["data"]["project"]["revision"],
                                       "goal": self.context_read["data"]["project"]["goal"],
                                       "packet_hash": challenge["packet_hash"]}}
        return {"state": "awaiting_review", "observed": True, "evidence_ref": "turn-evidence", "output": json.dumps(output)}

    def resume(self, handle, packet):
        if not packet.get("principal_file") or not packet.get("prompt") or packet.get("read_only") is not handle.get("read_only", True):
            raise AssertionError("owner continuation must preserve scoped resume packet")
        self.resumes += 1
        state = self.resume_states.pop(0) if self.resume_states else "completed"
        receipt = {"state": state, "observed": True, "handle": handle}
        if state == "completed":
            receipt["result"] = {"status": "completed", "output": "continued"}
        return receipt

    def cancel(self, handle):
        return {"state": "cancelled", "observed": True, "handle": handle}


class SuccessorCompletionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name).resolve()
        self.workspace = root / "workspace"
        self.workspace.mkdir()
        self.store = Store(root / "state.sqlite", schema_version=2)

    def owner(self, controller, project, actions):
        return PrincipalStore(self.store).issue(
            "owner", project_id=project["id"], generation=project["generation"],
            session_id=project["owner_session_id"], allowed_actions=actions)

    def request(self, project, action, params, revision, key):
        return {"request_id": key,
                "ref": {"product_id": "prism", "object_type": "project", "object_id": project["id"]},
                "action_id": action, "params": params, "expected_revision": revision}

    def wire_context_reader(self, controller, runtime, project):
        original = controller.principals.issue

        def issue(*args, **kwargs):
            issued = original(*args, **kwargs)
            if args and args[0] == "worker":
                runtime.context_reader = lambda token: controller.project_snapshot(project["id"], token)
            return issued

        controller.principals.issue = issue

    def test_native_proof_is_required_and_failed_handoff_preserves_incumbent(self):
        controller = PrismController(self.store, state_dir=Path(self.tmp.name).resolve() / "state",
                                      runtime_factory=lambda route: _Runtime(self.workspace, valid=False))
        project = controller.create_project("Successor", self.workspace)
        owner = self.owner(controller, project, ("project.read", "handoff.prepare", "handoff.fail"))
        snap = controller.project_snapshot(project["id"], owner["token"])
        result = controller.submit_action(self.request(project, "handoff.prepare", {"route_id": "route-b"},
                                                        snap["revision"], "prepare-1"), owner["token"])
        self.assertEqual(result["status"], "unknown")
        with self.store.connect() as db:
            handoff = db.execute("SELECT id FROM prism_handoffs").fetchone()[0]
            incumbent = db.execute("SELECT owner_session_id,generation FROM prism_projects").fetchone()
        self.assertEqual((incumbent[0], incumbent[1]), (project["owner_session_id"], 1))
        snap = controller.project_snapshot(project["id"], owner["token"])
        failed = controller.submit_action(self.request(project, "handoff.fail",
                                                        {"handoff_id": handoff, "reason": "readiness unavailable"},
                                                        snap["revision"], "fail-1"), owner["token"])
        self.assertEqual(failed["status"], "completed")
        self.assertTrue(controller.handoffs.can_control(project["id"], project["owner_session_id"], 1))

    def test_read_only_packet_contains_prompt_and_first_running_poll_stays_prepared(self):
        runtime = _Runtime(self.workspace, states=["running", "completed"])
        controller = PrismController(self.store, state_dir=Path(self.tmp.name).resolve() / "prompt-state",
                                      runtime_factory=lambda route: runtime)
        project = controller.create_project("Prompt", self.workspace, "read-only goal")
        self.wire_context_reader(controller, runtime, project)
        owner = self.owner(controller, project, ("project.read", "handoff.prepare"))
        snap = controller.project_snapshot(project["id"], owner["token"])
        started = controller.submit_action(self.request(project, "handoff.prepare", {"route_id": "route-b"},
                                                         snap["revision"], "prompt-1"), owner["token"])
        self.assertEqual(started["status"], "accepted")
        self.assertIn("packet_hash", runtime.last_packet["prompt"])
        self.assertIn("source_revision", runtime.last_packet["prompt"])
        self.assertTrue(runtime.last_packet["read_only"])
        handoff_projection = controller.project_snapshot(project["id"], owner["token"])["data"]["handoffs"]
        self.assertEqual(set(handoff_projection[0]), {
            "id", "state", "target_route_id", "candidate_native_id", "observed_at",
        })
        first = controller.result(started["operation_id"], owner["token"])
        self.assertEqual(first["state"], "submitted")
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT state FROM prism_handoffs").fetchone()[0], "prepared")
        second = controller.result(started["operation_id"], owner["token"])
        self.assertEqual(second["result"]["status"], "completed")
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT state FROM prism_handoffs").fetchone()[0], "ready")

    def test_wrong_or_missing_completed_proof_is_rejected_without_activation(self):
        for proof in ("wrong", "missing"):
            with self.subTest(proof=proof):
                runtime = _Runtime(self.workspace, proof=proof)
                controller = PrismController(self.store, state_dir=Path(self.tmp.name).resolve() / ("proof-" + proof),
                                              runtime_factory=lambda route, runtime=runtime: runtime)
                project = controller.create_project("Proof", self.workspace, "goal")
                self.wire_context_reader(controller, runtime, project)
                owner = self.owner(controller, project, ("project.read", "handoff.prepare"))
                snap = controller.project_snapshot(project["id"], owner["token"])
                started = controller.submit_action(self.request(project, "handoff.prepare", {"route_id": "route-b"},
                                                                 snap["revision"], "proof-" + proof), owner["token"])
                rejected = controller.result(started["operation_id"], owner["token"])
                self.assertEqual(rejected["result"]["status"], "rejected")
                self.assertTrue(controller.handoffs.can_control(project["id"], project["owner_session_id"], 1))

    def test_source_revision_drift_rejects_completed_candidate(self):
        runtime = _Runtime(self.workspace)
        controller = PrismController(self.store, state_dir=Path(self.tmp.name).resolve() / "drift-state",
                                      runtime_factory=lambda route: runtime)
        project = controller.create_project("Drift", self.workspace, "goal")
        self.wire_context_reader(controller, runtime, project)
        owner = self.owner(controller, project, ("project.read", "handoff.prepare"))
        snap = controller.project_snapshot(project["id"], owner["token"])
        started = controller.submit_action(self.request(project, "handoff.prepare", {"route_id": "route-b"},
                                                         snap["revision"], "drift-1"), owner["token"])
        (self.workspace / "changed.txt").write_text("drift", encoding="utf-8")
        rejected = controller.result(started["operation_id"], owner["token"])
        self.assertEqual(rejected["result"]["status"], "rejected")
        self.assertTrue(controller.handoffs.can_control(project["id"], project["owner_session_id"], 1))

    def test_restart_poll_completes_existing_candidate_without_starting_again(self):
        runtime = _Runtime(self.workspace, states=["running", "completed"])
        state_dir = Path(self.tmp.name).resolve() / "restart-state"
        controller = PrismController(self.store, state_dir=state_dir, runtime_factory=lambda route: runtime)
        project = controller.create_project("Restart", self.workspace, "goal")
        self.wire_context_reader(controller, runtime, project)
        owner = self.owner(controller, project, ("project.read", "handoff.prepare"))
        snap = controller.project_snapshot(project["id"], owner["token"])
        started = controller.submit_action(self.request(project, "handoff.prepare", {"route_id": "route-b"},
                                                         snap["revision"], "restart-1"), owner["token"])
        self.assertEqual(runtime.starts, 1)
        restarted = PrismController(self.store, state_dir=state_dir, runtime_factory=lambda route: runtime)
        self.assertEqual(restarted.result(started["operation_id"], owner["token"])["state"], "submitted")
        completed = restarted.result(started["operation_id"], owner["token"])
        self.assertEqual(completed["result"]["status"], "completed")
        self.assertEqual(runtime.starts, 1)

    def test_worker_cannot_activate_verified_successor(self):
        runtime = _Runtime(self.workspace)
        controller = PrismController(self.store, state_dir=Path(self.tmp.name).resolve() / "state",
                                      runtime_factory=lambda route: runtime)
        project = controller.create_project("Successor", self.workspace)
        self.wire_context_reader(controller, runtime, project)
        owner = self.owner(controller, project, ("project.read", "handoff.prepare", "handoff.activate"))
        snap = controller.project_snapshot(project["id"], owner["token"])
        prepared = controller.submit_action(self.request(project, "handoff.prepare", {"route_id": "route-b"},
                                                          snap["revision"], "prepare-2"), owner["token"])
        prepared = controller.result(prepared["operation_id"], owner["token"])
        self.assertEqual(prepared["result"]["status"], "completed")
        with self.store.connect() as db:
            handoff = db.execute("SELECT id FROM prism_handoffs").fetchone()[0]
        worker = PrincipalStore(self.store).issue(
            "worker", project_id=project["id"], generation=1, session_id="worker-1",
            allowed_actions=("project.read", "handoff.activate"))
        snap = controller.project_snapshot(project["id"], owner["token"])
        with self.assertRaises(ValueError):
            controller.submit_action(self.request(project, "handoff.activate", {"handoff_id": handoff},
                                                  snap["revision"], "activate-worker"), worker["token"])
        self.assertTrue(controller.handoffs.can_control(project["id"], project["owner_session_id"], 1))

    def test_global_operator_uses_incumbent_owner_for_successor_actions(self):
        runtime = _Runtime(self.workspace)
        controller = PrismController(self.store, state_dir=Path(self.tmp.name).resolve() / "operator-state",
                                      runtime_factory=lambda route: runtime)
        project = controller.create_project("Operator", self.workspace)
        self.wire_context_reader(controller, runtime, project)
        operator = PrincipalStore(self.store).issue(
            "operator", allowed_actions=("project.read", "project.events", "handoff.prepare", "handoff.activate", "owner.continue"))
        snap = controller.project_snapshot(project["id"], operator["token"])
        prepared = controller.submit_action(self.request(project, "handoff.prepare", {"route_id": "route-b"},
                                                          snap["revision"], "operator-prepare"), operator["token"])
        prepared = controller.result(prepared["operation_id"], operator["token"])
        self.assertEqual(prepared["result"]["status"], "completed")
        with self.store.connect() as db:
            handoff = db.execute("SELECT id FROM prism_handoffs").fetchone()[0]
        snap = controller.project_snapshot(project["id"], operator["token"])
        activated = controller.submit_action(self.request(project, "handoff.activate", {"handoff_id": handoff},
                                                          snap["revision"], "operator-activate"), operator["token"])
        self.assertEqual(activated["status"], "completed")
        self.assertTrue(controller.handoffs.can_control(project["id"], "thread-b", 2))
        snap = controller.project_snapshot(project["id"], operator["token"])
        continued = controller.submit_action(self.request(project, "owner.continue",
                                                           {"handoff_id": handoff, "prompt": "operator check"},
                                                           snap["revision"], "operator-continue"), operator["token"])
        self.assertEqual(continued["status"], "completed")

    def test_preparation_principal_promotes_to_owner_only_on_activation(self):
        runtime = _Runtime(self.workspace)
        controller = PrismController(self.store, state_dir=Path(self.tmp.name).resolve() / "promotion-state",
                                      runtime_factory=lambda route: runtime)
        project = controller.create_project("Promotion", self.workspace, "goal")
        self.wire_context_reader(controller, runtime, project)
        owner = self.owner(controller, project, ("project.read", "project.rename",
                                                  "handoff.prepare", "handoff.activate"))
        captured = {}
        issue = controller.principals.issue

        def capture(*args, **kwargs):
            value = issue(*args, **kwargs)
            if args and args[0] == "worker":
                captured.update(value)
            return value

        controller.principals.issue = capture
        snap = controller.project_snapshot(project["id"], owner["token"])
        started = controller.submit_action(self.request(project, "handoff.prepare", {"route_id": "route-b"},
                                                         snap["revision"], "promotion-prepare"), owner["token"])
        controller.result(started["operation_id"], owner["token"])
        prep_token = captured["token"]
        snap = controller.project_snapshot(project["id"], owner["token"])
        with self.assertRaises(ValueError):
            controller.submit_action(self.request(project, "project.rename", {"name": "blocked"},
                                                  snap["revision"], "prep-before"), prep_token)
        with self.store.connect() as db:
            handoff = db.execute("SELECT id FROM prism_handoffs WHERE state='ready'").fetchone()[0]
        activated = controller.submit_action(self.request(project, "handoff.activate",
                                                          {"handoff_id": handoff}, snap["revision"],
                                                          "promotion-activate"), owner["token"])
        self.assertEqual(activated["status"], "completed")
        snap = controller.project_snapshot(project["id"], prep_token)
        renamed = controller.submit_action(self.request(project, "project.rename", {"name": "after"},
                                                        snap["revision"], "prep-after"), prep_token)
        self.assertEqual(renamed["status"], "completed")
        with self.assertRaises(ValueError):
            controller.project_snapshot(project["id"], owner["token"])
        snap = controller.project_snapshot(project["id"], prep_token)
        continuation = self.request(project, "owner.continue", {"handoff_id": handoff, "prompt": "continue"},
                                     snap["revision"], "owner-continue")
        runtime.resume_states = ["running", "completed"]
        runtime.states = ["running", "completed"]
        resumed = controller.submit_action(continuation, prep_token)
        self.assertEqual(resumed["status"], "accepted")
        polled = controller.result(resumed["operation_id"], prep_token)
        self.assertEqual(polled["state"], "submitted")
        completed = controller.result(resumed["operation_id"], prep_token)
        self.assertEqual(completed["state"], "observed")
        self.assertEqual(runtime.resumes, 1)

    def test_handoff_fail_revokes_preparation_and_cancels_exact_pending_candidate(self):
        runtime = _Runtime(self.workspace, states=["running"])
        controller = PrismController(self.store, state_dir=Path(self.tmp.name).resolve() / "fail-state",
                                      runtime_factory=lambda route: runtime)
        project = controller.create_project("Fail", self.workspace, "goal")
        owner = self.owner(controller, project, ("project.read", "handoff.prepare", "handoff.fail"))
        snap = controller.project_snapshot(project["id"], owner["token"])
        started = controller.submit_action(self.request(project, "handoff.prepare", {"route_id": "route-b"},
                                                         snap["revision"], "fail-prepare"), owner["token"])
        with self.store.connect() as db:
            handoff = db.execute("SELECT id FROM prism_handoffs").fetchone()[0]
            summary = json.loads(db.execute("SELECT summary_json FROM prism_context_sources WHERE location=?",
                                           (f"handoff:{handoff}",)).fetchone()[0])
            prep_id = summary["candidate_principal"]
        snap = controller.project_snapshot(project["id"], owner["token"])
        failed = controller.submit_action(self.request(project, "handoff.fail",
                                                        {"handoff_id": handoff, "reason": "operator discarded"},
                                                        snap["revision"], "fail-pending"), owner["token"])
        self.assertEqual(failed["status"], "completed")
        self.assertEqual(runtime.starts, 1)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT state FROM prism_handoffs WHERE id=?", (handoff,)).fetchone()[0], "failed")
            self.assertEqual(db.execute("SELECT revoked FROM prism_principals WHERE id=?", (prep_id,)).fetchone()[0], 1)
            self.assertIn(controller.ledger.get(started["operation_id"])["state"], {"observed", "unknown"})

    def test_unknown_start_recovers_exact_journal_without_second_start(self):
        runtime = _Runtime(self.workspace)
        state_dir = Path(self.tmp.name).resolve() / "journal-state"
        controller = PrismController(self.store, state_dir=state_dir, runtime_factory=lambda route: runtime)
        project = controller.create_project("Journal", self.workspace, "goal")
        self.wire_context_reader(controller, runtime, project)
        owner = self.owner(controller, project, ("project.read", "handoff.prepare"))
        original_persist = controller._persist_handoff_observation
        controller._persist_handoff_observation = lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("crash after ack"))
        snap = controller.project_snapshot(project["id"], owner["token"])
        started = controller.submit_action(self.request(project, "handoff.prepare", {"route_id": "route-b"},
                                                         snap["revision"], "journal-prepare"), owner["token"])
        controller._persist_handoff_observation = original_persist
        self.assertEqual(started["status"], "unknown")
        command_id = started["operation_id"]
        state_root = state_dir / "native-commands"
        state_root.mkdir(parents=True)
        state_file = state_root / f"{command_id}.json"
        state_file.write_text(json.dumps({
            "command_id": command_id, "attempt_id": "handoff-journal", "phase": "turn_observed",
            "route_id": "route-b", "workspace": str(self.workspace), "handle": {
                "runtime": "codex", "profile": "fixture", "workspace": str(self.workspace),
                "route_id": "route-b", "native_session_id": "thread-b", "thread_id": "thread-b",
                "turn_id": "turn-b",
            },
        }), encoding="utf-8")
        state_file.chmod(0o644)
        self.assertIsNone(controller._native_journal(command_id, 'route-b'))
        state_file.chmod(0o600)
        recovered = controller.result(command_id, owner["token"])
        self.assertEqual(recovered["state"], "reconciled")
        self.assertEqual(runtime.starts, 1)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT state FROM prism_handoffs").fetchone()[0], "ready")

    def test_trusted_activate_helper_fences_unresolved_command_in_same_cas_transaction(self):
        runtime = _Runtime(self.workspace)
        controller = PrismController(self.store, state_dir=Path(self.tmp.name).resolve() / "state",
                                      runtime_factory=lambda route: runtime)
        project = controller.create_project("Successor", self.workspace)
        self.wire_context_reader(controller, runtime, project)
        owner = self.owner(controller, project, ("project.read", "handoff.prepare", "handoff.activate", "task.start"))
        snap = controller.project_snapshot(project["id"], owner["token"])
        prepared = controller.submit_action(self.request(project, "handoff.prepare", {"route_id": "route-b"},
                                                          snap["revision"], "prepare-race"), owner["token"])
        prepared = controller.result(prepared["operation_id"], owner["token"])
        self.assertEqual(prepared["result"]["status"], "completed")
        with self.store.connect() as db:
            handoff = db.execute("SELECT id FROM prism_handoffs").fetchone()[0]
            revision = db.execute("SELECT revision FROM prism_projects WHERE id=?", (project["id"],)).fetchone()[0]
        ledger = CommandLedger(self.store)
        unresolved_request = self.request(project, "task.start",
                                          {"task_id": "task-race", "route_id": "route-b"}, revision,
                                          "unresolved-race")
        unresolved = ledger.admit(owner["token"], unresolved_request, action="task.start", target_id="task-race")
        with self.assertRaises(ValueError):
            controller.activate_successor(handoff, project["owner_session_id"], 1)
        self.assertTrue(controller.handoffs.can_control(project["id"], project["owner_session_id"], 1))
        ledger.reject(unresolved["command_id"], "fixture command never submitted")
        activated = controller.activate_successor(handoff, project["owner_session_id"], 1)
        self.assertEqual(activated["generation"], 2)
        self.assertTrue(controller.handoffs.can_control(project["id"], "thread-b", 2))

    def test_revoked_preparation_cannot_be_resurrected_by_activation_action(self):
        runtime = _Runtime(self.workspace)
        controller = PrismController(self.store, state_dir=Path(self.tmp.name).resolve() / 'revoke', runtime_factory=lambda _: runtime)
        project = controller.create_project('Revocation', self.workspace)
        self.wire_context_reader(controller, runtime, project)
        owner = self.owner(controller, project, ('project.read', 'handoff.prepare', 'handoff.activate'))
        s = controller.project_snapshot(project['id'], owner['token'])
        operation = controller.submit_action(self.request(project, 'handoff.prepare', {'route_id': 'route-b'}, s['revision'], 'prepare-revoked'), owner['token'])
        result = controller.result(operation['operation_id'], owner['token'])
        handoff = result['result']['handoff_id']
        with self.store.connect() as db:
            db.execute("UPDATE prism_principals SET revoked=1 WHERE role='worker' AND project_id=?", (project['id'],))
        s = controller.project_snapshot(project['id'], owner['token'])
        outcome = controller.submit_action(self.request(project, 'handoff.activate', {'handoff_id': handoff}, s['revision'], 'activate-revoked'), owner['token'])
        self.assertEqual(outcome['status'], 'rejected')
        self.assertTrue(controller.handoffs.can_control(project['id'], project['owner_session_id'], 1))


if __name__ == "__main__":
    unittest.main()
