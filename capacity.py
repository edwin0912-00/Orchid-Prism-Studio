"""Pure deterministic capacity scheduler simulation.

This module provides a pure in-memory deterministic capacity scheduler (Capacity)
and fanout planning (fanout_plan) for Orchid-1 P08.

Key properties:
- In-memory deterministic state (no network, model, or subprocess execution).
- Strict validation of tasks, conservative IDs, slots (1..100), and resource limits.
- Stable deterministic ordering (no builtin hash nondeterminism).
- Exact simulated transitions for complete, fail, and cancel.
- Recursive blocking of downstream dependents upon failure or cancellation.
- No orphan running tasks; no broad cancellation; no automatic retry.
- Logical five_groups allocated stably via SHA-256 (no fake percentages or census claims).
- fanout_plan declares target 5x20 only when 100 independent ready tasks and limits permit.
- No drain() API.
"""

from dataclasses import dataclass, field
import hashlib
import re
from typing import Any, Dict, List, Optional, Sequence, Union

CONSERVATIVE_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
CONSERVATIVE_RESOURCE_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,63}$")


def _validate_conservative_id(val: Any, name: str = "id") -> str:
    """Validate conservative identifier: 1-64 chars, alphanumeric, '_', '-'; no leading '-'."""
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"{name} must be a non-empty string, got {val!r}")
    if "\0" in val:
        raise ValueError(f"{name} cannot contain NUL byte")
    if not CONSERVATIVE_ID_RE.match(val):
        raise ValueError(
            f"{name} must be a conservative identifier (1-64 alphanumeric, '_', '-'; no leading '-'): {val!r}"
        )
    return val


def _validate_conservative_resource(val: Any, name: str = "resource") -> str:
    """Validate conservative resource string: 1-64 chars, alphanumeric, '_', '-', '.', ':'."""
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"{name} must be a non-empty string, got {val!r}")
    if "\0" in val:
        raise ValueError(f"{name} cannot contain NUL byte")
    if not CONSERVATIVE_RESOURCE_RE.match(val):
        raise ValueError(
            f"{name} must be a conservative string (1-64 alphanumeric, '_', '-', '.', ':'): {val!r}"
        )
    return val


def _validate_unique_strings(values: Any, validator: Any, name: str) -> list[str]:
    if not isinstance(values, list):
        raise ValueError(f"{name} must be a list")
    result = [validator(value, name) for value in values]
    if len(result) != len(set(result)):
        raise ValueError(f"{name} contains duplicates")
    return result


def _sha256_group(task_id: str) -> int:
    """Allocate logical groups 1..5 stably from SHA-256 of task ID."""
    digest = hashlib.sha256(task_id.encode("utf-8")).hexdigest()
    return (int(digest, 16) % 5) + 1


@dataclass(frozen=True)
class Task:
    """Immutable task definition for capacity scheduling."""

    id: str
    dependencies: list[str] = field(default_factory=list)
    resources: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        _validate_conservative_id(self.id, "Task id")
        dependencies = _validate_unique_strings(self.dependencies, _validate_conservative_id, f"Task '{self.id}' dependency")
        resources = _validate_unique_strings(self.resources, _validate_conservative_resource, f"Task '{self.id}' resource")
        for dep in dependencies:
            if dep == self.id:
                raise ValueError(f"Task '{self.id}' cannot depend on itself")


class _TaskRecord:
    """Internal mutable tracking record for a task during simulation."""

    __slots__ = (
        "id",
        "dependencies",
        "resources",
        "state",
        "block_reason",
        "fail_reason",
        "cancel_reason",
        "group",
    )

    def __init__(self, id: str, dependencies: list[str], resources: list[str]) -> None:
        self.id = id
        self.dependencies = dependencies
        self.resources = resources
        self.state = "queued"
        self.block_reason: Optional[str] = None
        self.fail_reason: Optional[str] = None
        self.cancel_reason: Optional[str] = None
        self.group = _sha256_group(id)


