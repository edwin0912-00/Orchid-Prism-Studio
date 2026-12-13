"""Prism watchdog: find stuck project work and restart it (user choice "3", 2026-09-26).

This is Prism's task-attempt liveness recovery, informed by Paperclip's separate
silent-active-run and liveness-recovery concepts; it does not inherit Paperclip
task-watchdog authority. Paperclip: MIT, Copyright (c) 2025 Paperclip AI;
https://github.com/paperclipai/paperclip/blob/master/LICENSE.

Prism handles a running attempt that went silent, an attempt that failed,
and a task that nobody drives. Prism acts through the same
fenced controller actions a person uses (attempt.cancel, task.retry,
task.start) with a short-lived operator principal limited to those actions.

Rules from DECISIONS.md 2026-09-26: a silent attempt is restarted only after
its exact native process is verifiably stopped; an unknown receipt is reported,
never replaced; at most two automatic restarts per task, counted in durable
project events; only work that stopped while this service watched is touched;
every detection and restart is posted to the project conversation; a project
policy of ``{"watchdog": {"auto_restart": false}}`` keeps it report-only.
"""

from __future__ import annotations

from contextlib import nullcontext
import json
import threading
import time
from typing import Any, Callable, Mapping
import uuid

SILENCE_SECONDS = 20 * 60
UNKNOWN_SECONDS = 20 * 60
MAX_RESTARTS = 2
MAX_FINDINGS = 5
TICK_SECONDS = 60
START_RETRY_SECONDS = 10 * 60
ACTIONS = ("attempt.cancel", "task.retry", "task.start")
RESTART_EVENT = "watchdog.restart"
PENDING_EVENT = "watchdog.pending_start"
UNKNOWN_START_EVENT = "watchdog.unknown_start"

_LATEST_ATTEMPTS = """
SELECT a.id AS attempt_id, a.job_id, a.route_id, a.state AS attempt_state,
       a.created_at, a.updated_at, j.state AS job_state, t.project_id, t.title,
       p.policy_json
FROM attempts a
JOIN prism_tasks t ON t.job_id = a.job_id
JOIN jobs j ON j.id = a.job_id
JOIN prism_projects p ON p.id = t.project_id
WHERE a.id = (SELECT b.id FROM attempts b WHERE b.job_id = a.job_id
              ORDER BY b.created_at DESC, b.id DESC LIMIT 1)
ORDER BY a.updated_at ASC,a.id ASC
"""


def _short(value: str) -> str:
    return value[:8]


