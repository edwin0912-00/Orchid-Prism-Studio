"""Extensive standard-library tests for pure deterministic capacity scheduler simulation.

Covers:
- 100 unique tasks schedule/complete under slots/resources.
- Failure/crash/quota-loss fixture as simulated failure.
- Cancellation blocks dependents and leaves no orphan running.
- Cycles, unknown dependencies, duplicate tasks, malformed inputs validation.
- Stable logical five_groups across reruns via SHA-256.
- GPU and browser resource limits.
- fanout_plan exact 5x20 versus explicit blockers.
- Absolute isolation: zero network, model, or subprocess calls.
- Declarative probe check (probes/live_fanout.py).
- Absence of drain() API.
"""

import hashlib
import http.client
import io
import os
from pathlib import Path
import socket
import subprocess
import sys
from typing import Any
import unittest
import urllib.request

from capacity import Capacity, Task, fanout_plan, _sha256_group


class TestCapacitySchedule100(unittest.TestCase):
    """Test 100 unique tasks scheduling and completion under slots and resources."""

    def test_100_independent_tasks_full_slots(self) -> None:
        """100 unique independent tasks schedule in 1 advance and complete cleanly."""
        tasks = [Task(id=f"task_{i:03d}") for i in range(100)]
        cap = Capacity(tasks, slots=100)

        snap = cap.snapshot()
        self.assertEqual(snap["queued"], 100)
        self.assertEqual(snap["running"], 0)
        self.assertEqual(snap["completed"], 0)
        self.assertEqual(snap["total"], 100)

        scheduled = cap.advance()
        self.assertEqual(len(scheduled), 100)
        self.assertEqual(scheduled, [f"task_{i:03d}" for i in range(100)])

        snap = cap.snapshot()
        self.assertEqual(snap["queued"], 0)
        self.assertEqual(snap["running"], 100)
        self.assertEqual(snap["completed"], 0)
        self.assertEqual(snap["slots"]["used"], 100)
        self.assertEqual(snap["slots"]["available"], 0)

        # Complete all 100 tasks
        for tid in scheduled:
            res = cap.complete(tid)
            self.assertEqual(res["state"], "completed")

        snap = cap.snapshot()
        self.assertEqual(snap["queued"], 0)
        self.assertEqual(snap["running"], 0)
        self.assertEqual(snap["completed"], 100)
        self.assertEqual(snap["slots"]["used"], 0)
        self.assertEqual(snap["slots"]["available"], 100)

        # Advancing again returns empty list
        self.assertEqual(cap.advance(), [])

    def test_100_tasks_constrained_slots(self) -> None:
        """100 unique tasks under slots=20 schedule deterministically across 5 rounds."""
        tasks = [Task(id=f"t_{i:03d}") for i in range(100)]
        cap = Capacity(tasks, slots=20)

        all_scheduled = []
        rounds = 0
        while True:
            scheduled = cap.advance()
            if not scheduled:
                break
            rounds += 1
            self.assertEqual(len(scheduled), 20)
            all_scheduled.extend(scheduled)
            for tid in scheduled:
                cap.complete(tid)

        self.assertEqual(rounds, 5)
        self.assertEqual(len(all_scheduled), 100)
        self.assertEqual(all_scheduled, [f"t_{i:03d}" for i in range(100)])

        snap = cap.snapshot()
        self.assertEqual(snap["completed"], 100)
        self.assertEqual(snap["running"], 0)
        self.assertEqual(snap["queued"], 0)

    def test_multi_stage_100_tasks_pipeline(self) -> None:
        """10 stages of 10 tasks each; each stage depends on previous stage."""
        tasks = []
        for s in range(10):
            prev_deps = [f"s_{s-1}_{k:02d}" for k in range(10)] if s > 0 else []
            for k in range(10):
                tasks.append(Task(id=f"s_{s}_{k:02d}", dependencies=list(prev_deps)))

        cap = Capacity(tasks, slots=100)

        for s in range(10):
            scheduled = cap.advance()
            expected = [f"s_{s}_{k:02d}" for k in range(10)]
            self.assertEqual(scheduled, expected, f"Failed at stage {s}")
            for tid in scheduled:
                cap.complete(tid)

        snap = cap.snapshot()
        self.assertEqual(snap["completed"], 100)