class GroupDict(dict):
    """Dictionary supporting integer keys (1..5), string digits ('1'..'5'), and 'group_1'..'group_5'."""

    def __getitem__(self, key: Any) -> Any:
        return super().__getitem__(self._norm(key))

    def __contains__(self, key: Any) -> bool:
        return super().__contains__(self._norm(key))

    def get(self, key: Any, default: Any = None) -> Any:
        try:
            return self[key]
        except KeyError:
            return default

    @staticmethod
    def _norm(key: Any) -> Any:
        if isinstance(key, int):
            return key
        if isinstance(key, str):
            if key.isdigit():
                return int(key)
            if key.startswith("group_") and key[6:].isdigit():
                return int(key[6:])
        return key


def _extract_and_validate_task(raw: Any) -> tuple[str, list[str], list[str]]:
    """Extract and validate (id, dependencies, resources) from task object or dict."""
    if isinstance(raw, dict):
        if "id" not in raw or "dependencies" not in raw or "resources" not in raw:
            raise ValueError(f"Malformed task dict missing required fields: {raw!r}")
        task_id = raw["id"]
        deps = raw["dependencies"]
        res = raw["resources"]
    elif hasattr(raw, "id") and hasattr(raw, "dependencies") and hasattr(raw, "resources"):
        task_id = raw.id
        deps = raw.dependencies
        res = raw.resources
    else:
        raise ValueError(f"Malformed task input (expected Task or dict with id/dependencies/resources): {raw!r}")

    _validate_conservative_id(task_id, "Task id")
    deps = _validate_unique_strings(deps, _validate_conservative_id, f"Task '{task_id}' dependency")
    res = _validate_unique_strings(res, _validate_conservative_resource, f"Task '{task_id}' resource")
    for d in deps:
        if d == task_id:
            raise ValueError(f"Task '{task_id}' cannot depend on itself")

    return task_id, list(deps), list(res)


