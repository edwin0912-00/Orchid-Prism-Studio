"""Watchdog recovery stays bounded by the configured project policy."""

import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import uuid

from board import Store
from dispatcher import Dispatcher
from handoff import ProjectHandoffs
import migrations
from prism_controller import PrismController
from prism_conversation import ConversationStore
from prism_state import PrincipalStore
from prism_watchdog import PENDING_EVENT, RESTART_EVENT, Watchdog

MINUTE = 60.0


class FakeDispatcher:
    def __init__(self):
        self.activity = {}

    def last_activity(self, attempt_id):
        return self.activity.get(attempt_id)


class FakeController:
    """Real principals, events and conversation; scripted effects of the three actions."""

    _insert_project_event = PrismController._insert_project_event

    def __init__(self, store, clock):
        self.store = store
        self.clock = clock
        self.principals = PrincipalStore(store)
        self.conversations = ConversationStore(store)
        self.calls = []
        self.cancel_verifies = True
        self.cancel_unknown = False
        self.start_rejects = None
        self.start_unknown = False
        self.start_invalid = False
        self.start_lock = None

    def _project(self, project_id, *, db=None):
        with self.store.connect() as connection:
            return connection.execute("SELECT * FROM prism_projects WHERE id=?", (project_id,)).fetchone()

    def submit_action(self, request, token):
        action, params = request["action_id"], request["params"]
        self.principals.authorize(token, action, request["ref"]["object_id"])
        self.calls.append(action)
        now = self.clock()
        with self.store.connect() as db:
            if action == "attempt.cancel" and self.cancel_verifies:
                job = db.execute("SELECT job_id FROM attempts WHERE id=?", (params["attempt_id"],)).fetchone()[0]
                db.execute("UPDATE attempts SET state='cancelled',updated_at=? WHERE id=?", (now, params["attempt_id"]))
                db.execute("UPDATE jobs SET state='cancelled' WHERE id=?", (job,))
                if self.cancel_unknown:
                    return {"status": "unknown"}
            elif action == "task.retry":
                db.execute("UPDATE jobs SET state='queued',version=version+1 WHERE id=?", (params["task_id"],))
            elif action == "task.start":
                if self.start_lock is not None:
                    assert self.start_lock.locked()
                if self.start_invalid:
                    return None
                if self.start_unknown:
                    return {"status": "unknown", "operation_id": "unknown-start"}
                if self.start_rejects:
                    return {"status": "rejected", "safe_reason": self.start_rejects}
                insert_attempt(db, params["task_id"], "running", now, route=params["route_id"])
                db.execute("UPDATE jobs SET state='running' WHERE id=?", (params["task_id"],))
        return {"status": "completed" if action in {"attempt.cancel", "task.retry"} else "accepted"}


def insert_attempt(db, job_id, state, at, route="claude-subscription"):
    attempt_id = str(uuid.uuid4())
    db.execute("INSERT INTO attempts(id,job_id,request_key,request_hash,runtime,route_id,state,owner_token,"
               "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
               (attempt_id, job_id, "key-" + attempt_id, "hash", "claude", route, state, "token", at, at))
    return attempt_id


class WatchdogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name).resolve()
        (root / "workspace").mkdir()
        Store(root / "state.sqlite", schema_version=2)
        migrations.migrate(root / "state.sqlite", version=3)
        self.store = Store(root / "state.sqlite", schema_version=3)
        self.project = ProjectHandoffs(self.store).register("watchdog", str(root / "workspace"), "owner")
        self.now = 1_790_000_000.0
        self.dispatcher = FakeDispatcher()
        self.controller = FakeController(self.store, lambda: self.now)
        self.watchdog = Watchdog(self.store, self.controller, self.dispatcher, clock=lambda: self.now)
        self.job = self.store.submit("task", "task", str(root / "workspace"))
        with self.store.connect() as db:
            db.execute("INSERT INTO prism_tasks(job_id,project_id,stream_id,title,criteria_json,paths_json,"
                       "dependencies_json,acceptance_hash,repository_id,created_generation) "
                       "VALUES(?,?,NULL,?,'[]','[]','[]','hash',NULL,1)", (self.job, self.project["id"], "Fix login"))

    def attempt(self, state, at, job_state=None):
        with self.store.connect() as db:
            attempt_id = insert_attempt(db, self.job, state, at)
            db.execute("UPDATE jobs SET state=? WHERE id=?", (job_state or state, self.job))
        return attempt_id

    def tick(self, advance=MINUTE):
        self.now += advance
        return self.watchdog.tick()

    def messages(self):
        with self.store.connect() as db:
            return [row[0] for row in db.execute(
                "SELECT text FROM prism_messages WHERE author_display='Watchdog' ORDER BY created_at, rowid")]

    def restarts(self):
        with self.store.connect() as db:
            return db.execute("SELECT COUNT(*) FROM prism_project_events WHERE event_type=?",
                              (RESTART_EVENT,)).fetchone()[0]

    def test_silent_attempt_is_stopped_requeued_and_started_again(self):
        attempt = self.attempt("running", self.now)
        self.dispatcher.activity[attempt] = self.now
        self.assertEqual(self.tick(19 * MINUTE), [])
        outcome = self.tick(2 * MINUTE)
        self.assertEqual(outcome[0]["outcome"], "restarted")
        self.assertEqual(self.controller.calls, ["attempt.cancel", "task.retry", "task.start"])
        self.assertEqual(self.restarts(), 1)
        self.assertIn("не мала нативної активності 21 хв", self.messages()[0])
        self.assertIn("(1/2)", self.messages()[0])

    def test_unverified_stop_never_restarts(self):
        attempt = self.attempt("running", self.now)
        self.dispatcher.activity[attempt] = self.now
        self.controller.cancel_verifies = False
        self.assertEqual(self.tick(25 * MINUTE)[0]["outcome"], "stop_unverified")
        self.assertEqual(self.controller.calls, ["attempt.cancel"])
        self.assertEqual(self.restarts(), 0)
        self.assertIn("не вдалося зупинити", self.messages()[0])

    def test_unknown_cancel_receipt_does_not_trust_cancelled_database_row(self):
        attempt = self.attempt('running', self.now)
        self.dispatcher.activity[attempt] = self.now
        self.controller.cancel_unknown = True
        self.assertEqual(self.tick(25 * MINUTE)[0]['outcome'], 'stop_unverified')
        self.assertEqual(self.controller.calls, ['attempt.cancel'])
        self.assertEqual(self.restarts(), 0)

    def test_failed_attempt_restarts_without_cancel(self):
        self.attempt("failed", self.now + 1)
        self.assertEqual(self.tick()[0]["outcome"], "restarted")
        self.assertEqual(self.controller.calls, ["task.retry", "task.start"])

    def test_history_before_the_watchdog_started_is_left_alone(self):
        self.attempt("failed", self.watchdog.started_at - 3600)
        self.assertEqual(self.tick(), [])
        self.assertEqual(self.controller.calls, [])

    def test_two_restarts_then_it_asks_you_once(self):
        for _ in range(2):
            self.attempt("failed", self.now + 1)
            self.assertEqual(self.tick()[0]["outcome"], "restarted")
        self.attempt("failed", self.now + 1)
        self.assertEqual(self.tick()[0]["outcome"], "exhausted")
        self.assertEqual(self.tick()[0]["outcome"], "exhausted")
        self.assertEqual(self.restarts(), 2)
        self.assertEqual(sum("Потрібне ваше рішення" in text for text in self.messages()), 1)

    def test_unknown_outcome_is_reported_and_never_replaced(self):
        self.attempt("needs_reconcile", self.now + 1)
        self.assertEqual(self.tick(10 * MINUTE), [])
        self.assertEqual(self.tick(11 * MINUTE)[0]["outcome"], "reported")
        self.assertEqual(self.controller.calls, [])
        self.assertIn("ніколи не перезапускає невідомий результат", self.messages()[0])

    def test_project_can_switch_automatic_restart_off(self):
        with self.store.connect() as db:
            db.execute("UPDATE prism_projects SET policy_json=? WHERE id=?",
                       (json.dumps({"watchdog": {"auto_restart": False}}), self.project["id"]))
        self.attempt("failed", self.now + 1)
        self.assertEqual(self.tick()[0]["outcome"], "reported")
        self.assertEqual(self.controller.calls, [])
        self.assertIn("Автоматичний перезапуск для цього проєкту вимкнено", self.messages()[0])

    def test_refused_start_waits_ten_minutes_between_tries(self):
        self.controller.start_rejects = "native quota is exhausted"
        self.attempt("failed", self.now + 1)
        self.assertEqual(self.tick()[0]["outcome"], "start_waiting")
        self.assertEqual(self.restarts(), 0, "quota refusal is not a native restart")
        self.assertIn("native quota is exhausted", self.messages()[-1])
        self.assertEqual(self.tick()[0]["outcome"], "waiting")
        self.controller.start_rejects = None
        self.assertEqual(self.tick(10 * MINUTE)[0]["outcome"], "restarted")
        self.assertEqual(self.restarts(), 1)
        self.assertEqual(self.controller.calls.count("task.retry"), 1)

    def test_pending_start_survives_watchdog_restart_without_spending_restart(self):
        self.controller.start_rejects = "native quota is exhausted"
        self.attempt("failed", self.now + 1)
        self.assertEqual(self.tick()[0]["outcome"], "start_waiting")
        self.assertEqual(self.restarts(), 0)
        self.controller.start_rejects = None
        self.now += 10 * MINUTE
        self.watchdog = Watchdog(self.store, self.controller, self.dispatcher,
                                 clock=lambda: self.now)
        self.assertEqual(self.watchdog.tick()[0]["outcome"], "restarted")
        self.assertEqual(self.restarts(), 1)
        self.assertEqual(self.controller.calls.count("task.retry"), 1)

    def test_unknown_native_start_is_not_repeated(self):
        self.controller.start_unknown = True
        self.attempt("failed", self.now + 1)
        self.assertEqual(self.tick()[0]["outcome"], "unknown_start")
        self.controller.start_unknown = False
        self.assertEqual(self.tick()[0]["outcome"], "unknown_start")
        self.assertEqual(self.controller.calls.count("task.start"), 1)
        self.assertEqual(self.restarts(), 0)
        self.watchdog = Watchdog(self.store, self.controller, self.dispatcher,
                                 clock=lambda: self.now)
        self.assertEqual(self.watchdog.tick()[0]['outcome'], 'unknown_start')
        self.assertEqual(self.controller.calls.count('task.start'), 1)

    def test_unrecognized_start_receipt_is_never_retried(self):
        self.controller.start_invalid = True
        self.attempt('failed', self.now + 1)
        self.assertEqual(self.tick()[0]['outcome'], 'unknown_start')
        self.controller.start_invalid = False
        self.assertEqual(self.tick()[0]['outcome'], 'unknown_start')
        self.assertEqual(self.controller.calls.count('task.start'), 1)

    def test_crash_window_counts_admitted_start_but_not_rejected_start(self):
        predecessor = self.attempt('failed', self.now + 1)
        finding = self.watchdog.findings(self.now + MINUTE)[0]
        _, principal_id = self.watchdog._principal()
        self.watchdog._event(finding, principal_id, {
            'attempt_id': predecessor, 'kind': 'failed', 'restart': 1,
            'retry_at': self.now}, PENDING_EVENT)
        command_id = str(uuid.uuid4())
        with self.store.connect() as db:
            db.execute("INSERT INTO external_commands(id,project_id,request_key,payload_hash,"
                       "action,principal_id,generation,expected_revision,target_id,state,created_at,updated_at) "
                       "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                       (command_id, self.project['id'], command_id, 'hash', 'task.start',
                        principal_id, 1, self.project['revision'], self.job, 'rejected',
                        self.now, self.now))
        self.assertEqual(self.watchdog._restarts(finding), 0)
        with self.store.connect() as db:
            db.execute("UPDATE external_commands SET state='submitted' WHERE id=?", (command_id,))
        self.assertEqual(self.watchdog._restarts(finding), 1)

    def test_watchdog_principal_holds_only_its_three_actions(self):
        self.attempt("failed", self.now + 1)
        self.tick()
        with self.store.connect() as db:
            allowed = {row[0] for row in db.execute(
                "SELECT allowed_actions_json FROM prism_principals WHERE role='operator'")}
        self.assertEqual({tuple(sorted(json.loads(value))) for value in allowed},
                         {("attempt.cancel", "task.retry", "task.start")})
        with self.store.connect() as db:
            self.assertTrue(all(row[0] == 1 for row in db.execute(
                "SELECT revoked FROM prism_principals WHERE role='operator'").fetchall()))

    def test_tick_handles_at_most_five_failed_tasks(self):
        self.attempt('failed', self.now + 1)
        for index in range(6):
            task_id = self.store.submit(f'extra-{index}', 'task', self.project['workspace'])
            with self.store.connect() as db:
                db.execute("INSERT INTO prism_tasks(job_id,project_id,stream_id,title,criteria_json,paths_json,"
                           "dependencies_json,acceptance_hash,repository_id,created_generation) "
                           "VALUES(?,?,NULL,?,'[]','[]','[]','hash',NULL,1)",
                           (task_id, self.project['id'], f'Extra {index}'))
                insert_attempt(db, task_id, 'failed', self.now + 1)
                db.execute("UPDATE jobs SET state='failed' WHERE id=?", (task_id,))
        self.assertEqual(len(self.tick()), 5)
        self.assertEqual(self.controller.calls.count('task.start'), 5)
        self.assertEqual(len(self.tick()), 2)
        self.assertEqual(self.controller.calls.count('task.start'), 7)

    def test_new_start_uses_shared_launch_lock(self):
        launch_lock = threading.Lock()
        self.controller.start_lock = launch_lock
        self.watchdog = Watchdog(self.store, self.controller, self.dispatcher,
                                 clock=lambda: self.now, launch_lock=launch_lock)
        self.attempt('failed', self.now + 1)
        self.assertEqual(self.tick()[0]['outcome'], 'restarted')

    def test_ticks_are_throttled(self):
        self.assertEqual(self.tick(), [])
        self.assertIsNone(self.tick(10))