class TestFailureCrashQuotaLossFixture(unittest.TestCase):
    """Test simulated failure, crash, and quota-loss fixture with recursive downstream blocking."""

    def test_crash_quota_loss_blocks_downstream_recursively(self) -> None:
        """A simulated quota loss on upstream task recursively blocks all downstream tasks."""
        # DAG:
        # root1 -> mid1 -> leaf1
        # mid1 -> leaf2
        # independent_task (no deps)
        tasks = [
            Task(id="root1"),
            Task(id="mid1", dependencies=["root1"]),
            Task(id="leaf1", dependencies=["mid1"]),
            Task(id="leaf2", dependencies=["mid1"]),
            Task(id="independent_task"),
        ]
        cap = Capacity(tasks, slots=10)

        scheduled = cap.advance()
        self.assertEqual(scheduled, ["root1", "independent_task"])

        # Simulate provider quota loss / crash on root1
        fail_res = cap.fail("root1", reason="quota_loss: Antigravity daily request limit reached")
        self.assertEqual(fail_res["state"], "failed")
        self.assertIn("quota_loss", fail_res["reason"])

        # root1 is failed, slot released
        snap = cap.snapshot()
        self.assertEqual(snap["failed"], 1)
        self.assertEqual(snap["running"], 1)  # independent_task still running!
        self.assertEqual(snap["blocked"], 3)  # mid1, leaf1, leaf2 all recursively blocked!
        self.assertEqual(snap["queued"], 0)

        # Inspect blocked tasks and reasons
        mid_info = cap.get_task("mid1")
        self.assertEqual(mid_info["state"], "blocked")
        self.assertIn("root1", mid_info["block_reason"])
        self.assertIn("quota_loss", mid_info["block_reason"])

        leaf1_info = cap.get_task("leaf1")
        self.assertEqual(leaf1_info["state"], "blocked")

        # advance cannot schedule blocked tasks
        self.assertEqual(cap.advance(), [])

        # independent_task can complete cleanly
        cap.complete("independent_task")
        snap = cap.snapshot()
        self.assertEqual(snap["completed"], 1)
        self.assertEqual(snap["failed"], 1)
        self.assertEqual(snap["blocked"], 3)
        self.assertEqual(snap["running"], 0)

    def test_fail_queued_task(self) -> None:
        """Failing a queued task directly triggers recursive downstream blocking."""
        tasks = [
            Task(id="prep"),
            Task(id="process", dependencies=["prep"]),
        ]
        cap = Capacity(tasks, slots=10)
        # Fail prep before it even runs (e.g. pre-flight provider check failed)
        cap.fail("prep", reason="preflight_auth_expired")

        snap = cap.snapshot()
        self.assertEqual(snap["failed"], 1)
        self.assertEqual(snap["blocked"], 1)
        self.assertEqual(snap["queued"], 0)
        self.assertEqual(cap.advance(), [])

    def test_invalid_fail_transitions(self) -> None:
        """Fail must reject terminal tasks, unknown tasks, and invalid types."""
        tasks = [Task(id="t1")]
        cap = Capacity(tasks)
        cap.advance()
        cap.complete("t1")

        with self.assertRaises(ValueError):
            cap.fail("t1")  # Already completed
        with self.assertRaises(ValueError):
            cap.fail("unknown_task")  # Unknown task
        with self.assertRaises(ValueError):
            cap.fail(123)  # type: ignore