class Capacity:
    """Pure deterministic capacity scheduler simulation.

    Slots is a strict int 1..100.
    resource_limits maps resource strings to positive strict ints.
    Tasks are maintained in strictly deterministic order with no hash nondeterminism.
    """

    def __init__(
        self,
        tasks: Sequence[Any],
        slots: int = 100,
        resource_limits: Optional[Dict[str, int]] = None,
    ) -> None:
        if type(slots) is not int or slots < 1 or slots > 100:
            raise ValueError(f"slots must be a strict int 1..100, got {slots!r}")
        self.slots: int = slots

        if resource_limits is None:
            resource_limits = {}
        if not isinstance(resource_limits, dict):
            raise ValueError(f"resource_limits must be a dict, got {type(resource_limits).__name__}")
        self.resource_limits: Dict[str, int] = {}
        for r_name, r_limit in resource_limits.items():
            _validate_conservative_resource(r_name, "resource name in resource_limits")
            if type(r_limit) is not int or r_limit <= 0:
                raise ValueError(
                    f"resource limit for '{r_name}' must be a positive strict int, got {r_limit!r}"
                )
            self.resource_limits[r_name] = r_limit

        if tasks is None or not isinstance(tasks, (list, tuple)):
            raise ValueError(f"tasks must be a sequence, got {type(tasks).__name__}")

        self._tasks: Dict[str, _TaskRecord] = {}
        self._task_order: List[str] = []
        seen_ids: set[str] = set()

        # Pass 1: Parse, validate format, detect duplicate tasks
        for raw in tasks:
            tid, deps, res = _extract_and_validate_task(raw)
            if tid in seen_ids:
                raise ValueError(f"Duplicate task id: '{tid}'")
            seen_ids.add(tid)
            self._task_order.append(tid)
            self._tasks[tid] = _TaskRecord(tid, deps, res)

        # Pass 2: Verify all dependencies refer to known tasks
        for tid in self._task_order:
            record = self._tasks[tid]
            for dep in record.dependencies:
                if dep not in self._tasks:
                    raise ValueError(f"Unknown dependency '{dep}' declared for task '{tid}'")

        # Pass 3: Cycle detection using 3-color DFS
        # 0 = unvisited, 1 = visiting, 2 = visited
        visit_state: Dict[str, int] = {}

        def check_cycle(curr: str) -> None:
            state = visit_state.get(curr, 0)
            if state == 1:
                raise ValueError(f"Dependency cycle detected involving task '{curr}'")
            if state == 2:
                return
            visit_state[curr] = 1
            for dep in self._tasks[curr].dependencies:
                check_cycle(dep)
            visit_state[curr] = 2

        for tid in self._task_order:
            if visit_state.get(tid, 0) == 0:
                check_cycle(tid)

        # Build reverse dependency map for downstream blocking
        self._dependents: Dict[str, List[str]] = {tid: [] for tid in self._task_order}
        for tid in self._task_order:
            for dep in self._tasks[tid].dependencies:
                self._dependents[dep].append(tid)

    def advance(self) -> List[str]:
        """Schedule ready tasks up to available global slots and resource limits.

        Returns scheduled task IDs in deterministic stable order.
        Only tasks whose dependencies are completely satisfied (completed) can run.
        """
        running_records = [self._tasks[tid] for tid in self._task_order if self._tasks[tid].state == "running"]
        running_count = len(running_records)
        available_slots = self.slots - running_count
        if available_slots <= 0:
            return []

        # Current resource utilization
        current_res: Dict[str, int] = {r: 0 for r in self.resource_limits}
        for t in running_records:
            for r in t.resources:
                current_res[r] = current_res.get(r, 0) + 1

        scheduled: List[str] = []

        # Deterministic scan of queued tasks in initial insertion order
        for tid in self._task_order:
            record = self._tasks[tid]
            if record.state != "queued":
                continue

            # Verify all dependencies completed successfully
            deps_ok = True
            for dep in record.dependencies:
                if self._tasks[dep].state != "completed":
                    deps_ok = False
                    break
            if not deps_ok:
                continue

            # Check slot limit
            if available_slots <= 0:
                break

            # Check resource limits
            res_ok = True
            for r in record.resources:
                if r in self.resource_limits:
                    if current_res.get(r, 0) + 1 > self.resource_limits[r]:
                        res_ok = False
                        break
            if not res_ok:
                continue

            # Transition to running
            record.state = "running"
            available_slots -= 1
            for r in record.resources:
                current_res[r] = current_res.get(r, 0) + 1
            scheduled.append(tid)

        return scheduled

    def complete(self, task_id: str) -> Dict[str, Any]:
        """Transition running task to completed and release its capacity."""
        if not isinstance(task_id, str):
            raise ValueError(f"task_id must be a string, got {type(task_id).__name__}")
        if task_id not in self._tasks:
            raise ValueError(f"Unknown task: {task_id}")
        record = self._tasks[task_id]
        if record.state != "running":
            raise ValueError(f"Cannot complete task '{task_id}' in state '{record.state}'")

        record.state = "completed"
        return {"id": task_id, "state": "completed"}

    def fail(self, task_id: str, reason: Optional[str] = None) -> Dict[str, Any]:
        """Transition running or queued task to failed and recursively block downstream."""
        if not isinstance(task_id, str):
            raise ValueError(f"task_id must be a string, got {type(task_id).__name__}")
        if task_id not in self._tasks:
            raise ValueError(f"Unknown task: {task_id}")
        record = self._tasks[task_id]
        if record.state not in ("running", "queued"):
            raise ValueError(f"Cannot fail task '{task_id}' in state '{record.state}'")

        clean_reason = reason.strip() if isinstance(reason, str) and reason.strip() else "simulated failure"
        record.state = "failed"
        record.fail_reason = clean_reason

        # Recursively block downstream queued tasks
        self._block_downstream(task_id, f"dependency '{task_id}' failed: {clean_reason}")
        return {"id": task_id, "state": "failed", "reason": clean_reason}

    def cancel(self, task_id: str, reason: Optional[str] = None) -> Dict[str, Any]:
        """Transition running or queued task to cancelled and recursively block downstream.

        Must target an exact known simulated task ID. Unrelated tasks are never altered.
        """
        if not isinstance(task_id, str):
            raise ValueError(f"task_id must be a string, got {type(task_id).__name__}")
        if task_id not in self._tasks:
            raise ValueError(f"Unknown task: {task_id}")
        record = self._tasks[task_id]
        if record.state not in ("running", "queued"):
            raise ValueError(f"Cannot cancel task '{task_id}' in state '{record.state}'")

        clean_reason = reason.strip() if isinstance(reason, str) and reason.strip() else "cancelled by user"
        record.state = "cancelled"
        record.cancel_reason = clean_reason

        # Recursively block downstream queued tasks
        self._block_downstream(task_id, f"dependency '{task_id}' cancelled: {clean_reason}")
        return {"id": task_id, "state": "cancelled", "reason": clean_reason}

    def _block_downstream(self, upstream_id: str, reason: str) -> None:
        """Recursively block all queued tasks depending on upstream_id in deterministic order."""
        queue: List[str] = list(self._dependents.get(upstream_id, []))
        visited_block: set[str] = set()

        while queue:
            child_id = queue.pop(0)
            if child_id in visited_block:
                continue
            visited_block.add(child_id)

            child = self._tasks[child_id]
            if child.state == "queued":
                child.state = "blocked"
                child.block_reason = reason
                for next_child in self._dependents.get(child_id, []):
                    queue.append(next_child)

    def snapshot(self) -> Dict[str, Any]:
        """Report snapshot with state counts, resource use, and logical five_groups.

        Allocates groups 1..5 stably from SHA-256 of task ID.
        Contains no fake percentages and makes no claim of real worker census.
        """
        counts = {
            "queued": 0,
            "running": 0,
            "completed": 0,
            "failed": 0,
            "cancelled": 0,
            "blocked": 0,
        }
        for t in self._tasks.values():
            counts[t.state] = counts.get(t.state, 0) + 1

        resource_use = {r: 0 for r in self.resource_limits}
        for t in self._tasks.values():
            if t.state == "running":
                for r in t.resources:
                    resource_use[r] = resource_use.get(r, 0) + 1

        groups_data: Dict[int, Dict[str, Any]] = {}
        for g in range(1, 6):
            group_tasks = [t for t in self._tasks.values() if t.group == g]
            groups_data[g] = {
                "group": g,
                "tasks": [t.id for t in group_tasks],
                "total": len(group_tasks),
                "queued": sum(1 for t in group_tasks if t.state == "queued"),
                "running": sum(1 for t in group_tasks if t.state == "running"),
                "completed": sum(1 for t in group_tasks if t.state == "completed"),
                "failed": sum(1 for t in group_tasks if t.state == "failed"),
                "cancelled": sum(1 for t in group_tasks if t.state == "cancelled"),
                "blocked": sum(1 for t in group_tasks if t.state == "blocked"),
            }

        return {
            "queued": counts["queued"],
            "running": counts["running"],
            "completed": counts["completed"],
            "failed": counts["failed"],
            "cancelled": counts["cancelled"],
            "blocked": counts["blocked"],
            "counts": counts,
            "total": len(self._tasks),
            "slots": {
                "total": self.slots,
                "used": counts["running"],
                "available": self.slots - counts["running"],
            },
            "resource_use": resource_use,
            "five_groups": GroupDict(groups_data),
            "is_simulation": True,
            "census_claim": "none (pure simulation)",
        }

    def get_task(self, task_id: str) -> Dict[str, Any]:
        """Return inspection record for a single task."""
        if task_id not in self._tasks:
            raise ValueError(f"Unknown task: {task_id}")
        t = self._tasks[task_id]
        return {
            "id": t.id,
            "dependencies": list(t.dependencies),
            "resources": list(t.resources),
            "state": t.state,
            "block_reason": t.block_reason,
            "fail_reason": t.fail_reason,
            "cancel_reason": t.cancel_reason,
            "group": t.group,
        }

    def fanout_plan(self, tasks: Optional[Sequence[Any]] = None) -> Dict[str, Any]:
        """Method interface for fanout_plan using instance parameters."""
        if tasks is None:
            tasks = [
                Task(id=t.id, dependencies=list(t.dependencies), resources=list(t.resources))
                for t in self._tasks.values()
            ]
        return fanout_plan(tasks, slots=self.slots, resource_limits=self.resource_limits)