class _StartDispatcher:
    """Only the native launch is simulated; admission, retry and ledger are real."""

    def __init__(self, store):
        self.store = store
        self.ledger = None

    def last_activity(self, attempt_id):
        return None

    def start(self, target, *, route_id, command_id):
        with self.store.connect() as db:
            insert_attempt(db, target, "running", time.time(), route=route_id)
            db.execute("UPDATE jobs SET state='running' WHERE id=?", (target,))
        handle = {"runtime": "codex", "profile": "fixture", "route_id": route_id,
                  "native_session_id": "thread-restart", "thread_id": "thread-restart", "turn_id": "turn-restart"}
        self.ledger.mark_submitted(command_id, handle)
        self.ledger.mark_observed(command_id, {"status": "completed", "attempt_id": target})
        return {"state": "completed", "handle": handle}


class RealControllerTests(unittest.TestCase):
    def test_failed_task_restarts_through_real_admission_and_retry_rules(self):
        from prism_delivery_actions import PrismDeliveryActions
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            workspace = root / "workspace"
            workspace.mkdir()
            Store(root / "state.sqlite", schema_version=2)
            migrations.migrate(root / "state.sqlite", version=3)
            store = Store(root / "state.sqlite", schema_version=3)
            dispatcher = _StartDispatcher(store)
            controller = PrismController(store, state_dir=root / "state", dispatcher=dispatcher,
                                         delivery_helper=PrismDeliveryActions(store, root, "review-secret-" * 4))
            dispatcher.ledger = controller.ledger
            watchdog = Watchdog(store, controller, dispatcher)
            project = controller.create_project("Watch", workspace)
            owner = PrincipalStore(store).issue("owner", project_id=project["id"], generation=project["generation"],
                                                session_id=project["owner_session_id"],
                                                allowed_actions=("project.read", "task.create"))
            revision = controller.project_snapshot(project["id"], owner["token"])["revision"]
            controller.submit_action({"request_id": "create-task", "action_id": "task.create",
                                      "ref": {"product_id": "prism", "object_type": "project", "object_id": project["id"]},
                                      "params": {"title": "Fix login"}, "expected_revision": revision}, owner["token"])
            with store.connect() as db:
                task_id = db.execute("SELECT job_id FROM prism_tasks").fetchone()[0]
                db.execute("UPDATE jobs SET state='failed',token='worker-token' WHERE id=?", (task_id,))
                db.execute("INSERT INTO attempts(id,job_id,request_key,request_hash,runtime,route_id,state,owner_token,"
                           "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                           (str(uuid.uuid4()), task_id, "first", "hash", "codex", "codex-configured", "failed",
                            "worker-token", time.time(), time.time()))
            outcome = watchdog.tick()
            self.assertEqual(outcome[0]["outcome"], "restarted", outcome)
            with store.connect() as db:
                self.assertEqual(db.execute("SELECT state FROM jobs WHERE id=?", (task_id,)).fetchone()[0], "running")
                actions = [row[0] for row in db.execute(
                    "SELECT action FROM external_commands WHERE action IN ('task.retry','task.start') ORDER BY rowid")]
                texts = [row[0] for row in db.execute(
                    "SELECT text FROM prism_messages WHERE author_display='Watchdog'")]
            self.assertEqual(actions, ["task.retry", "task.start"])
            self.assertIn("Задачу запущено на codex-configured (1/2)", texts[0])