class TestCancellationBlocksDependents(unittest.TestCase):
    """Test cancellation semantics: blocks dependents, leaves no orphan running."""

    def test_cancellation_exact_id_no_orphan_running(self) -> None:
        """Cancellation targets exact simulated ID; downstream blocked, unrelated unaffected."""
        tasks = [
            Task(id="job_a"),
            Task(id="job_b", dependencies=["job_a"]),
            Task(id="job_c", dependencies=["job_b"]),
            Task(id="unrelated_1"),
            Task(id="unrelated_2", dependencies=["unrelated_1"]),
        ]
        cap = Capacity(tasks, slots=10)

        scheduled = cap.advance()
        self.assertEqual(scheduled, ["job_a", "unrelated_1"])

        # Cancel job_a
        cancel_res = cap.cancel("job_a", reason="operator requested abort")
        self.assertEqual(cancel_res["state"], "cancelled")

        snap = cap.snapshot()
        self.assertEqual(snap["cancelled"], 1)
        self.assertEqual(snap["blocked"], 2)  # job_b and job_c blocked
        self.assertEqual(snap["running"], 1)  # unrelated_1 running (not orphan, valid)
        self.assertEqual(snap["queued"], 1)   # unrelated_2 still queued waiting for unrelated_1

        # Check blocked states
        self.assertEqual(cap.get_task("job_b")["state"], "blocked")
        self.assertEqual(cap.get_task("job_c")["state"], "blocked")

        # Unrelated pipeline completes normally
        cap.complete("unrelated_1")
        sched2 = cap.advance()
        self.assertEqual(sched2, ["unrelated_2"])
        cap.complete("unrelated_2")

        final_snap = cap.snapshot()
        self.assertEqual(final_snap["completed"], 2)
        self.assertEqual(final_snap["cancelled"], 1)
        self.assertEqual(final_snap["blocked"], 2)
        self.assertEqual(final_snap["running"], 0)
        self.assertEqual(final_snap["queued"], 0)

    def test_cancel_invalid_transitions(self) -> None:
        """Cancel rejects non-existent tasks, non-string IDs, and terminal states."""
        tasks = [Task(id="t1")]
        cap = Capacity(tasks)
        cap.cancel("t1")  # Cancel while queued is allowed

        with self.assertRaises(ValueError):
            cap.cancel("t1")  # Already cancelled
        with self.assertRaises(ValueError):
            cap.cancel("ghost_task")
        with self.assertRaises(ValueError):
            cap.cancel(None)  # type: ignore


class TestValidationAndMalformedInputs(unittest.TestCase):
    """Test rejection of duplicates, unknown dependencies, cycles, and malformed inputs."""

    def test_duplicate_tasks_rejected(self) -> None:
        """Duplicate task IDs are strictly rejected."""
        with self.assertRaises(ValueError):
            Capacity([Task(id="t1"), Task(id="t1")])

        with self.assertRaises(ValueError):
            Capacity([{"id": "t1", "dependencies": [], "resources": []},
                      {"id": "t1", "dependencies": [], "resources": []}])

    def test_unknown_dependencies_rejected(self) -> None:
        """Unknown dependency IDs are strictly rejected."""
        with self.assertRaises(ValueError):
            Capacity([Task(id="t1", dependencies=["missing_task"])])

    def test_cycles_rejected(self) -> None:
        """Direct cycles, self-dependencies, and indirect cycles are strictly rejected."""
        # Self-dependency
        with self.assertRaises(ValueError):
            Task(id="t1", dependencies=["t1"])

        with self.assertRaises(ValueError):
            Capacity([{"id": "t1", "dependencies": ["t1"], "resources": []}])

        # Direct 2-node cycle
        with self.assertRaises(ValueError):
            Capacity([
                Task(id="t1", dependencies=["t2"]),
                Task(id="t2", dependencies=["t1"]),
            ])

        # 4-node cycle: A -> B -> C -> D -> B
        with self.assertRaises(ValueError):
            Capacity([
                Task(id="a", dependencies=[]),
                Task(id="b", dependencies=["a", "d"]),
                Task(id="c", dependencies=["b"]),
                Task(id="d", dependencies=["c"]),
            ])

    def test_conservative_id_validation(self) -> None:
        """Conservative IDs must be 1..64 chars alphanumeric, '_', '-'; no leading '-'."""
        invalid_ids = [
            "",
            "   ",
            "-leading-hyphen",
            "space in id",
            "special@char",
            "slash/in/id",
            "null\0byte",
            "x" * 65,
            123,
            None,
        ]
        for bad_id in invalid_ids:
            with self.subTest(bad_id=bad_id):
                with self.assertRaises((ValueError, TypeError)):
                    Task(id=bad_id)  # type: ignore

    def test_conservative_resource_validation(self) -> None:
        """Conservative resources must be non-empty strings with valid characters."""
        invalid_res = [
            "",
            "   ",
            "-leading-hyphen",
            "has space",
            "dollar$sign",
            "x" * 65,
            None,
            123,
        ]
        for bad in invalid_res:
            with self.subTest(bad=bad):
                with self.assertRaises((ValueError, TypeError)):
                    Task(id="t1", resources=[bad])  # type: ignore

    def test_slots_validation(self) -> None:
        """Slots must be a strict int 1..100."""
        invalid_slots = [
            0,
            -1,
            101,
            500,
            True,   # bool is subclass of int; must be strictly int
            False,
            "100",
            50.0,
            None,
        ]
        for bad in invalid_slots:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    Capacity([Task(id="t1")], slots=bad)  # type: ignore

    def test_resource_limits_validation(self) -> None:
        """Resource limits must map conservative strings to positive strict ints."""
        invalid_limits = [
            {"gpu": 0},
            {"gpu": -1},
            {"gpu": "2"},
            {"gpu": True},
            {"gpu": 2.5},
            {"-gpu": 1},
            {"": 1},
            "not_a_dict",
        ]
        for bad in invalid_limits:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    Capacity([Task(id="t1")], resource_limits=bad)  # type: ignore

    def test_duplicate_dependencies_or_resources(self) -> None:
        """Tasks cannot have duplicate dependencies or duplicate resources."""
        with self.assertRaises(ValueError):
            Task(id="t1", dependencies=["d1", "d1"])

        with self.assertRaises(ValueError):
            Task(id="t1", resources=["gpu", "gpu"])