def fanout_plan(
    tasks: Sequence[Any],
    slots: int = 100,
    resource_limits: Optional[Dict[str, int]] = None,
    *,
    host_resources: Optional[Dict[str, int]] = None,
    current_host_resources: Optional[Dict[str, int]] = None,
    account_pool_limits: Optional[Dict[str, int]] = None,
    require_disjoint_paths: bool = False,
) -> Dict[str, Any]:
    """Evaluate whether 5x20 target can be declared or return reduced plan with blockers.

    Declares target 5x20 ONLY when:
    - Exactly 100 or more independent ready tasks are provided.
    - Global slots >= 100.
    - Resource limits permit 100 concurrent tasks.
    Labels itself strictly as a simulation and never claims real AGY worker census.
    """
    if host_resources is not None or current_host_resources is not None or account_pool_limits is not None or require_disjoint_paths:
        return useful_wave(
            tasks,
            host_resources=host_resources if host_resources is not None else current_host_resources,
            resource_limits=resource_limits,
            account_pool_limits=account_pool_limits,
            slots=slots,
            require_disjoint_paths=require_disjoint_paths,
        )

    if tasks is None or not isinstance(tasks, (list, tuple)):
        raise ValueError(f"tasks must be a sequence, got {type(tasks).__name__}")
    if type(slots) is not int or not 1 <= slots <= 100:
        raise ValueError(f"slots must be a strict int 1..100, got {slots!r}")

    limits: Dict[str, int] = {}
    if resource_limits is not None:
        if not isinstance(resource_limits, dict):
            raise ValueError(f"resource_limits must be a dict, got {type(resource_limits).__name__}")
        for k, v in resource_limits.items():
            _validate_conservative_resource(k, "resource name")
            if type(v) is not int or v <= 0:
                raise ValueError(f"resource limit for '{k}' must be a positive strict int, got {v!r}")
            limits[k] = v

    # Parse and validate tasks
    parsed_tasks: List[tuple[str, list[str], list[str]]] = []
    seen_ids: set[str] = set()
    for raw in tasks:
        tid, deps, res = _extract_and_validate_task(raw)
        if tid in seen_ids:
            raise ValueError(f"Duplicate task id: '{tid}'")
        seen_ids.add(tid)
        parsed_tasks.append((tid, deps, res))

    # Reuse the real scheduler validator to reject cycles and unknown dependencies.
    Capacity([{"id": tid, "dependencies": deps, "resources": res} for tid, deps, res in parsed_tasks],
             slots=slots, resource_limits=limits)

    blockers: List[str] = []

    # 1. Task count check
    independent_tasks = [task for task in parsed_tasks if not task[1]]
    if len(parsed_tasks) < 100:
        blockers.append(f"Task count ({len(parsed_tasks)}) is less than target 100 for 5x20 fanout")
    if len(independent_tasks) < 100:
        blockers.append(f"Independent ready task count ({len(independent_tasks)}) is less than target 100 for 5x20 fanout")

    # 2. Independent and ready check across first 100 tasks
    target_tasks = independent_tasks[:100]
    dependent_count = len(parsed_tasks) - len(independent_tasks)
    if dependent_count and len(independent_tasks) < 100:
        blockers.append(f"Tasks have dependencies ({dependent_count} tasks have dependencies); 5x20 requires 100 independent ready tasks")

    # 3. Slot constraint check
    if slots < 100:
        blockers.append(f"Global slots ({slots}) less than 100 required for 5x20 fanout")

    # 4. Resource limits check across first 100 tasks
    resource_demands: Dict[str, int] = {}
    for _, _, res in target_tasks:
        for r in res:
            resource_demands[r] = resource_demands.get(r, 0) + 1

    for r, demand in resource_demands.items():
        if r in limits and demand > limits[r]:
            blockers.append(
                f"Resource limit exceeded for '{r}': requires {demand} concurrent units, limit is {limits[r]}"
            )

    if not blockers:
        return {
            "target": "5x20",
            "declared": True,
            "groups": 5,
            "workers_per_group": 20,
            "total_tasks": 100,
            "slots": 100,
            "is_simulation": True,
            "claim_real_worker_census": False,
            "blockers": [],
            "description": "Simulation target 5x20 declared: 100 independent ready tasks fit within 100 slots and resource limits.",
        }

    # Calculate achievable concurrency for reduced plan
    achievable = min(slots, len(parsed_tasks))
    for r, limit in limits.items():
        # How many tasks need resource r?
        needed_indices = [i for i, (_, _, res) in enumerate(parsed_tasks) if r in res]
        if needed_indices:
            # If tasks need r, concurrency of those tasks is bounded by limit
            if limit < achievable and len(needed_indices) > limit:
                achievable = min(achievable, max(limit, len(parsed_tasks) - len(needed_indices) + limit))

    return {
        "target": "reduced",
        "declared": False,
        "achievable_concurrency": achievable,
        "is_simulation": True,
        "claim_real_worker_census": False,
        "blockers": blockers,
        "description": f"Reduced plan: target 5x20 blocked ({'; '.join(blockers)}).",
    }


