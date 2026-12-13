"""Read-only lifecycle monitor over existing Attempts/Dispatcher."""
from __future__ import annotations
import concurrent.futures
import math
import threading
import time
from typing import Any

class Monitor:
    """Read-only lifecycle monitor for pending Antigravity attempts."""
    def __init__(self, attempts: Any, dispatcher: Any, interval: float | int = 5, max_parallel: int = 5, extra_poll=None) -> None:
        if isinstance(interval, bool) or not isinstance(interval, (int, float)) or not math.isfinite(interval) or interval <= 0:
            raise ValueError(f"interval must be a finite positive number, got {interval!r}")
        if isinstance(max_parallel, bool) or not isinstance(max_parallel, int) or not (1 <= max_parallel <= 20):
            raise ValueError(f"max_parallel must be an integer between 1 and 20, got {max_parallel!r}")
        self.attempts = attempts
        self.dispatcher = dispatcher
        self.extra_poll = extra_poll
        self.interval = float(interval)
        self.max_parallel = int(max_parallel)
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._executor: concurrent.futures.ThreadPoolExecutor | None = None
        self._in_flight: dict[str, concurrent.futures.Future[None]] = {}
        self._tracking: dict[str, dict[str, Any]] = {}
        self._observed_count = 0
        self._error_count = 0
        self._unresolved_count = 0
        self._last_checked_at: float | None = None
        self._running = False

    def start(self) -> None:
        """Starts the lifecycle monitor. Idempotent."""
        with self._lock:
            if self._running or (self._thread is not None and self._thread.is_alive()) or bool(self._in_flight):
                return
            self._stop_event.clear()
            self._running = True
            if self._executor is None:
                self._executor = concurrent.futures.ThreadPoolExecutor(max_workers=self.max_parallel)
            self._thread = threading.Thread(target=self._run_loop, name="OrchidLifecycleMonitor", daemon=True)
            self._thread.start()

    def stop(self, timeout: float = 35) -> bool:
        """Stops the lifecycle monitor cleanly. Safe for repeated calls."""
        to = timeout if (isinstance(timeout, (int, float)) and timeout >= 0) else 35.0
        deadline = time.monotonic() + to
        with self._lock:
            if not self._running and (self._thread is None or not self._thread.is_alive()) and not self._in_flight:
                return True
            self._stop_event.set()
            thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
            if thread.is_alive():
                return False
        while True:
            with self._lock:
                futures = list(self._in_flight.values())
            if not futures:
                break
            rem = max(0.0, deadline - time.monotonic())
            if rem <= 0:
                return False
            _, not_done = concurrent.futures.wait(futures, timeout=rem)
            if not_done and time.monotonic() >= deadline:
                return False
        with self._lock:
            if self._in_flight:
                return False
            self._running = False
            if self._executor is not None:
                self._executor.shutdown(wait=True)
                self._executor = None
            return True

    def snapshot(self) -> dict[str, Any]:
        """Returns public sanitized stats without tokens or prompt text."""
        with self._lock:
            is_live = (self._thread is not None and self._thread.is_alive()) or bool(self._in_flight)
            return {
                "running": self._running or is_live,
                "in_flight": len(self._in_flight),
                "observed_count": self._observed_count,
                "observed": self._observed_count,
                "error_count": self._error_count,
                "errors": self._error_count,
                "unresolved_count": self._unresolved_count,
                "unresolved": self._unresolved_count,
                "last_checked_at": self._last_checked_at,
            }

    def _probe(self, attempt_id: str) -> None:
        try:
            res = self.extra_poll() if attempt_id == '__handoffs' else self.dispatcher.observe(attempt_id)
            if isinstance(res, dict) and str(res.get("state") or "").strip().lower() == "needs_reconcile":
                raise RuntimeError("needs_reconcile")
            with self._lock:
                self._observed_count += 1
                t = self._tracking.setdefault(attempt_id, {})
                t["fail_count"] = 0
                t["next_due"] = time.monotonic() + self.interval
        except Exception as err:
            err_type = "needs_reconcile" if (isinstance(err, RuntimeError) and str(err) == "needs_reconcile") else type(err).__name__
            with self._lock:
                self._error_count += 1
                t = self._tracking.setdefault(attempt_id, {})
                fc = t.get("fail_count", 0) + 1
                cooldown = max(self.interval, min(60.0, self.interval * (2.0 ** min(fc - 1, 1023))))
                t["fail_count"] = fc
                t["next_due"] = time.monotonic() + cooldown
                t["last_error"] = err_type
        finally:
            with self._lock:
                self._in_flight.pop(attempt_id, None)

    def _run_loop(self) -> None:
        pending_fail_count = 0
        while not self._stop_event.is_set():
            with self._lock:
                self._last_checked_at = time.time()
            try:
                pending = self.attempts.pending()
                pending_fail_count = 0
            except Exception as err:
                pending_fail_count += 1
                with self._lock:
                    self._error_count += 1
                cooldown = max(self.interval, min(60.0, self.interval * (2.0 ** min(pending_fail_count - 1, 1023))))
                self._stop_event.wait(timeout=cooldown)
                continue

            if self._stop_event.is_set():
                break
            now_mono = time.monotonic()
            unresolved, eligible, active_ids = 0, [], set()
            native_enabled = bool(getattr(self.dispatcher, "routes", {}))
            for att in pending:
                if not native_enabled and att.get("runtime") != "antigravity":
                    continue
                aid = att.get("id")
                if not aid:
                    continue
                active_ids.add(aid)
                nid = att.get("native_id")
                handle = att.get("native_handle")
                if native_enabled:
                    if not isinstance(handle, dict) and hasattr(self.dispatcher, "recovery_handle"):
                        try:
                            handle = self.dispatcher.recovery_handle(att)
                            if isinstance(handle, dict):
                                att = dict(att)
                                att["native_handle"] = handle
                        except Exception:
                            handle = None
                    if not isinstance(handle, dict):
                        unresolved += 1
                        continue
                    else:
                        eligible.append(att)
                        continue
                elif not nid or not isinstance(nid, str) or not nid.strip() or nid.startswith("-") or any(c.isspace() or c == "\0" for c in nid):
                    unresolved += 1
                    continue
                eligible.append(att)

            if self.extra_poll is not None:
                active_ids.add('__handoffs')
                eligible.append({'id': '__handoffs', 'created_at': 0})

            with self._lock:
                self._unresolved_count = unresolved
                for tid in list(self._tracking.keys()):
                    if tid not in active_ids and tid not in self._in_flight:
                        del self._tracking[tid]
                for att in eligible:
                    aid = att["id"]
                    if aid not in self._tracking:
                        self._tracking[aid] = {"next_due": 0.0, "fail_count": 0, "created_at": att.get("created_at", 0.0)}
                available = self.max_parallel - len(self._in_flight)
                if available > 0 and not self._stop_event.is_set() and self._executor is not None:
                    ready = [
                        aid for aid in (a["id"] for a in eligible)
                        if aid not in self._in_flight and self._tracking.get(aid, {}).get("next_due", 0.0) <= now_mono
                    ]
                    ready.sort(key=lambda aid: (
                        self._tracking.get(aid, {}).get("next_due", 0.0),
                        self._tracking.get(aid, {}).get("created_at", 0.0),
                        aid,
                    ))
                    for aid in ready[:available]:
                        fut = self._executor.submit(self._probe, aid)
                        self._in_flight[aid] = fut
                earliest_due = min(
                    (t["next_due"] for aid, t in self._tracking.items() if aid not in self._in_flight),
                    default=None,
                )

            if self._stop_event.is_set():
                break
            delay = min(earliest_due - now_mono, 0.5) if earliest_due is not None and earliest_due > now_mono else (0.05 if self._in_flight else 0.5)
            self._stop_event.wait(timeout=max(0.01, min(delay, 1.0)))