class TestStableGroupsAcrossReruns(unittest.TestCase):
    """Test logical five_groups allocation stably from SHA-256 of task ID."""

    def test_sha256_group_allocation_determinism(self) -> None:
        """Group allocation stably hashes into 1..5 matching exact SHA-256 formula."""
        for i in range(100):
            tid = f"task_{i:03d}"
            digest = hashlib.sha256(tid.encode("utf-8")).hexdigest()
            expected_group = (int(digest, 16) % 5) + 1
            self.assertIn(expected_group, (1, 2, 3, 4, 5))
            self.assertEqual(_sha256_group(tid), expected_group)

    def test_snapshot_five_groups_structure(self) -> None:
        """Snapshot reports five_groups stably across reruns without fake percentages."""
        tasks = [Task(id=f"worker_task_{i:03d}") for i in range(100)]
        cap1 = Capacity(tasks)
        cap2 = Capacity(tasks)

        snap1 = cap1.snapshot()
        snap2 = cap2.snapshot()

        self.assertEqual(snap1["five_groups"], snap2["five_groups"])
        self.assertTrue(snap1["is_simulation"])
        self.assertEqual(snap1["census_claim"], "none (pure simulation)")

        # Verify no percentage strings anywhere in snapshot
        snap_str = str(snap1)
        self.assertNotIn("%", snap_str)
        self.assertNotIn("percent", snap_str.lower())

        # Verify groups 1..5 cover all 100 tasks exactly
        total_in_groups = 0
        for g in range(1, 6):
            g_data = snap1["five_groups"][g]
            self.assertEqual(g_data["group"], g)
            total_in_groups += g_data["total"]

            # Check multi-key access (int, str, 'group_X')
            self.assertEqual(snap1["five_groups"][str(g)]["total"], g_data["total"])
            self.assertEqual(snap1["five_groups"][f"group_{g}"]["total"], g_data["total"])

        self.assertEqual(total_in_groups, 100)