class Watchdog:
    def __init__(self, store, controller, dispatcher, *, clock: Callable[[], float] = time.time,
                 silence_seconds: float = SILENCE_SECONDS, unknown_seconds: float = UNKNOWN_SECONDS,
                 max_restarts: int = MAX_RESTARTS, tick_seconds: float = TICK_SECONDS,
                 enabled: bool = True, launch_lock=None, max_findings: int = MAX_FINDINGS):
        self.store = store
        self.controller = controller
        self.dispatcher = dispatcher
        self.clock = clock
        self.silence_seconds = silence_seconds
        self.unknown_seconds = unknown_seconds
        self.max_restarts = max_restarts
        self.tick_seconds = tick_seconds
        self.enabled = enabled
        self.launch_lock = launch_lock
        if type(max_findings) is not int or not 1 <= max_findings <= 20:
            raise ValueError('watchdog finding limit must be 1..20')
        self.max_findings = max_findings
        self.started_at = clock()
        self._last_tick: float | None = None
        self._lock = threading.Lock()

    # Detection ---------------------------------------------------------

    def findings(self, now: float) -> list[dict[str, Any]]:
        with self.store.connect() as db:
            rows = [dict(row) for row in db.execute(_LATEST_ATTEMPTS).fetchall()]
        found = []
        for row in rows:
            kind = None
            if row["attempt_state"] == "running" and row["job_state"] == "running":
                last = self.dispatcher.last_activity(row["attempt_id"])
                if last is not None and now - last >= self.silence_seconds:
                    kind, row["silent_seconds"] = "silent", now - last
            elif row["attempt_state"] == "failed" and row["job_state"] == "failed":
                kind = "failed"
            elif row["attempt_state"] in {"needs_reconcile", "dispatching"}:
                if now - row["updated_at"] >= self.unknown_seconds:
                    kind = "unknown"
            elif row["job_state"] == "queued" and self._pending(row) is not None:
                kind = "requeued"
            if kind in {"failed", "unknown"} and row["updated_at"] < self.started_at:
                continue  # it stopped before this service watched; never touch history
            if kind:
                found.append({**row, "kind": kind})
        return found

    def _restarts(self, row: Mapping[str, Any]) -> int:
        with self.store.connect() as db:
            events = db.execute("SELECT event_type,principal_id,payload_json FROM prism_project_events "
                "WHERE project_id=? AND object_type='task' AND object_id=? "
                "AND event_type IN (?,?)", (row['project_id'], row['job_id'],
                                              PENDING_EVENT, RESTART_EVENT)).fetchall()
            counted, pending = set(), {}
            for event in events:
                try:
                    predecessor = json.loads(event['payload_json']).get('attempt_id')
                except (TypeError, ValueError):
                    continue
                if not isinstance(predecessor, str):
                    continue
                if event['event_type'] == RESTART_EVENT:
                    counted.add(predecessor)
                else:
                    pending.setdefault(predecessor, set()).add(event['principal_id'])
            # A crash after native admission but before the restart event must
            # consume a slot conservatively. Rejected starts do not.
            for predecessor, principals in pending.items():
                if predecessor in counted:
                    continue
                if any(db.execute("SELECT 1 FROM external_commands WHERE project_id=? "
                        "AND target_id=? AND action='task.start' AND principal_id=? "
                        "AND state IN ('admitted','submitted','observed','unknown','reconciled') LIMIT 1",
                        (row['project_id'], row['job_id'], principal)).fetchone()
                        for principal in principals):
                    counted.add(predecessor)
            return len(counted)

    def _pending(self, row: Mapping[str, Any]) -> dict[str, Any] | None:
        """Find this predecessor's unresolved restart intent across service restarts."""
        with self.store.connect() as db:
            events = db.execute("SELECT event_type,payload_json FROM prism_project_events "
                "WHERE project_id=? AND object_type='task' AND object_id=? "
                "AND event_type IN (?,?,?) ORDER BY seq DESC LIMIT 30",
                (row['project_id'], row['job_id'], PENDING_EVENT, RESTART_EVENT,
                 UNKNOWN_START_EVENT)).fetchall()
        for event in events:
            try:
                payload = json.loads(event['payload_json'])
            except (TypeError, ValueError):
                continue
            if payload.get('attempt_id') != row['attempt_id']:
                continue
            if event['event_type'] == RESTART_EVENT:
                return None
            if event['event_type'] == UNKNOWN_START_EVENT:
                return {'unknown': True}
            return payload
        return None

    # Actions -----------------------------------------------------------

    def tick(self) -> list[dict[str, Any]] | None:
        """Run at most once per ``tick_seconds``; safe to call from the monitor loop."""
        now = self.clock()
        if not self._lock.acquire(blocking=False):
            return None
        try:
            if self._last_tick is not None and now - self._last_tick < self.tick_seconds:
                return None
            self._last_tick = now
            outcomes = []
            # ponytail: oldest five per tick; add a cursor if sustained backlog starves later findings.
            for finding in self.findings(now)[:self.max_findings]:
                try:
                    outcomes.append(self._handle(finding, now))
                except Exception as error:  # one project must not stop the others
                    outcomes.append({"kind": finding["kind"], "task_id": finding["job_id"],
                                     "outcome": "error", "reason": type(error).__name__})
            return outcomes
        finally:
            self._lock.release()

    def _handle(self, finding: dict[str, Any], now: float) -> dict[str, Any]:
        kind, task_id = finding["kind"], finding["job_id"]
        result = {"kind": kind, "task_id": task_id, "attempt_id": finding["attempt_id"]}
        if kind == "unknown":
            self._post(finding, "unknown", "blocked",
                       f"Watchdog: спроба {_short(finding['attempt_id'])} має невідомий результат уже "
                       f"{int((now - finding['updated_at']) // 60)} хв. Звірте її: Prism ніколи не перезапускає "
                       "невідомий результат.")
            return {**result, "outcome": "reported"}
        auto = self.enabled and self._project_policy(finding).get("auto_restart", True) is not False
        if kind == "requeued":
            pending = self._pending(finding)
            if not auto or pending is None:
                return {**result, "outcome": "waiting"}
            if pending.get('unknown') or self._unresolved_start(task_id):
                self._post(finding, 'unknown-start', 'blocked',
                           'Watchdog: попередній нативний запуск не підтверджено. '
                           'Потрібна звірка; повтору не буде.')
                return {**result, "outcome": "unknown_start"}
            if now < pending.get('retry_at', 0):
                return {**result, "outcome": "waiting"}
            return {**result, **self._start(finding, now, self._restarts(finding) + 1)}
        restarts = self._restarts(finding)
        what = (f"не мала нативної активності {int(finding.get('silent_seconds', 0) // 60)} хв"
                if kind == "silent" else "впала")
        if restarts >= self.max_restarts:
            self._post(finding, f"exhausted:{restarts}", "blocked",
                       f"Watchdog: задача «{finding['title'][:80]}» знову застрягла після {restarts} "
                       "автоматичних перезапусків. Потрібне ваше рішення.")
            return {**result, "outcome": "exhausted"}
        if not auto:
            self._post(finding, kind, "blocked",
                       f"Watchdog: спроба {_short(finding['attempt_id'])} {what}. Автоматичний перезапуск "
                       "для цього проєкту вимкнено.")
            return {**result, "outcome": "reported"}
        token, principal_id = self._principal()
        try:
            if kind == "silent":
                stopped = self._submit(finding["project_id"], "attempt.cancel",
                                       {"attempt_id": finding["attempt_id"]}, token)
                if (stopped is None or stopped.get('status') != 'completed'
                        or self._attempt_state(finding["attempt_id"]) != "cancelled"):
                    self._post(finding, "stop-failed", "blocked",
                               f"Watchdog: спроба {_short(finding['attempt_id'])} {what}, але її нативний процес "
                               "не вдалося зупинити й перевірити. Потрібне ваше рішення.")
                    return {**result, "outcome": "stop_unverified"}
            retried = self._submit(finding["project_id"], "task.retry", {"task_id": task_id}, token)
            if (retried is None or retried.get('status') != 'completed'
                    or self._job_state(task_id) != "queued"):
                self._post(finding, f"retry-failed:{restarts}", "blocked",
                           f"Watchdog: спроба {_short(finding['attempt_id'])} {what}, і задачу не вдалося знову "
                           "поставити в чергу. Потрібне ваше рішення.")
                return {**result, "outcome": "retry_rejected"}
            number = restarts + 1
            self._event(finding, principal_id, {"attempt_id": finding["attempt_id"],
                         "kind": kind, "restart": number, "retry_at": now}, PENDING_EVENT)
            return {**result, **self._start(finding, now, number, token=token,
                                             principal_id=principal_id, cause=what)}
        finally:
            self.controller.principals.revoke(principal_id)

    def _start(self, finding, now, number, *, token=None, principal_id=None,
               cause='після попереднього збою') -> dict[str, Any]:
        task_id = finding["job_id"]
        owned_principal = token is None
        if owned_principal:
            token, principal_id = self._principal()
        try:
            if self._unresolved_start(task_id):
                self._post(finding, 'unknown-start', 'blocked',
                           'Watchdog: попередній нативний запуск не підтверджено. '
                           'Потрібна звірка; повтору не буде.')
                return {"outcome": "unknown_start"}
            with (self.launch_lock if self.launch_lock is not None else nullcontext()):
                operation = self._submit(finding["project_id"], "task.start",
                                         {"task_id": task_id, "route_id": finding["route_id"]}, token)
            status = operation.get('status') if isinstance(operation, Mapping) else None
            if (status in {'accepted', 'completed'} and self._job_state(task_id) != 'queued'
                    and self._new_attempt(task_id, finding['attempt_id'])):
                self._event(finding, principal_id, {"attempt_id": finding['attempt_id'],
                             "kind": finding['kind'], "restart": number}, RESTART_EVENT)
                self._post(finding, f"restart:{number}", "running",
                           f"Watchdog: спроба {_short(finding['attempt_id'])} {cause}. "
                           f"Задачу запущено на {finding['route_id']} ({number}/{self.max_restarts}).")
                return {"outcome": "restarted", "restart": number}
            if status != 'rejected' or self._job_state(task_id) != 'queued':
                self._event(finding, principal_id, {"attempt_id": finding['attempt_id']}, UNKNOWN_START_EVENT)
                self._post(finding, 'unknown-start', 'blocked',
                           'Watchdog: нативний запуск не підтверджено. Потрібна звірка; повтору не буде.')
                return {"outcome": "unknown_start"}
            retry_at = now + START_RETRY_SECONDS
            self._event(finding, principal_id, {"attempt_id": finding['attempt_id'],
                         "kind": finding['kind'], "restart": number,
                         "retry_at": retry_at}, PENDING_EVENT)
            reason = self._reason(operation) or "start was not admitted"
            self._post(finding, f"start-waiting:{number}:{int(now // START_RETRY_SECONDS)}", "blocked",
                       f"Watchdog: задача знову в черзі, але запуск відхилено: {reason[:200]}. "
                       "Prism перевірить маршрут через 10 хв.")
            return {"outcome": "start_waiting", "restart": number}
        finally:
            if owned_principal:
                self.controller.principals.revoke(principal_id)

    # Plumbing ----------------------------------------------------------

    def _principal(self) -> tuple[str, str]:
        issued = self.controller.principals.issue("operator", allowed_actions=ACTIONS, ttl=300)
        return issued["token"], issued["principal"]["principal_id"]

    def _submit(self, project_id: str, action: str, params: dict[str, Any], token: str) -> Mapping[str, Any] | None:
        revision = self.controller._project(project_id)["revision"]
        request = {"request_id": str(uuid.uuid4()),
                   "ref": {"product_id": "prism", "object_type": "project", "object_id": project_id},
                   "action_id": action, "params": params, "expected_revision": revision}
        try:
            return self.controller.submit_action(request, token)
        except (ValueError, PermissionError) as error:
            return {"status": "rejected", "safe_reason": str(error)[:200]}

    def _reason(self, operation: Mapping[str, Any] | None) -> str | None:
        if not isinstance(operation, Mapping):
            return None
        if operation.get("safe_reason"):
            return str(operation["safe_reason"])
        operation_id = operation.get("operation_id")
        if not operation_id:
            return None
        try:
            record = self.controller.ledger.get(operation_id)
        except (ValueError, KeyError):
            return None
        stored = record.get("result") if isinstance(record.get("result"), Mapping) else {}
        return stored.get("safe_reason") or record.get("safe_reason")

    def _attempt_state(self, attempt_id: str) -> str | None:
        with self.store.connect() as db:
            row = db.execute("SELECT state FROM attempts WHERE id=?", (attempt_id,)).fetchone()
        return row["state"] if row else None

    def _job_state(self, job_id: str) -> str | None:
        with self.store.connect() as db:
            row = db.execute("SELECT state FROM jobs WHERE id=?", (job_id,)).fetchone()
        return row["state"] if row else None

    def _new_attempt(self, job_id: str, predecessor_id: str) -> bool:
        with self.store.connect() as db:
            row = db.execute("SELECT id,state FROM attempts WHERE job_id=? "
                             "ORDER BY created_at DESC,id DESC LIMIT 1", (job_id,)).fetchone()
        return bool(row and row['id'] != predecessor_id and
                    row['state'] in {'dispatching', 'running', 'awaiting_review'})

    def _unresolved_start(self, job_id: str) -> bool:
        with self.store.connect() as db:
            row = db.execute("SELECT 1 FROM external_commands WHERE target_id=? "
                "AND action='task.start' AND state IN ('admitted','submitted','unknown') LIMIT 1",
                (job_id,)).fetchone()
        return row is not None

    def _project_policy(self, finding: Mapping[str, Any]) -> dict[str, Any]:
        try:
            policy = json.loads(finding.get("policy_json") or "{}")
        except (TypeError, ValueError):
            return {}
        value = policy.get("watchdog") if isinstance(policy, dict) else None
        return value if isinstance(value, dict) else {}

    def _event(self, finding, principal_id, payload, event_type=RESTART_EVENT) -> None:
        project = self.controller._project(finding["project_id"])
        with self.store.connect() as db:
            self.controller._insert_project_event(db, finding["project_id"], "task", finding["job_id"],
                                                  event_type, principal_id, project["generation"],
                                                  project["revision"], payload)

    def _post(self, finding, key, state, text) -> None:
        """Post once per (attempt, key); repeated ticks never duplicate a message."""
        conversations = getattr(self.controller, "conversations", None)
        if conversations is None:
            return
        message_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"prism:watchdog:{finding['attempt_id']}:{key}"))
        with self.store.connect() as db:
            if db.execute("SELECT 1 FROM prism_messages WHERE id=?", (message_id,)).fetchone():
                return
            conversations.append(finding["project_id"], {
                "id": message_id, "kind": "status", "author_kind": "system", "author_display": "Watchdog",
                "text": text, "observed_state": state}, db=db)