class ServiceWiringTests(unittest.TestCase):
    def test_service_runs_watchdog_and_goal_manager_in_one_poll_unless_disabled(self):
        from service import make_server
        route = {"id": "agy", "provider": "antigravity", "runtime": "antigravity", "executable": "/mock/bin/provider-runtime",
                 "profile": "profile", "model": "example-antigravity-model", "effort": "high", "enabled": True,
                 "trusted": True, "autostart_allowed": True}
        for policy, active in (({}, True), ({"enabled": False}, False)):
            with tempfile.TemporaryDirectory() as directory:
                state = Path(directory).resolve() / "state"
                state.mkdir(mode=0o700)
                server = make_server(state, prism=True, runtime_factory=lambda _route: None,
                                     runner=lambda *args, **kwargs: None,
                                     dispatch_policy={"enabled": True, "routes": [route], "watchdog": policy})
                try:
                    self.assertEqual(server.monitor.extra_poll.__name__, 'poll_manager')
                    result = server.monitor.extra_poll()
                    self.assertIn('goal', result)
                    self.assertEqual(result['goal']['state'], 'completed')
                    self.assertEqual(isinstance(result.get('watchdog'), list), active)
                    if active:
                        with patch.object(server.prism_api.controller, 'poll_goal_reviews',
                                          side_effect=ValueError('goal probe failed')), \
                             patch.object(server.prism_api.watchdog, 'tick',
                                          return_value=[{'outcome': 'watchdog_still_ran'}]):
                            isolated = server.monitor.extra_poll()
                        self.assertEqual(isolated['goal']['state'], 'error')
                        self.assertEqual(isolated['watchdog'][0]['outcome'], 'watchdog_still_ran')
                finally:
                    server.server_close()


class ActivityTests(unittest.TestCase):
    def test_activity_time_moves_only_when_native_evidence_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            route = {"id": "agy", "provider": "antigravity", "runtime": "antigravity",
                     "executable": "/mock/bin/provider-runtime", "profile": "profile", "model": "example-antigravity-model",
                     "effort": "high", "enabled": True, "trusted": True, "autostart_allowed": True}
            dispatcher = Dispatcher(Store(root / "state.sqlite", schema_version=2), root / "state",
                                    {"enabled": True, "routes": [route]}, runner=lambda *a, **k: None)
            dispatcher._note_activity("a1", {"evidence_ref": "one"})
            first = dispatcher.last_activity("a1")
            time.sleep(0.01)
            dispatcher._note_activity("a1", {"evidence_ref": "one"})
            self.assertEqual(dispatcher.last_activity("a1"), first)
            dispatcher._note_activity("a1", {"evidence_ref": "two"})
            self.assertGreater(dispatcher.last_activity("a1"), first)
            dispatcher._note_activity("a2", {"state": "running"})
            self.assertIsNone(dispatcher.last_activity("a2"))


if __name__ == "__main__":
    unittest.main()