class TestGPUAndBrowserResourceLimits(unittest.TestCase):
    """Test scheduling constrained by GPU, browser, and custom resource limits."""

    def test_gpu_and_browser_concurrency_limits(self) -> None:
        """Tasks requiring GPU and browser respect limits while non-resource tasks proceed."""
        tasks = [
            Task(id="gpu_1", resources=["gpu"]),
            Task(id="gpu_2", resources=["gpu"]),
            Task(id="gpu_3", resources=["gpu"]),
            Task(id="browser_1", resources=["browser"]),
            Task(id="browser_2", resources=["browser"]),
            Task(id="cpu_1"),
            Task(id="cpu_2"),
        ]
        limits = {"gpu": 2, "browser": 1}
        cap = Capacity(tasks, slots=10, resource_limits=limits)

        # advance should schedule:
        # gpu_1 (1/2 gpu), gpu_2 (2/2 gpu saturated)
        # browser_1 (1/1 browser saturated)
        # cpu_1, cpu_2 (no resource limits)
        # gpu_3 and browser_2 cannot be scheduled
        scheduled = cap.advance()
        self.assertEqual(scheduled, ["gpu_1", "gpu_2", "browser_1", "cpu_1", "cpu_2"])

        snap = cap.snapshot()
        self.assertEqual(snap["resource_use"]["gpu"], 2)
        self.assertEqual(snap["resource_use"]["browser"], 1)
        self.assertEqual(snap["running"], 5)
        self.assertEqual(snap["queued"], 2)

        # Complete gpu_1: releases 1 GPU
        cap.complete("gpu_1")
        snap = cap.snapshot()
        self.assertEqual(snap["resource_use"]["gpu"], 1)

        # Next advance schedules gpu_3
        sched2 = cap.advance()
        self.assertEqual(sched2, ["gpu_3"])
        self.assertEqual(cap.snapshot()["resource_use"]["gpu"], 2)

        # Complete browser_1: releases browser
        cap.complete("browser_1")
        self.assertEqual(cap.snapshot()["resource_use"]["browser"], 0)

        # Next advance schedules browser_2
        sched3 = cap.advance()
        self.assertEqual(sched3, ["browser_2"])
        self.assertEqual(cap.snapshot()["resource_use"]["browser"], 1)

    def test_resource_freed_on_fail_and_cancel(self) -> None:
        """Resources held by running tasks are freed immediately upon fail or cancel."""
        tasks = [
            Task(id="g1", resources=["gpu"]),
            Task(id="g2", resources=["gpu"]),
            Task(id="g3", resources=["gpu"]),
        ]
        cap = Capacity(tasks, slots=5, resource_limits={"gpu": 2})

        cap.advance()  # schedules g1, g2
        self.assertEqual(cap.snapshot()["resource_use"]["gpu"], 2)

        # Fail g1 -> frees 1 gpu slot
        cap.fail("g1", reason="hardware error")
        self.assertEqual(cap.snapshot()["resource_use"]["gpu"], 1)

        # g3 can now be scheduled
        self.assertEqual(cap.advance(), ["g3"])
        self.assertEqual(cap.snapshot()["resource_use"]["gpu"], 2)

        # Cancel g2 -> frees 1 gpu slot
        cap.cancel("g2", reason="timeout")
        self.assertEqual(cap.snapshot()["resource_use"]["gpu"], 1)


