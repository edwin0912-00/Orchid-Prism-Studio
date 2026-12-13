"""Tests for read-only lifecycle monitor."""
from __future__ import annotations

import concurrent.futures
import json
import math
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
from typing import Any
import unittest

from attempts import Attempts
from board import Store
from monitor import Monitor


class FakeDispatcher:
    """Fake dispatcher tracking invocations and disallowing unauthorized methods."""

    def __init__(self, observe_fn: Any = None) -> None:
        self._lock = threading.Lock()
        self.observe_calls: list[str] = []
        self.start_calls: list[Any] = []
        self.retry_calls: list[Any] = []
        self.cancel_calls: list[Any] = []
        self.accept_calls: list[Any] = []
        self._observe_fn = observe_fn

    def observe(self, attempt_id: str) -> dict[str, Any]:
        with self._lock:
            self.observe_calls.append(attempt_id)
        if self._observe_fn is not None:
            return self._observe_fn(attempt_id)
        return {"id": attempt_id, "status": "running"}

    def start(self, *args: Any, **kwargs: Any) -> None:
        with self._lock:
            self.start_calls.append((args, kwargs))
        raise AssertionError("Dispatcher.start should never be called by Monitor")

    def retry(self, *args: Any, **kwargs: Any) -> None:
        with self._lock:
            self.retry_calls.append((args, kwargs))
        raise AssertionError("Dispatcher.retry should never be called by Monitor")

    def cancel(self, *args: Any, **kwargs: Any) -> None:
        with self._lock:
            self.cancel_calls.append((args, kwargs))
        raise AssertionError("Dispatcher.cancel should never be called by Monitor")

    def accept(self, *args: Any, **kwargs: Any) -> None:
        with self._lock:
            self.accept_calls.append((args, kwargs))
        raise AssertionError("Dispatcher.accept should never be called by Monitor")