# ---------------------------------------------------------------------------
# Useful work planner.  It is deliberately a plan only; Lane C owns actual
# native fanout, process/session leases, and census receipts.

def host_resources() -> Dict[str, int]:
    """Return the small local resource census safe for a planning snapshot."""
    import os
    return {"cpu": max(1, int(os.cpu_count() or 1))}


def _task_value(task, key, default=None):
    if isinstance(task, dict):
        return task.get(key, default)
    return getattr(task, key, default)


def _path_set(task):
    values = _task_value(task, "paths", _task_value(task, "owned_paths", []))
    if values is None:
        return set()
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, (list, tuple, set, frozenset)):
        raise ValueError("task paths must be a collection")
    result = set()
    for value in values:
        if not isinstance(value, str) or not value.strip() or "\0" in value:
            raise ValueError("task paths must be non-empty strings")
        result.add(value)
    return result


def _resource_list(task):
    values = _task_value(task, "resources", [])
    if values is None:
        return []
    if not isinstance(values, (list, tuple, set, frozenset)):
        raise ValueError("task resources must be a collection")
    return [_validate_conservative_resource(value, "task resource") for value in values]


def useful_wave(
    tasks: Sequence[Any],
    *,
    host_resources: Optional[Dict[str, int]] = None,
    resource_limits: Optional[Dict[str, int]] = None,
    account_pool_limits: Optional[Dict[str, int]] = None,
    slots: Optional[int] = None,
    max_workers: int = 100,
    require_disjoint_paths: bool = True,
    require_account_pool: bool = False,
) -> Dict[str, Any]:
    """Plan useful independent work under real local bounds.

    Tasks are selected greedily in their supplied order after validating DAG
    readiness, owned paths, resource limits, and account-pool concurrency.  A
    path overlap or unknown account pool is an explicit blocker.  The result
    contains no claim that workers were launched or observed.
    """
    if tasks is None or not isinstance(tasks, (list, tuple)):
        raise ValueError("tasks must be a sequence")
    if type(max_workers) is not int or max_workers < 1:
        raise ValueError("max_workers must be a positive integer")
    observed = dict(host_resources) if isinstance(host_resources, dict) else globals()["host_resources"]()
    for key, value in observed.items():
        if not isinstance(key, str) or type(value) is not int or value < 1:
            raise ValueError("host resource limits must be positive integers")
    limits = dict(resource_limits or {})
    # Host observations are hard bounds when a task advertises the same
    # resource.  Explicit resource_limits may tighten them further.
    for key, value in observed.items():
        if key not in {"cpu", "slots"} and key not in limits:
            limits[key] = value
    for key, value in limits.items():
        _validate_conservative_resource(key, "resource name")
        if type(value) is not int or value < 1:
            raise ValueError("resource limits must be positive integers")
    pools = dict(account_pool_limits or {})
    for key, value in pools.items():
        if not isinstance(key, str) or not key.strip() or type(value) is not int or value < 1:
            raise ValueError("account pool limits must map names to positive integers")
    if slots is None:
        slots = observed.get("slots", observed.get("cpu", max_workers))
    if type(slots) is not int or slots < 1:
        raise ValueError("slots must be a positive integer")
    slots = min(slots, max_workers)
    selected = []
    blockers = []
    seen = set()
    path_owner = {}
    resource_use = {}
    pool_use = {}
    for raw in tasks:
        task_id = _task_value(raw, "id")
        try:
            _validate_conservative_id(task_id, "task id")
        except ValueError:
            raise
        if task_id in seen:
            raise ValueError(f"Duplicate task id: '{task_id}'")
        seen.add(task_id)
        deps = _task_value(raw, "dependencies", _task_value(raw, "depends_on", [])) or []
        if not isinstance(deps, (list, tuple, set, frozenset)):
            raise ValueError("task dependencies must be a collection")
        if deps:
            blockers.append({"task_id": task_id, "reason": "dependency_not_ready"})
            continue
        state = _task_value(raw, "state", "queued")
        if state not in (None, "queued", "ready", "pending"):
            blockers.append({"task_id": task_id, "reason": "task_not_ready"})
            continue
        paths = _path_set(raw)
        if require_disjoint_paths:
            conflict = next((owner for path in paths for existing, owner in path_owner.items()
                             if path == existing or path.startswith(existing.rstrip("/") + "/")
                             or existing.startswith(path.rstrip("/") + "/")), None)
            if conflict is not None:
                blockers.append({"task_id": task_id, "reason": "path_overlap", "with_task": conflict})
                continue
        pool = _task_value(raw, "account_pool_id", _task_value(raw, "quota_scope_id"))
        if require_account_pool and not isinstance(pool, str):
            blockers.append({"task_id": task_id, "reason": "account_pool_unknown"})
            continue
        if isinstance(pool, str) and pool in pools and pool_use.get(pool, 0) + 1 > pools[pool]:
            blockers.append({"task_id": task_id, "reason": "account_pool_limit", "account_pool_id": pool})
            continue
        resources = _resource_list(raw)
        if len(selected) >= slots:
            blockers.append({"task_id": task_id, "reason": "slot_limit"})
            continue
        if any(resource in limits and resource_use.get(resource, 0) + 1 > limits[resource]
               for resource in resources):
            blockers.append({"task_id": task_id, "reason": "resource_limit"})
            continue
        selected.append(task_id)
        for path in paths:
            path_owner[path] = task_id
        for resource in resources:
            resource_use[resource] = resource_use.get(resource, 0) + 1
        if isinstance(pool, str):
            pool_use[pool] = pool_use.get(pool, 0) + 1
    groups = {index: [] for index in range(1, 6)}
    for task_id in selected:
        groups[_sha256_group(task_id)].append(task_id)
    declared = len(selected) >= min(100, slots)
    return {
        "target": "5x20" if declared and len(selected) >= 100 else "useful_wave",
        "declared": declared,
        "useful_tasks": selected,
        "total_tasks": len(selected),
        "groups": groups,
        "resource_use": resource_use,
        "account_pool_use": pool_use,
        "host_resources": observed,
        "slots": {"total": slots, "used": len(selected), "available": slots - len(selected)},
        "blockers": blockers,
        "is_simulation": True,
        "claim_real_worker_census": False,
        "execution_owner": "lane-c",
    }


useful_fanout_plan = useful_wave
plan_useful_capacity = useful_wave
capacity_plan = useful_wave