class TestFanoutPlan(unittest.TestCase):
    """Test fanout_plan: declares target 5x20 only when 100 independent tasks & limits permit."""

    def test_fanout_plan_exact_5x20_declared(self) -> None:
        """100 independent tasks with 100 slots and no resource blockers declares target 5x20."""
        tasks = [Task(id=f"t_{i:03d}") for i in range(100)]
        plan = fanout_plan(tasks, slots=100)

        self.assertTrue(plan["declared"])
        self.assertEqual(plan["target"], "5x20")
        self.assertEqual(plan["groups"], 5)
        self.assertEqual(plan["workers_per_group"], 20)
        self.assertEqual(plan["total_tasks"], 100)
        self.assertEqual(plan["blockers"], [])
        self.assertTrue(plan["is_simulation"])
        self.assertFalse(plan["claim_real_worker_census"])

        # Test method on Capacity
        cap = Capacity(tasks, slots=100)
        method_plan = cap.fanout_plan()
        self.assertEqual(method_plan["target"], "5x20")
        self.assertTrue(method_plan["declared"])

    def test_fanout_plan_blocked_by_task_count(self) -> None:
        """Fewer than 100 tasks produces a reduced plan with explicit blocker."""
        tasks = [Task(id=f"t_{i:03d}") for i in range(99)]
        plan = fanout_plan(tasks, slots=100)

        self.assertFalse(plan["declared"])
        self.assertEqual(plan["target"], "reduced")
        self.assertTrue(any("Task count (99)" in b for b in plan["blockers"]))
        self.assertTrue(plan["is_simulation"])
        self.assertFalse(plan["claim_real_worker_census"])

    def test_fanout_plan_blocked_by_dependencies(self) -> None:
        """100 tasks with inter-dependencies produces a reduced plan with explicit blocker."""
        tasks = [Task(id="t_000")]
        for i in range(1, 100):
            tasks.append(Task(id=f"t_{i:03d}", dependencies=["t_000"]))

        plan = fanout_plan(tasks, slots=100)
        self.assertFalse(plan["declared"])
        self.assertEqual(plan["target"], "reduced")
        self.assertTrue(any("Tasks have dependencies" in b for b in plan["blockers"]))

    def test_fanout_plan_blocked_by_slots(self) -> None:
        """Slots < 100 produces a reduced plan with explicit blocker."""
        tasks = [Task(id=f"t_{i:03d}") for i in range(100)]
        plan = fanout_plan(tasks, slots=50)

        self.assertFalse(plan["declared"])
        self.assertEqual(plan["target"], "reduced")
        self.assertTrue(any("slots" in b.lower() for b in plan["blockers"]))

    def test_fanout_plan_blocked_by_resource_limits(self) -> None:
        """100 tasks requiring GPU when GPU limit is 4 produces reduced plan with explicit blocker."""
        tasks = [Task(id=f"t_{i:03d}", resources=["gpu"]) for i in range(100)]
        plan = fanout_plan(tasks, slots=100, resource_limits={"gpu": 4})

        self.assertFalse(plan["declared"])
        self.assertEqual(plan["target"], "reduced")
        self.assertTrue(any("Resource limit exceeded for 'gpu'" in b for b in plan["blockers"]))


class TestNoDrainAPI(unittest.TestCase):
    """Test that drain() API is strictly absent."""

    def test_no_drain_method(self) -> None:
        """Neither Capacity class nor Capacity instances expose a drain method."""
        self.assertFalse(hasattr(Capacity, "drain"))
        cap = Capacity([Task(id="t1")])
        self.assertFalse(hasattr(cap, "drain"))


class TestNoNetworkModelSubprocessCalls(unittest.TestCase):
    """Verify complete isolation: zero socket, urllib, http, or subprocess invocations."""

    def test_pure_in_memory_isolation(self) -> None:
        """Ensure full simulation lifecycle makes zero external network or process calls."""
        def forbidden_call(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("FORBIDDEN: external network/subprocess call attempted during simulation")

        # Monkeypatch standard network and process libraries
        orig_socket = socket.socket
        orig_urlopen = urllib.request.urlopen
        orig_http = http.client.HTTPConnection
        orig_popen = subprocess.Popen
        orig_run = subprocess.run

        try:
            socket.socket = forbidden_call  # type: ignore
            urllib.request.urlopen = forbidden_call  # type: ignore
            http.client.HTTPConnection = forbidden_call  # type: ignore
            subprocess.Popen = forbidden_call  # type: ignore
            subprocess.run = forbidden_call  # type: ignore

            # Run 100 tasks lifecycle
            tasks = [Task(id=f"iso_{i:03d}") for i in range(100)]
            cap = Capacity(tasks, slots=100)
            scheduled = cap.advance()
            self.assertEqual(len(scheduled), 100)
            for tid in scheduled:
                cap.complete(tid)
            snap = cap.snapshot()
            self.assertEqual(snap["completed"], 100)

            # Test fanout plan
            plan = fanout_plan(tasks, slots=100)
            self.assertTrue(plan["declared"])

        finally:
            socket.socket = orig_socket
            urllib.request.urlopen = orig_urlopen
            http.client.HTTPConnection = orig_http
            subprocess.Popen = orig_popen
            subprocess.run = orig_run


class TestPublicDistribution(unittest.TestCase):
    """Ensure public source packages omit live-provider probe scripts."""

    def test_live_provider_probe_is_not_included(self) -> None:
        probe_path = Path(__file__).parent / "probes" / "live_fanout.py"
        self.assertFalse(probe_path.exists(), "live provider probes are local-only artifacts")


if __name__ == "__main__":
    unittest.main()