class TestMonitor(unittest.TestCase):
    """Test suite for Monitor class."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "test.db"
        self.store = Store(self.db_path)
        self.attempts = Attempts(self.store)
        self.monitors: list[Monitor] = []

    def tearDown(self) -> None:
        for m in self.monitors:
            try:
                m.stop(timeout=1.0)
            except Exception:
                pass
        self.temp_dir.cleanup()

    def make_monitor(
        self,
        dispatcher: Any,
        interval: float | int = 0.05,
        max_parallel: int = 5,
    ) -> Monitor:
        m = Monitor(self.attempts, dispatcher, interval=interval, max_parallel=max_parallel)
        self.monitors.append(m)
        return m

    def insert_attempt(
        self,
        attempt_id: str = "att-1",
        job_id: str | None = None,
        request_key: str | None = None,
        runtime: str = "antigravity",
        route_id: str = "antigravity-configured",
        owner_token: str | None = None,
        native_id: str | None = "native-1",
        state: str = "running",
        created_at: float | None = None,
        task: str = "secret prompt text for task",
    ) -> None:
        jid = job_id or f"job-{attempt_id}"
        rkey = request_key or f"req-{attempt_id}"
        otoken = owner_token or f"token-{attempt_id}"
        now = time.time() if created_at is None else created_at
        with self.store.connect() as db:
            db.execute(
                """
                INSERT OR IGNORE INTO jobs (
                    id, request_key, fingerprint, task, workspace,
                    state, owner, token, version, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    jid,
                    f"job-key-{jid}",
                    "fp-hash",
                    task,
                    "/tmp/workspace",
                    state,
                    "orchid-service",
                    otoken,
                    now,
                    now,
                ),
            )
            db.execute(
                """
                INSERT INTO attempts (
                    id, job_id, request_key, request_hash, runtime,
                    route_id, owner_token, native_id, state, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    attempt_id,
                    jid,
                    rkey,
                    "hash-1",
                    runtime,
                    route_id,
                    otoken,
                    native_id,
                    state,
                    now,
                    now,
                ),
            )

    def wait_until(self, predicate: Any, timeout: float = 3.0, interval: float = 0.01) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return True
            time.sleep(interval)
        return bool(predicate())

    def test_existing_native_id_resumed_after_monitor_restart(self) -> None:
        """1. An attempt existing in SQLite with native_id is resumed on restart."""
        self.insert_attempt(
            attempt_id="att-resume-1",
            native_id="native-resume-100",
            state="running",
            runtime="antigravity",
        )

        disp1 = FakeDispatcher()
        m1 = self.make_monitor(disp1, interval=0.05)
        m1.start()
        self.assertTrue(self.wait_until(lambda: "att-resume-1" in disp1.observe_calls))
        self.assertTrue(m1.stop(timeout=1.0))

        # Start a new monitor instance against the same database (restart simulation)
        disp2 = FakeDispatcher()
        m2 = self.make_monitor(disp2, interval=0.05)
        m2.start()
        self.assertTrue(self.wait_until(lambda: "att-resume-1" in disp2.observe_calls))
        self.assertIn("att-resume-1", disp2.observe_calls)
        self.assertGreaterEqual(m2.snapshot()["observed_count"], 1)
        self.assertTrue(m2.stop(timeout=1.0))

    def test_no_start_retry_cancel_call_exists(self) -> None:
        """2. Worker ONLY calls dispatcher.observe(attempt_id), zero start/retry/cancel calls."""
        self.insert_attempt(attempt_id="att-obs-1", native_id="nat-1")
        self.insert_attempt(attempt_id="att-obs-2", native_id="nat-2")
        self.insert_attempt(attempt_id="att-unres-1", native_id=None)

        dispatcher = FakeDispatcher()
        monitor = self.make_monitor(dispatcher, interval=0.05)
        monitor.start()

        self.assertTrue(
            self.wait_until(
                lambda: "att-obs-1" in dispatcher.observe_calls and "att-obs-2" in dispatcher.observe_calls
            )
        )
        self.assertTrue(monitor.stop(timeout=1.0))

        self.assertEqual(len(dispatcher.start_calls), 0)
        self.assertEqual(len(dispatcher.retry_calls), 0)
        self.assertEqual(len(dispatcher.cancel_calls), 0)
        self.assertEqual(len(dispatcher.accept_calls), 0)
        # All observed calls are strictly observe(exact attempt_id)
        for call in dispatcher.observe_calls:
            self.assertIn(call, {"att-obs-1", "att-obs-2"})

    def test_missing_id_remains_unresolved(self) -> None:
        """3. Missing/empty/invalid native_id remains pending, never re-dispatched, counted unresolved."""
        invalid_nids = [
            ("att-unres-none", None),
            ("att-unres-empty", ""),
            ("att-unres-space", "   "),
            ("att-unres-dash", "-leadingdash"),
            ("att-unres-inner-space", "id with space"),
            ("att-unres-nul", "id\0withnul"),
        ]
        for aid, nid in invalid_nids:
            self.insert_attempt(attempt_id=aid, native_id=nid, state="dispatching")

        self.insert_attempt(attempt_id="att-valid", native_id="nat-valid", state="running")

        dispatcher = FakeDispatcher()
        monitor = self.make_monitor(dispatcher, interval=0.05)
        monitor.start()

        self.assertTrue(self.wait_until(lambda: "att-valid" in dispatcher.observe_calls))
        self.assertTrue(self.wait_until(lambda: monitor.snapshot()["unresolved_count"] == len(invalid_nids)))

        snap = monitor.snapshot()
        self.assertEqual(snap["unresolved_count"], len(invalid_nids))
        self.assertEqual(snap["unresolved"], len(invalid_nids))

        # None of the invalid native_id attempts were ever passed to observe() or start()
        for aid, _ in invalid_nids:
            self.assertNotIn(aid, dispatcher.observe_calls)
        self.assertEqual(len(dispatcher.start_calls), 0)

        # In SQLite, the invalid attempts remain pending
        with self.store.connect() as db:
            for aid, _ in invalid_nids:
                row = db.execute("SELECT state FROM attempts WHERE id=?", (aid,)).fetchone()
                self.assertIsNotNone(row)
                self.assertEqual(row["state"], "dispatching")

        self.assertTrue(monitor.stop(timeout=1.0))

    def test_native_enabled_agy_without_exact_handle_is_unresolved(self) -> None:
        self.insert_attempt(attempt_id="att-agy-no-handle", runtime="antigravity", native_id="run-1", state="running")
        dispatcher = FakeDispatcher()
        dispatcher.routes = {"agy": {"provider": "antigravity"}}
        monitor = self.make_monitor(dispatcher, interval=0.05)
        monitor.start()
        self.assertTrue(self.wait_until(lambda: monitor.snapshot()["unresolved_count"] == 1))
        self.assertNotIn("att-agy-no-handle", dispatcher.observe_calls)
        self.assertTrue(monitor.stop(timeout=1.0))

    def test_failed_one_does_not_block_another(self) -> None:
        """4. Failure in one observe probe does not block others; error count increments with cooldown."""
        self.insert_attempt(attempt_id="att-failing", native_id="nat-failing")
        self.insert_attempt(attempt_id="att-working", native_id="nat-working")

        def observe_mock(aid: str) -> dict[str, Any]:
            if aid == "att-failing":
                raise RuntimeError("simulated provider error")
            return {"id": aid, "status": "running"}

        dispatcher = FakeDispatcher(observe_fn=observe_mock)
        monitor = self.make_monitor(dispatcher, interval=0.05)
        monitor.start()

        self.assertTrue(
            self.wait_until(
                lambda: "att-working" in dispatcher.observe_calls and monitor.snapshot()["error_count"] >= 1
            )
        )

        snap = monitor.snapshot()
        self.assertGreaterEqual(snap["error_count"], 1)
        self.assertGreaterEqual(snap["errors"], 1)
        self.assertIn("att-working", dispatcher.observe_calls)

        # Verify bounded cooldown on failing attempt
        with monitor._lock:
            track = monitor._tracking.get("att-failing", {})
            self.assertGreaterEqual(track.get("fail_count", 0), 1)
            self.assertGreater(track.get("next_due", 0), time.monotonic() - 0.5)
            self.assertLessEqual(track.get("next_due", 0), time.monotonic() + 60.0)
            self.assertEqual(track.get("last_error"), "RuntimeError")

        self.assertTrue(monitor.stop(timeout=1.0))

    def test_max_parallel_bound_and_no_overlapping_same_attempt(self) -> None:
        """5. Concurrency never exceeds max_parallel, and no attempt is observed concurrently with itself."""
        max_parallel = 3
        for i in range(8):
            self.insert_attempt(attempt_id=f"att-conc-{i}", native_id=f"nat-conc-{i}")

        lock = threading.Lock()
        active_attempts: set[str] = set()
        max_seen = 0
        overlapped = False

        def observe_mock(aid: str) -> dict[str, Any]:
            nonlocal max_seen, overlapped
            with lock:
                if aid in active_attempts:
                    overlapped = True
                active_attempts.add(aid)
                cur = len(active_attempts)
                if cur > max_seen:
                    max_seen = cur
                if cur > max_parallel:
                    overlapped = True
            time.sleep(0.02)
            with lock:
                active_attempts.remove(aid)
            return {"id": aid, "status": "running"}

        dispatcher = FakeDispatcher(observe_fn=observe_mock)
        monitor = self.make_monitor(dispatcher, interval=0.05, max_parallel=max_parallel)
        monitor.start()

        self.assertTrue(
            self.wait_until(lambda: monitor.snapshot()["observed_count"] >= 8, timeout=4.0)
        )
        self.assertTrue(monitor.stop(timeout=1.0))

        self.assertFalse(overlapped, "Overlapping observations detected!")
        self.assertLessEqual(max_seen, max_parallel)
        self.assertGreater(max_seen, 1, "Concurrency should be exercised")

    def test_100_unique_pending_attempts_observed_with_fairness(self) -> None:
        """6. 100 pending attempts observed in fair round-robin order without starvation."""
        base_time = time.time()
        for i in range(100):
            self.insert_attempt(
                attempt_id=f"att-fair-{i:03d}",
                native_id=f"nat-fair-{i:03d}",
                created_at=base_time + i * 0.001,
            )

        observed_order: list[str] = []
        obs_lock = threading.Lock()

        def observe_mock(aid: str) -> dict[str, Any]:
            with obs_lock:
                observed_order.append(aid)
            return {"id": aid, "status": "running"}

        dispatcher = FakeDispatcher(observe_fn=observe_mock)
        monitor = self.make_monitor(dispatcher, interval=0.5, max_parallel=5)
        monitor.start()

        self.assertTrue(
            self.wait_until(lambda: len(set(observed_order)) == 100, timeout=5.0)
        )
        self.assertTrue(monitor.stop(timeout=1.0))

        # First 100 observations must contain all 100 distinct attempts (no starvation)
        first_100 = observed_order[:100]
        self.assertEqual(len(set(first_100)), 100)
        self.assertEqual(monitor.snapshot()["observed_count"], len(observed_order))

    def test_idempotent_start_and_stop(self) -> None:
        """7a. start() called multiple times is safe and idempotent; stop() multiple times returns True."""
        self.insert_attempt(attempt_id="att-idempotent", native_id="nat-idempotent")

        dispatcher = FakeDispatcher()
        monitor = self.make_monitor(dispatcher, interval=0.05)

        # Multiple starts are safe and idempotent
        monitor.start()
        monitor.start()
        monitor.start()
        self.assertTrue(monitor.snapshot()["running"])

        # Multiple stops are safe and return True
        self.assertTrue(monitor.stop(timeout=1.0))
        self.assertTrue(monitor.stop(timeout=1.0))
        self.assertTrue(monitor.stop(timeout=1.0))
        self.assertFalse(monitor.snapshot()["running"])

    def test_stop_waits_for_inflight_observation(self) -> None:
        """7b. stop() cleanly waits for in-flight observation when within timeout."""
        self.insert_attempt(attempt_id="att-inflight", native_id="nat-inflight")

        flight_started = threading.Event()
        flight_finish = threading.Event()

        def slow_observe(aid: str) -> dict[str, Any]:
            flight_started.set()
            flight_finish.wait(timeout=2.0)
            return {"id": aid, "status": "running"}

        disp_slow = FakeDispatcher(observe_fn=slow_observe)
        m_slow = self.make_monitor(disp_slow, interval=0.05)
        m_slow.start()

        self.assertTrue(flight_started.wait(timeout=2.0))
        self.assertEqual(m_slow.snapshot()["in_flight"], 1)

        def release_flight() -> None:
            time.sleep(0.05)
            flight_finish.set()

        threading.Thread(target=release_flight, daemon=True).start()
        stopped_clean = m_slow.stop(timeout=2.0)
        self.assertTrue(stopped_clean)
        self.assertFalse(m_slow.snapshot()["running"])
        self.assertEqual(m_slow.snapshot()["in_flight"], 0)

    def test_stop_timeout_on_hanging_observation(self) -> None:
        """7c. stop(timeout=...) returns False on timeout if observation hangs, snapshot running remains True."""
        self.insert_attempt(attempt_id="att-hang", native_id="nat-hang")

        hang_started = threading.Event()
        hang_release = threading.Event()

        def hanging_observe(aid: str) -> dict[str, Any]:
            hang_started.set()
            hang_release.wait(timeout=5.0)
            return {"id": aid, "status": "running"}

        disp_hang = FakeDispatcher(observe_fn=hanging_observe)
        m_hang = self.make_monitor(disp_hang, interval=0.05)
        m_hang.start()

        self.assertTrue(hang_started.wait(timeout=2.0))
        self.assertEqual(m_hang.snapshot()["in_flight"], 1)

        timed_out = m_hang.stop(timeout=0.05)
        self.assertFalse(timed_out, "stop() must return False on timeout")
        self.assertTrue(
            m_hang.snapshot()["running"],
            "snapshot()['running'] must remain True when stop times out while live",
        )

        # Cleanup hanging probe
        hang_release.set()
        self.assertTrue(m_hang.stop(timeout=2.0))

    def test_snapshots_sanitized(self) -> None:
        """8. Snapshots contain only numbers/booleans/timestamps; zero tokens, prompt text, or raw errors."""
        secret_token = "secret_tok_xyz123"
        secret_prompt = "secret user prompt instructions"
        self.insert_attempt(
            attempt_id="att-sanitized",
            native_id="nat-sanitized",
            owner_token=secret_token,
            task=secret_prompt,
        )

        def error_observe(aid: str) -> dict[str, Any]:
            raise ValueError("sensitive_raw_exception_data_leak")

        dispatcher = FakeDispatcher(observe_fn=error_observe)
        monitor = self.make_monitor(dispatcher, interval=0.05)
        monitor.start()

        self.assertTrue(self.wait_until(lambda: monitor.snapshot()["error_count"] >= 1))
        snap = monitor.snapshot()
        self.assertTrue(monitor.stop(timeout=1.0))

        required_keys = {
            "running",
            "in_flight",
            "observed_count",
            "observed",
            "error_count",
            "errors",
            "unresolved_count",
            "unresolved",
            "last_checked_at",
        }
        for k in required_keys:
            self.assertIn(k, snap)

        # Type constraints
        self.assertIsInstance(snap["running"], bool)
        self.assertIsInstance(snap["in_flight"], int)
        self.assertIsInstance(snap["observed_count"], int)
        self.assertIsInstance(snap["observed"], int)
        self.assertIsInstance(snap["error_count"], int)
        self.assertIsInstance(snap["errors"], int)
        self.assertIsInstance(snap["unresolved_count"], int)
        self.assertIsInstance(snap["unresolved"], int)
        if snap["last_checked_at"] is not None:
            self.assertIsInstance(snap["last_checked_at"], (int, float))

        # Check serialization contains no secret tokens, prompts, or raw exceptions
        snap_json = json.dumps(snap)
        snap_str = str(snap)
        for leaked in [secret_token, secret_prompt, "sensitive_raw_exception_data_leak"]:
            self.assertNotIn(leaked, snap_json)
            self.assertNotIn(leaked, snap_str)

    def test_input_validation(self) -> None:
        """9. Rejects non-finite/non-positive intervals and non-integer/out-of-range max_parallel."""
        dispatcher = FakeDispatcher()

        # Invalid intervals: 0, negative, inf, nan, bool, non-number
        invalid_intervals = [
            0,
            -1,
            -0.5,
            float("inf"),
            float("-inf"),
            float("nan"),
            True,
            False,
            "5",
            None,
            [5],
        ]
        for inv in invalid_intervals:
            with self.subTest(interval=inv):
                with self.assertRaises(ValueError):
                    Monitor(self.attempts, dispatcher, interval=inv, max_parallel=5)

        # Valid intervals:
        for val in [0.01, 1, 5, 10.5]:
            m = Monitor(self.attempts, dispatcher, interval=val, max_parallel=5)
            self.assertEqual(m.interval, float(val))

        # Invalid max_parallel: 0, negative, >20, bool, float, non-number
        invalid_parallels = [
            0,
            -1,
            21,
            50,
            True,
            False,
            1.5,
            5.0,
            "5",
            None,
            [5],
        ]
        for par in invalid_parallels:
            with self.subTest(max_parallel=par):
                with self.assertRaises(ValueError):
                    Monitor(self.attempts, dispatcher, interval=5, max_parallel=par)

        # Valid max_parallel: 1..20 integers
        for val in [1, 5, 20]:
            m = Monitor(self.attempts, dispatcher, interval=5, max_parallel=val)
            self.assertEqual(m.max_parallel, val)

    def test_skip_foreign_providers(self) -> None:
        """10. Attempts with runtime != 'antigravity' (e.g. 'claude', 'codex') are ignored."""
        self.insert_attempt(attempt_id="att-claude", runtime="claude", native_id="claude-1")
        self.insert_attempt(attempt_id="att-codex", runtime="codex", native_id="codex-1")
        self.insert_attempt(attempt_id="att-antigravity", runtime="antigravity", native_id="agy-1")

        dispatcher = FakeDispatcher()
        monitor = self.make_monitor(dispatcher, interval=0.05)
        monitor.start()

        self.assertTrue(self.wait_until(lambda: "att-antigravity" in dispatcher.observe_calls))
        self.assertTrue(monitor.stop(timeout=1.0))

        self.assertIn("att-antigravity", dispatcher.observe_calls)
        self.assertNotIn("att-claude", dispatcher.observe_calls)
        self.assertNotIn("att-codex", dispatcher.observe_calls)
        # Foreign providers do not count as unresolved antigravity attempts
        self.assertEqual(monitor.snapshot()["unresolved_count"], 0)

    def test_pruning_of_terminal_attempts(self) -> None:
        """11. Attempts transitioned to terminal states ('awaiting_review', 'failed', 'cancelled') are pruned."""
        self.insert_attempt(attempt_id="att-term-1", native_id="nat-term-1", state="running")
        self.insert_attempt(attempt_id="att-term-2", native_id="nat-term-2", state="running")
        self.insert_attempt(attempt_id="att-term-3", native_id="nat-term-3", state="running")

        dispatcher = FakeDispatcher()
        monitor = self.make_monitor(dispatcher, interval=0.05)
        monitor.start()

        self.assertTrue(
            self.wait_until(
                lambda: (
                    "att-term-1" in dispatcher.observe_calls
                    and "att-term-2" in dispatcher.observe_calls
                    and "att-term-3" in dispatcher.observe_calls
                )
            )
        )

        with monitor._lock:
            self.assertIn("att-term-1", monitor._tracking)
            self.assertIn("att-term-2", monitor._tracking)
            self.assertIn("att-term-3", monitor._tracking)

        # Transition to each of the 3 terminal states
        now = time.time()
        with self.store.connect() as db:
            db.execute("UPDATE attempts SET state='awaiting_review', updated_at=? WHERE id='att-term-1'", (now,))
            db.execute("UPDATE attempts SET state='failed', updated_at=? WHERE id='att-term-2'", (now,))
            db.execute("UPDATE attempts SET state='cancelled', updated_at=? WHERE id='att-term-3'", (now,))

        # Wait for the monitor loop to cycle and prune them
        self.assertTrue(
            self.wait_until(
                lambda: (
                    "att-term-1" not in monitor._tracking
                    and "att-term-2" not in monitor._tracking
                    and "att-term-3" not in monitor._tracking
                )
            )
        )

        with monitor._lock:
            self.assertNotIn("att-term-1", monitor._tracking)
            self.assertNotIn("att-term-2", monitor._tracking)
            self.assertNotIn("att-term-3", monitor._tracking)

        self.assertTrue(monitor.stop(timeout=1.0))

    def test_observe_returning_needs_reconcile_treated_as_failure(self) -> None:
        """12. Dispatcher.observe returning {'state': 'needs_reconcile'} increments error_count with cooldown."""
        self.insert_attempt(attempt_id="att-reconcile", native_id="nat-reconcile")
        dispatcher = FakeDispatcher(observe_fn=lambda aid: {"state": "needs_reconcile"})
        monitor = self.make_monitor(dispatcher, interval=0.05)
        monitor.start()

        self.assertTrue(self.wait_until(lambda: monitor.snapshot()["error_count"] >= 1))
        snap = monitor.snapshot()
        self.assertGreaterEqual(snap["error_count"], 1)
        self.assertGreaterEqual(snap["errors"], 1)
        self.assertEqual(snap["observed_count"], 0)

        with monitor._lock:
            track = monitor._tracking.get("att-reconcile", {})
            self.assertGreaterEqual(track.get("fail_count", 0), 1)
            self.assertEqual(track.get("last_error"), "needs_reconcile")
            self.assertGreater(track.get("next_due", 0), time.monotonic() - 0.5)

        self.assertTrue(monitor.stop(timeout=1.0))

    def test_attempts_pending_exception_handling(self) -> None:
        """13. attempts.pending() exceptions increment error_count, trigger bounded cooldown, and keep stats sanitized."""
        class BrokenAttempts:
            def __init__(self) -> None:
                self.calls = 0

            def pending(self) -> list[Any]:
                self.calls += 1
                raise sqlite3.OperationalError("database locked or disk I/O error")

        broken = BrokenAttempts()
        dispatcher = FakeDispatcher()
        monitor = Monitor(broken, dispatcher, interval=0.05, max_parallel=5)
        self.monitors.append(monitor)
        monitor.start()

        self.assertTrue(self.wait_until(lambda: monitor.snapshot()["error_count"] >= 1))
        snap = monitor.snapshot()
        self.assertGreaterEqual(snap["error_count"], 1)
        self.assertEqual(snap["observed_count"], 0)
        # Snapshot must not leak raw exception message
        self.assertNotIn("disk I/O error", str(snap))
        self.assertNotIn("database locked", str(snap))

        self.assertTrue(monitor.stop(timeout=1.0))

    def test_start_during_or_after_timed_out_stop_refuses_spawn_while_live(self) -> None:
        """14. start() called during/after timed-out stop() must not spawn another loop while probes remain live."""
        self.insert_attempt(attempt_id="att-live-probe", native_id="nat-live-probe")

        hang_event = threading.Event()

        def hanging_observe(aid: str) -> dict[str, Any]:
            hang_event.wait(timeout=5.0)
            return {"id": aid, "status": "running"}

        dispatcher = FakeDispatcher(observe_fn=hanging_observe)
        monitor = self.make_monitor(dispatcher, interval=0.05)
        monitor.start()

        self.assertTrue(self.wait_until(lambda: monitor.snapshot()["in_flight"] == 1))
        # Call stop with short timeout so it times out
        self.assertFalse(monitor.stop(timeout=0.05))
        self.assertTrue(monitor.snapshot()["running"])

        initial_thread = monitor._thread

        # Calling start() must not spawn a new thread/loop while prior probe is live
        monitor.start()
        with monitor._lock:
            self.assertEqual(monitor._thread, initial_thread)

        # Release hanging probe and stop cleanly
        hang_event.set()
        self.assertTrue(monitor.stop(timeout=2.0))
        self.assertFalse(monitor.snapshot()["running"])

    def test_monotonic_scheduling_and_wall_clock_last_checked(self) -> None:
        """15. Internal scheduling uses time.monotonic(), last_checked_at is wall-clock time.time()."""
        self.insert_attempt(attempt_id="att-clock-test", native_id="nat-clock-test")
        dispatcher = FakeDispatcher()
        monitor = self.make_monitor(dispatcher, interval=0.05)

        before_wall = time.time()
        before_mono = time.monotonic()
        monitor.start()

        self.assertTrue(self.wait_until(lambda: monitor.snapshot()["last_checked_at"] is not None))
        after_wall = time.time()
        after_mono = time.monotonic()

        snap = monitor.snapshot()
        last_checked = snap["last_checked_at"]
        self.assertIsNotNone(last_checked)
        # last_checked_at is wall-clock timestamp (near epoch ~ 1.7e9)
        self.assertGreaterEqual(last_checked, before_wall - 1.0)
        self.assertLessEqual(last_checked, after_wall + 1.0)

        # Internal tracking next_due uses time.monotonic()
        with monitor._lock:
            track = monitor._tracking.get("att-clock-test", {})
            next_due = track.get("next_due", 0.0)
            self.assertGreaterEqual(next_due, before_mono)
            self.assertLess(next_due, after_mono + 10.0)
            self.assertLess(next_due, 1e8)  # monotonic is much smaller than epoch timestamp

        self.assertTrue(monitor.stop(timeout=1.0))


if __name__ == "__main__":
    unittest.main()
