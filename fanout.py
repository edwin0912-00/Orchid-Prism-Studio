"""Pure deterministic agy_batch-compatible fanout manifest planner for Orchid-1 P08.

This module provides pure offline manifest generation and dry-run validation
for Orchid-1 / Antigravity fanout execution.

Key invariants:
- Pure offline planning: zero subprocess, network, model, or provider execution.
- Strict input validation: canonical absolute workspace, strict bounds on lanes (1..5),
  workers_per_lane (1..20), timeout (positive int), and explicitly configured model.
- Strict task invariants: conservative unique IDs, prompts <= 16 KiB without control characters,
  nonempty disjoint relative owned_paths (no traversal, .git, or parent/child collisions),
  checks as argv arrays only (never shell strings, no shell interpreters/injection),
  and valid DAG dependencies (no unknown or cyclic dependencies).
- Strict ready_for_live criteria: ready_for_live is True ONLY when task count exactly
  equals requested_lanes * workers_per_lane, all tasks are independent, all have nonempty
  disjoint ownership, and no resource conflict is declared. Otherwise False with structured blockers.
- Deterministic manifest: stable sorting by task ID and deterministic key ordering.
- Dry-run validate_manifest with zero subprocess calls.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import posixpath
import re
import shlex
from typing import Any, Mapping, Sequence
import unicodedata
import time

MODEL_ENV = "PRISM_ANTIGRAVITY_MODEL"
DEFAULT_TIMEOUT_SECONDS = 900
DEFAULT_WORKERS_PER_LANE = 20
DEFAULT_MAX_ATTEMPTS = 3
MAX_PROMPT_BYTES = 16384  # 16 KiB

CONSERVATIVE_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
SHELL_INTERPRETERS = frozenset({
    "sh", "bash", "zsh", "dash", "ksh", "csh", "tcsh"
})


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


def _validate_workspace_path(workspace: Any) -> Path:
    """Validate canonical absolute existing directory without symlinks or non-canonical segments."""
    if not isinstance(workspace, (str, Path)):
        raise ValueError(f"workspace must be a str or Path, got {type(workspace).__name__}")
    if isinstance(workspace, str):
        if not workspace.strip():
            raise ValueError("workspace cannot be empty or whitespace")
        if "\0" in workspace:
            raise ValueError("workspace path cannot contain NUL")
        if workspace != "/" and (workspace.endswith("/") or workspace.endswith("\\")):
            raise ValueError(f"workspace path must be canonical without trailing slash: {workspace!r}")
        if os.path.normpath(workspace) != workspace:
            raise ValueError(f"workspace path is not normalized: {workspace!r}")

    ws = Path(workspace)
    if not ws.is_absolute():
        raise ValueError(f"workspace path must be absolute: {workspace!r}")
    if not ws.exists():
        raise ValueError(f"workspace directory does not exist: {workspace!r}")
    if not ws.is_dir():
        raise ValueError(f"workspace must be a directory: {workspace!r}")
    if ws.is_symlink():
        raise ValueError(f"workspace cannot be a symlink: {workspace!r}")

    try:
        resolved = ws.resolve()
    except Exception as e:
        raise ValueError(f"failed to resolve workspace path: {e}") from e

    if resolved != ws:
        raise ValueError(f"workspace path is not canonical: {workspace!r} resolves to {resolved!r}")
    if os.path.realpath(str(ws)) != str(ws):
        raise ValueError(f"workspace path is not canonical: {workspace!r}")

    return ws


def _validate_prompt(prompt: Any, task_id: str) -> str:
    """Validate non-empty plain text prompt <= 16 KiB without NUL or control characters."""
    if not isinstance(prompt, str):
        raise ValueError(f"Task '{task_id}' prompt must be a string, got {type(prompt).__name__}")
    if not prompt.strip():
        raise ValueError(f"Task '{task_id}' prompt cannot be empty or whitespace")
    encoded = prompt.encode("utf-8")
    if len(encoded) > MAX_PROMPT_BYTES:
        raise ValueError(
            f"Task '{task_id}' prompt exceeds 16 KiB limit: {len(encoded)} bytes > {MAX_PROMPT_BYTES} bytes"
        )
    if "\0" in prompt:
        raise ValueError(f"Task '{task_id}' prompt contains NUL byte")
    for ch in prompt:
        if unicodedata.category(ch) == "Cc" and ch not in ("\n", "\r", "\t"):
            raise ValueError(f"Task '{task_id}' prompt contains forbidden control character: {ord(ch):#x}")
    return prompt


def _validate_owned_paths(owned_paths: Any, task_id: str) -> list[str]:
    """Validate non-empty relative paths without traversal, .git, or duplicate components."""
    if not isinstance(owned_paths, list):
        raise ValueError(f"Task '{task_id}' owned_paths must be a list, got {type(owned_paths).__name__}")
    if not owned_paths:
        raise ValueError(f"Task '{task_id}' owned_paths cannot be empty")

    norm_paths: list[str] = []
    seen = set()
    for p in owned_paths:
        if not isinstance(p, str) or not p.strip():
            raise ValueError(f"Task '{task_id}' owned_path must be a non-empty string, got {p!r}")
        if "\0" in p:
            raise ValueError(f"Task '{task_id}' owned_path cannot contain NUL byte: {p!r}")
        if "\n" in p or "\r" in p:
            raise ValueError(f"Task '{task_id}' owned_path cannot contain newline characters: {p!r}")
        if (
            os.path.isabs(p)
            or p.startswith("/")
            or p.startswith("\\")
            or re.match(r"^[a-zA-Z]:", p)
        ):
            raise ValueError(f"Task '{task_id}' owned_path must be relative: {p!r}")

        norm = posixpath.normpath(p.replace("\\", "/"))
        parts = [part for part in norm.split("/") if part]
        if not parts or any(part in ("..", ".") for part in parts) or norm.startswith("../") or norm == "..":
            raise ValueError(f"Task '{task_id}' unsafe directory traversal in path: {p!r}")
        if any(part == ".git" for part in parts) or norm == ".git" or norm.startswith(".git/"):
            raise ValueError(f"Task '{task_id}' path cannot access .git: {p!r}")

        raw_parts = [part for part in p.replace("\\", "/").split("/") if part]
        if any(part in ("..", ".", ".git") for part in raw_parts):
            raise ValueError(f"Task '{task_id}' path contains forbidden traversal or .git component: {p!r}")

        if norm in seen:
            raise ValueError(f"Task '{task_id}' duplicate owned path: {norm!r}")
        seen.add(norm)
        norm_paths.append(norm)

    return norm_paths


def _validate_checks(checks: Any, task_id: str) -> list[list[str]]:
    """Validate checks as argv arrays (list of lists of strings) only, never shell strings."""
    if checks is None:
        return []
    if isinstance(checks, str):
        raise ValueError(
            f"Task '{task_id}' checks must be a list of argv arrays, never a shell string: {checks!r}"
        )
    if not isinstance(checks, list):
        raise ValueError(
            f"Task '{task_id}' checks must be a list of argv arrays, got {type(checks).__name__}"
        )

    validated_checks: list[list[str]] = []
    for idx, cmd in enumerate(checks):
        if isinstance(cmd, str):
            raise ValueError(
                f"Task '{task_id}' check [{idx}] must be an argv array (list of strings), not a shell string: {cmd!r}"
            )
        if not isinstance(cmd, list) or not cmd:
            raise ValueError(
                f"Task '{task_id}' check [{idx}] must be a non-empty list of string argv elements"
            )

        cmd_argv: list[str] = []
        for a_idx, arg in enumerate(cmd):
            if not isinstance(arg, str) or not arg.strip():
                raise ValueError(
                    f"Task '{task_id}' check [{idx}] argv [{a_idx}] must be a non-empty string"
                )
            if "\0" in arg:
                raise ValueError(
                    f"Task '{task_id}' check [{idx}] argv [{a_idx}] contains NUL byte"
                )
            if "\n" in arg or "\r" in arg:
                raise ValueError(
                    f"Task '{task_id}' check [{idx}] argv [{a_idx}] contains newline"
                )
            cmd_argv.append(arg)

        # Check executable (argv[0])
        exe_raw = cmd_argv[0]
        if exe_raw.startswith("-"):
            raise ValueError(
                f"Task '{task_id}' check [{idx}] executable cannot start with '-': {exe_raw!r}"
            )

        exe_base = posixpath.basename(exe_raw.replace("\\", "/"))
        if exe_base in SHELL_INTERPRETERS:
            raise ValueError(
                f"Task '{task_id}' check [{idx}] invokes shell interpreter directly ({exe_base}); "
                f"checks must be direct argv arrays without shell wrappers"
            )

        if "-c" in cmd_argv:
            raise ValueError(
                f"Task '{task_id}' check [{idx}] contains forbidden '-c' shell evaluation flag"
            )

        # Reject unquoted shell metacharacters that indicate shell command injection
        for arg in cmd_argv:
            if any(op in arg for op in (";", "&&", "||", "|", "`", "$(")):
                raise ValueError(
                    f"Task '{task_id}' check [{idx}] contains shell injection characters: {arg!r}"
                )

        validated_checks.append(cmd_argv)

    return validated_checks


def _validate_depends_on(depends_on: Any, task_id: str, all_task_ids: set[str]) -> list[str]:
    """Validate dependencies: conservative IDs, existing in tasks, no self-dependency or duplicates."""
    if depends_on is None:
        return []
    if not isinstance(depends_on, list):
        raise ValueError(f"Task '{task_id}' depends_on must be a list, got {type(depends_on).__name__}")

    seen = set()
    validated_deps: list[str] = []
    for dep in depends_on:
        _validate_conservative_id(dep, f"Task '{task_id}' dependency ID")
        if dep == task_id:
            raise ValueError(f"Task '{task_id}' cannot depend on itself")
        if dep not in all_task_ids:
            raise ValueError(f"Task '{task_id}' depends on unknown task ID: {dep!r}")
        if dep in seen:
            raise ValueError(f"Task '{task_id}' duplicate dependency: {dep!r}")
        seen.add(dep)
        validated_deps.append(dep)

    return validated_deps


def _detect_cycles(tasks: Sequence[Mapping[str, Any]]) -> None:
    """Detect cycles in task dependencies graph via DFS 3-color cycle detection."""
    graph: dict[str, list[str]] = {t["id"]: list(t.get("depends_on", [])) for t in tasks}
    # 0 = unvisited, 1 = visiting, 2 = visited
    color: dict[str, int] = {tid: 0 for tid in graph}

    def dfs(u: str, path: list[str]) -> None:
        color[u] = 1
        path.append(u)
        for v in graph.get(u, []):
            if color[v] == 1:
                cycle = path[path.index(v):] + [v]
                raise ValueError(f"cyclic dependency detected: {' -> '.join(cycle)}")
            if color[v] == 0:
                dfs(v, path)
        path.pop()
        color[u] = 2

    for tid in sorted(graph.keys()):
        if color[tid] == 0:
            dfs(tid, [])


def build_fanout_manifest(
    workspace: str | Path,
    tasks: Sequence[Mapping[str, Any]],
    requested_lanes: int,
    workers_per_lane: int = DEFAULT_WORKERS_PER_LANE,
    model: str | None = None,
    max_parallel: int | None = None,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Plan a pure deterministic agy_batch-compatible fanout manifest.

    Validates:
    - workspace: canonical absolute existing directory without symlinks.
    - requested_lanes: strict int in range 1..5.
    - workers_per_lane: strict int in range 1..20.
    - model: explicit argument or configured through PRISM_ANTIGRAVITY_MODEL.
    - timeout_seconds: positive strict int.
    - max_parallel: strict int in range 1..requested_lanes, defaults to requested_lanes.
    - tasks: conservative unique IDs, prompts <= 16 KiB, nonempty disjoint owned_paths,
      checks as argv arrays only (never shell strings), depends_on IDs.
    - Rejects duplicate owned paths and parent/child collisions across all tasks, .git segments,
      traversal, nonrelative paths, malformed/malicious prompts and argv, unknown/cyclic dependencies.

    Returns:
    JSON-compatible manifest dict shaped around workspace, tasks, max_parallel,
    max_attempts:3, timeout_seconds, model, requested, simulation:true, live_census_claim:false,
    ready_for_live, blockers, and launch_instructions.
    """
    # 1. Validate workspace
    ws = _validate_workspace_path(workspace)

    # 2. Validate requested_lanes
    if type(requested_lanes) is not int or isinstance(requested_lanes, bool):
        raise ValueError(f"requested_lanes must be a strict int, got {type(requested_lanes).__name__}")
    if not 1 <= requested_lanes <= 5:
        raise ValueError(f"requested_lanes must be in range 1..5, got {requested_lanes}")

    # 3. Validate workers_per_lane
    if type(workers_per_lane) is not int or isinstance(workers_per_lane, bool):
        raise ValueError(f"workers_per_lane must be a strict int, got {type(workers_per_lane).__name__}")
    if not 1 <= workers_per_lane <= 20:
        raise ValueError(f"workers_per_lane must be in range 1..20, got {workers_per_lane}")

    # 4. Validate model
    if model is None:
        model = os.environ.get(MODEL_ENV, "").strip()
    if (not isinstance(model, str) or not model.strip() or "\0" in model
            or "\n" in model or "\r" in model):
        raise ValueError(f"model must be explicitly configured (argument or {MODEL_ENV})")
    model = model.strip()

    # 5. Validate timeout_seconds
    if type(timeout_seconds) is not int or isinstance(timeout_seconds, bool) or timeout_seconds <= 0:
        raise ValueError(f"timeout_seconds must be a positive strict int, got {timeout_seconds!r}")

    # 6. Validate max_parallel
    if max_parallel is None:
        effective_max_parallel = requested_lanes
    else:
        if type(max_parallel) is not int or isinstance(max_parallel, bool):
            raise ValueError(f"max_parallel must be a strict int, got {type(max_parallel).__name__}")
        if not 1 <= max_parallel <= requested_lanes:
            raise ValueError(f"max_parallel must be in range 1..{requested_lanes}, got {max_parallel}")
        effective_max_parallel = max_parallel

    # 7. Validate tasks sequence
    if not isinstance(tasks, (list, tuple)):
        raise ValueError(f"tasks must be a list or tuple, got {type(tasks).__name__}")

    all_task_ids: set[str] = set()
    raw_tasks: list[dict[str, Any]] = []
    for idx, raw in enumerate(tasks):
        if not isinstance(raw, (dict, Mapping)):
            raise ValueError(f"Task [{idx}] must be a dict/Mapping, got {type(raw).__name__}")
        if "id" not in raw:
            raise ValueError(f"Task [{idx}] missing required 'id'")
        tid = _validate_conservative_id(raw["id"], f"Task [{idx}] id")
        if tid in all_task_ids:
            raise ValueError(f"Duplicate task id detected: {tid!r}")
        all_task_ids.add(tid)
        raw_tasks.append(dict(raw))

    # Parse and validate individual tasks
    parsed_tasks: list[dict[str, Any]] = []
    for t in raw_tasks:
        tid = t["id"]
        if "prompt" not in t:
            raise ValueError(f"Task '{tid}' missing required 'prompt'")
        prompt = _validate_prompt(t["prompt"], tid)

        if "owned_paths" not in t:
            raise ValueError(f"Task '{tid}' missing required 'owned_paths'")
        owned_paths = _validate_owned_paths(t["owned_paths"], tid)

        checks = _validate_checks(t.get("checks"), tid)
        deps = _validate_depends_on(t.get("depends_on"), tid, all_task_ids)

        parsed_task: dict[str, Any] = {
            "id": tid,
            "prompt": prompt,
            "owned_paths": owned_paths,
            "checks": checks,
            "depends_on": deps,
        }
        # Retain resource fields if present
        for optional_key in ("resources", "resource_conflict", "resource_conflicts", "conflict"):
            if optional_key in t:
                parsed_task[optional_key] = t[optional_key]

        parsed_tasks.append(parsed_task)

    # 8. Check DAG cycles
    _detect_cycles(parsed_tasks)

    # 9. Check disjoint ownership and parent/child collisions across all tasks
    claimed_paths: list[tuple[str, str]] = []  # (task_id, norm_path)
    for t in parsed_tasks:
        tid = t["id"]
        for np in t["owned_paths"]:
            for other_tid, other_np in claimed_paths:
                if np == other_np:
                    raise ValueError(
                        f"overlapping path ownership: {np!r} claimed by task '{other_tid}' and '{tid}'"
                    )
                if np.startswith(other_np + "/"):
                    raise ValueError(
                        f"overlapping parent/child ownership: {np!r} (task '{tid}') is inside {other_np!r} (task '{other_tid}')"
                    )
                if other_np.startswith(np + "/"):
                    raise ValueError(
                        f"overlapping parent/child ownership: {other_np!r} (task '{other_tid}') is inside {np!r} (task '{tid}')"
                    )
            claimed_paths.append((tid, np))

    # 10. Check ready_for_live criteria & build structured blockers
    blockers: list[str] = []
    target_workers = requested_lanes * workers_per_lane

    # Task count check
    if len(parsed_tasks) != target_workers:
        blockers.append(
            f"Task count ({len(parsed_tasks)}) does not equal target {target_workers} "
            f"({requested_lanes} lanes x {workers_per_lane} workers) for fanout"
        )

    # Independence check
    dependent_tasks = [t["id"] for t in parsed_tasks if t.get("depends_on")]
    if dependent_tasks:
        blockers.append(
            f"Tasks have dependencies ({len(dependent_tasks)} task(s) depend on others: "
            f"{', '.join(dependent_tasks[:5])}{'...' if len(dependent_tasks) > 5 else ''}); "
            f"live fanout requires all tasks to be independent"
        )

    # Resource conflict declaration check
    conflicted_tasks = []
    for t in parsed_tasks:
        if t.get("resource_conflict") or t.get("conflict") or t.get("resource_conflicts"):
            conflicted_tasks.append(t["id"])
    if conflicted_tasks:
        blockers.append(
            f"Tasks declare resource conflicts ({len(conflicted_tasks)} task(s): "
            f"{', '.join(conflicted_tasks[:5])}{'...' if len(conflicted_tasks) > 5 else ''}); "
            f"live fanout requires zero declared resource conflicts"
        )

    ready_for_live = (len(blockers) == 0)

    # 11. Deterministic task ordering
    parsed_tasks.sort(key=lambda x: x["id"])

    # 12. Build manifest task records with deterministic keys
    manifest_tasks: list[dict[str, Any]] = []
    for idx, t in enumerate(parsed_tasks):
        lane = (idx % requested_lanes) + 1
        task_record: dict[str, Any] = {
            "id": t["id"],
            "prompt": t["prompt"],
            "owned_paths": sorted(t["owned_paths"]),
            "checks": t["checks"],
            "depends_on": sorted(t["depends_on"]),
            "lane": lane,
            "model": model,
            "timeout_seconds": timeout_seconds,
            "max_attempts": DEFAULT_MAX_ATTEMPTS,
        }
        if "resources" in t:
            if isinstance(t["resources"], list):
                task_record["resources"] = sorted(str(r) for r in t["resources"])
            else:
                task_record["resources"] = t["resources"]
        if "resource_conflict" in t:
            task_record["resource_conflict"] = t["resource_conflict"]
        if "resource_conflicts" in t:
            task_record["resource_conflicts"] = t["resource_conflicts"]
        manifest_tasks.append(task_record)

    # 13. Build textual launch instructions (never executed)
    launch_instructions = [
        f"# Fanout batch launch commands for {requested_lanes} lanes x {workers_per_lane} workers",
        f"# Workspace: {shlex.quote(str(ws))}",
        f"# Model: {model}",
        f"# Target workers: {target_workers}, Ready for live: {ready_for_live}",
        "# Validate manifest with the current Python environment before dispatch.",
        "# Live batch execution requires separate explicit operator authorization:",
        f"agy_batch create --manifest {shlex.quote('manifest.json')} # workspace {shlex.quote(str(ws))}, max parallel {effective_max_parallel}",
        "# Then use agy_batch advance, check and accept with exact review fingerprints.",
    ]

    return {
        "workspace": str(ws),
        "tasks": manifest_tasks,
        "max_parallel": effective_max_parallel,
        "max_attempts": DEFAULT_MAX_ATTEMPTS,
        "timeout_seconds": timeout_seconds,
        "model": model,
        "requested": {
            "lanes": requested_lanes,
            "workers_per_lane": workers_per_lane,
            "target_workers": target_workers,
        },
        "simulation": True,
        "live_census_claim": False,
        "ready_for_live": ready_for_live,
        "blockers": blockers,
        "launch_instructions": launch_instructions,
    }


def validate_manifest(manifest: Any) -> bool:
    """Perform dry-run validation on a fanout manifest without subprocess execution.

    Validates schema structure, canonical absolute workspace, bounds,
    task invariants (disjoint paths, valid IDs, prompt bounds, argv arrays),
    dependency DAG, and consistency of ready_for_live criteria.

    Returns True if valid; raises ValueError on validation failure.
    """
    if isinstance(manifest, (str, Path)):
        if isinstance(manifest, str) and manifest.strip().startswith("{"):
            try:
                manifest_dict = json.loads(manifest)
            except json.JSONDecodeError as e:
                raise ValueError(f"manifest JSON decode error: {e}") from e
        else:
            p = Path(manifest)
            if p.is_symlink():
                raise ValueError(f"manifest file cannot be a symlink: {manifest!r}")
            if not p.is_file():
                raise ValueError(f"manifest file does not exist: {manifest!r}")
            try:
                manifest_dict = json.loads(p.read_text(encoding="utf-8"))
            except json.JSONDecodeError as e:
                raise ValueError(f"manifest file contains invalid JSON: {e}") from e
    elif isinstance(manifest, dict):
        manifest_dict = manifest
    else:
        raise ValueError(f"manifest must be a dict, JSON string, or Path, got {type(manifest).__name__}")

    # Validate required top-level keys
    required_keys = {
        "workspace",
        "tasks",
        "max_parallel",
        "max_attempts",
        "timeout_seconds",
        "model",
        "requested",
        "simulation",
        "live_census_claim",
        "ready_for_live",
        "blockers",
        "launch_instructions",
    }
    missing_keys = required_keys - set(manifest_dict.keys())
    if missing_keys:
        raise ValueError(f"manifest missing required keys: {sorted(missing_keys)}")

    # Check fixed values
    if manifest_dict["simulation"] is not True:
        raise ValueError(f"manifest simulation must be True, got {manifest_dict['simulation']!r}")
    if manifest_dict["live_census_claim"] is not False:
        raise ValueError(f"manifest live_census_claim must be False, got {manifest_dict['live_census_claim']!r}")
    if manifest_dict["max_attempts"] != DEFAULT_MAX_ATTEMPTS:
        raise ValueError(f"manifest max_attempts must be 3, got {manifest_dict['max_attempts']!r}")
    model = manifest_dict["model"]
    if (not isinstance(model, str) or not model.strip() or "\0" in model
            or "\n" in model or "\r" in model):
        raise ValueError("manifest model must be an explicit, safe model identifier")

    # Validate workspace
    ws = _validate_workspace_path(manifest_dict["workspace"])
    if str(ws) != manifest_dict["workspace"]:
        raise ValueError(f"manifest workspace is not canonical: {manifest_dict['workspace']!r}")

    # Validate requested dict
    req = manifest_dict["requested"]
    if not isinstance(req, dict) or set(req.keys()) != {"lanes", "workers_per_lane", "target_workers"}:
        raise ValueError("manifest requested must contain exactly 'lanes', 'workers_per_lane', 'target_workers'")
    lanes = req["lanes"]
    workers_per_lane = req["workers_per_lane"]
    target_workers = req["target_workers"]
    if type(lanes) is not int or not 1 <= lanes <= 5:
        raise ValueError(f"requested lanes must be strict int 1..5, got {lanes!r}")
    if type(workers_per_lane) is not int or not 1 <= workers_per_lane <= 20:
        raise ValueError(f"requested workers_per_lane must be strict int 1..20, got {workers_per_lane!r}")
    if target_workers != lanes * workers_per_lane:
        raise ValueError(f"target_workers ({target_workers}) must equal lanes * workers_per_lane ({lanes * workers_per_lane})")

    # Validate max_parallel and timeout_seconds
    mp = manifest_dict["max_parallel"]
    if type(mp) is not int or not 1 <= mp <= lanes:
        raise ValueError(f"max_parallel must be strict int 1..{lanes}, got {mp!r}")
    tout = manifest_dict["timeout_seconds"]
    if type(tout) is not int or tout <= 0:
        raise ValueError(f"timeout_seconds must be positive strict int, got {tout!r}")

    # Validate tasks
    raw_tasks = manifest_dict["tasks"]
    if not isinstance(raw_tasks, list):
        raise ValueError(f"manifest tasks must be a list, got {type(raw_tasks).__name__}")

    all_task_ids: set[str] = set()
    claimed_paths: list[tuple[str, str]] = []
    task_order = []

    for idx, t in enumerate(raw_tasks):
        if not isinstance(t, dict):
            raise ValueError(f"Task [{idx}] must be a dict")
        tid = _validate_conservative_id(t.get("id"), f"Task [{idx}] id")
        if tid in all_task_ids:
            raise ValueError(f"Duplicate task id in manifest: {tid!r}")
        all_task_ids.add(tid)
        task_order.append(tid)

        if t.get("model") != model:
            raise ValueError(f"Task [{idx}] model does not match the manifest model")

        _validate_prompt(t.get("prompt"), tid)
        norm_paths = _validate_owned_paths(t.get("owned_paths"), tid)
        _validate_checks(t.get("checks"), tid)

        # Check disjoint ownership
        for np in norm_paths:
            for other_tid, other_np in claimed_paths:
                if np == other_np:
                    raise ValueError(f"overlapping path ownership in manifest: {np!r} in '{other_tid}' and '{tid}'")
                if np.startswith(other_np + "/"):
                    raise ValueError(f"overlapping parent/child ownership in manifest: {np!r} ('{tid}') inside {other_np!r} ('{other_tid}')")
                if other_np.startswith(np + "/"):
                    raise ValueError(f"overlapping parent/child ownership in manifest: {other_np!r} ('{other_tid}') inside {np!r} ('{tid}')")
            claimed_paths.append((tid, np))

    # Validate deterministic ordering
    if task_order != sorted(task_order):
        raise ValueError("manifest tasks are not deterministically sorted by id")

    # Validate dependencies and DAG
    for t in raw_tasks:
        tid = t["id"]
        _validate_depends_on(t.get("depends_on"), tid, all_task_ids)
    _detect_cycles(raw_tasks)

    # Validate ready_for_live criteria consistency
    ready = manifest_dict["ready_for_live"]
    if type(ready) is not bool:
        raise ValueError(f"ready_for_live must be a bool, got {type(ready).__name__}")

    blockers = manifest_dict["blockers"]
    if not isinstance(blockers, list) or not all(isinstance(b, str) and b.strip() for b in blockers):
        raise ValueError("blockers must be a list of non-empty strings")

    has_dependencies = any(t.get("depends_on") for t in raw_tasks)
    has_conflicts = any(t.get("resource_conflict") or t.get("conflict") or t.get("resource_conflicts") for t in raw_tasks)
    count_mismatch = (len(raw_tasks) != target_workers)

    if ready:
        if count_mismatch:
            raise ValueError(f"manifest claims ready_for_live=True but task count ({len(raw_tasks)}) != target ({target_workers})")
        if has_dependencies:
            raise ValueError("manifest claims ready_for_live=True but tasks contain dependencies")
        if has_conflicts:
            raise ValueError("manifest claims ready_for_live=True but tasks contain declared resource conflicts")
        if blockers:
            raise ValueError("manifest claims ready_for_live=True but blockers list is not empty")
    else:
        if not blockers:
            raise ValueError("manifest claims ready_for_live=False but blockers list is empty")

    # Validate launch_instructions
    instructions = manifest_dict["launch_instructions"]
    if not isinstance(instructions, list) or not instructions:
        raise ValueError("launch_instructions must be a non-empty list of command strings")
    for inst in instructions:
        if not isinstance(inst, str) or not inst.strip():
            raise ValueError(f"invalid launch instruction: {inst!r}")

    return True


def _receipt_evidence_kind(row: Mapping[str, Any]) -> str:
    """Classify only explicit evidence provenance; IDs alone prove nothing."""
    provenance = row.get("evidence_provenance", row.get("provenance"))
    if isinstance(provenance, Mapping):
        kind = provenance.get("kind") or provenance.get("source") or provenance.get("type")
        verified = provenance.get("verified") is True or provenance.get("real") is True
    else:
        kind = provenance
        verified = True
    value = str(kind or "").casefold()
    if verified and value in {"native", "native_bridge", "bridge", "agy", "antigravity"}:
        return "native"
    if value in {"fixture", "simulated", "synthetic", "test"}:
        return "fixture"
    return "unverified"


def fanout_census(receipts: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Summarize observed receipts without treating IDs or task count as proof."""
    rows = [dict(row) for row in receipts if isinstance(row, Mapping)]
    direct = sum(1 for row in rows if row.get("parent_id") in (None, ""))
    descendants = sum(1 for row in rows if row.get("parent_id") not in (None, ""))
    terminal = sum(1 for row in rows if str(row.get("state") or row.get("status") or "").lower() in {
        "completed", "success", "awaiting_review", "failed", "cancelled", "canceled"
    })
    ids = [row.get("native_id") or row.get("run_id") or row.get("session_id") for row in rows]
    known_ids = {value for value in ids if isinstance(value, str) and value}
    orphaned = [row for row, value in zip(rows, ids) if not value or (row.get("parent_id") and row.get("parent_id") not in known_ids)]
    evidence = [_receipt_evidence_kind(row) for row in rows]
    evidence_kind = "unverified" if not evidence else evidence[0] if len(set(evidence)) == 1 else "mixed"
    return {
        "observed": len(rows),
        "direct": direct,
        "descendants": descendants,
        "terminal": terminal,
        "orphaned": len(orphaned),
        "native_ids": sorted(known_ids),
        "evidence_provenance": evidence_kind,
        "real_or_simulated": "real" if evidence_kind == "native" else evidence_kind,
    }


def execute_fanout(
    manifest: Mapping[str, Any],
    launch: Any,
    *,
    observe: Any | None = None,
    result: Any | None = None,
    max_parallel: int | None = None,
    poll_interval_seconds: float = 0.05,
    deadline_seconds: float | None = None,
) -> dict[str, Any]:
    """Run a bounded useful wave through an injected native launcher.

    ``launch(task)`` must return an exact native receipt.  The declarative
    manifests produced by :func:`build_fanout_manifest` remain simulation
    records and are rejected here unless a caller explicitly marks a copy as
    live, keeping the two evidence classes separate.
    """
    if not isinstance(manifest, Mapping):
        raise ValueError("manifest must be an object")
    validation_manifest = dict(manifest)
    # Reuse the strict structural validator while keeping the live evidence
    # marker separate from the declarative manifest's fixed simulation fields.
    validation_manifest["simulation"] = True
    validation_manifest["live_census_claim"] = False
    validate_manifest(validation_manifest)
    if manifest.get("simulation") is True:
        raise ValueError("declarative simulation manifest cannot be executed as native fanout")
    if len(manifest["tasks"]) != manifest["requested"]["target_workers"]:
        raise ValueError("fanout execution requires the complete requested task set")
    if any(task.get("resource_conflict") or task.get("conflict") or task.get("resource_conflicts")
           for task in manifest["tasks"]):
        raise ValueError("fanout execution rejects declared resource conflicts")
    if not callable(launch):
        raise TypeError("launch must be callable")
    if type(poll_interval_seconds) not in (int, float) or poll_interval_seconds < 0:
        raise ValueError("poll_interval_seconds must be non-negative")
    if deadline_seconds is not None and (type(deadline_seconds) not in (int, float) or deadline_seconds <= 0):
        raise ValueError("deadline_seconds must be positive")
    tasks = list(manifest["tasks"])
    limit = max_parallel if max_parallel is not None else manifest["max_parallel"]
    if type(limit) is not int or not 1 <= limit <= manifest["max_parallel"]:
        raise ValueError("max_parallel exceeds the admitted manifest capacity")
    by_id = {task["id"]: task for task in tasks}
    pending = dict(by_id)
    active: dict[str, dict[str, Any]] = {}
    completed: dict[str, dict[str, Any]] = {}
    receipts: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    started_at = time.time()
    deadline = time.monotonic() + (deadline_seconds if deadline_seconds is not None
                                   else max(float(manifest["timeout_seconds"]), 1.0) * max(len(tasks), 1))
    success_states = {"completed", "success", "succeeded", "accepted", "finished"}
    failure_states = {"failed", "error", "rejected", "cancelled", "canceled", "timed_out", "timeout"}

    def state(row: Mapping[str, Any]) -> str:
        return str(row.get("state") or row.get("status") or "").casefold()

    def native_id(row: Mapping[str, Any]) -> Any:
        return row.get("native_id") or row.get("run_id") or row.get("session_id")

    def merge(row: dict[str, Any], update: Any, task_id: str) -> None:
        if isinstance(update, Mapping):
            for key in ("native_id", "run_id", "session_id"):
                if key in update and key in row and row[key] not in (None, update[key]):
                    raise ValueError(f"native identity changed for task {task_id!r}")
            row.update(dict(update))
            row["task_id"] = task_id

    def finish(task_id: str, row: dict[str, Any], *, error: str | None = None) -> None:
        completed[task_id] = row
        if error:
            errors.append({"task_id": task_id, "error": error, "state": state(row)})
        active.pop(task_id, None)

    while pending or active:
        progress = False
        # A failed dependency blocks downstream work without launching it.
        for task_id, task in list(pending.items()):
            deps = task.get("depends_on", ())
            failed = [dep for dep in deps if dep in completed and state(completed[dep]) not in success_states]
            if failed:
                row = {"task_id": task_id, "state": "blocked", "status": "blocked",
                       "depends_on": list(deps), "error": "dependency_failed", "evidence_provenance": "unverified"}
                del pending[task_id]
                finish(task_id, row, error="dependency_failed")
                progress = True

        # Fill available capacity only with terminal-success dependencies.
        ready = [task for task in pending.values()
                 if all(dep in completed and state(completed[dep]) in success_states for dep in task.get("depends_on", ()))]
        for task in sorted(ready, key=lambda item: item["id"]):
            if len(active) >= limit:
                break
            task_id = task["id"]
            try:
                launched = launch(task)
                if not isinstance(launched, Mapping):
                    raise ValueError("launcher returned no receipt")
                row = dict(launched)
                row["task_id"] = task_id
                if not native_id(row):
                    raise ValueError("launcher returned no native identity")
                receipts.append(row)
                del pending[task_id]
                active[task_id] = {"task": task, "row": row, "started": time.monotonic(), "last_poll": -1.0,
                                   "result_called": False}
                progress = True
            except TimeoutError:
                row = {"task_id": task_id, "state": "timed_out", "status": "timed_out",
                       "error": "launch_timeout", "evidence_provenance": "unverified"}
                del pending[task_id]
                finish(task_id, row, error="launch_timeout")
                progress = True
            except Exception as error:
                row = {"task_id": task_id, "state": "failed", "status": "failed",
                       "error": str(error)[:400], "evidence_provenance": "unverified"}
                del pending[task_id]
                finish(task_id, row, error=str(error)[:400])
                progress = True

        now = time.monotonic()
        for task_id, item in list(active.items()):
            task = item["task"]
            row = item["row"]
            task_deadline = min(deadline, item["started"] + float(task.get("timeout_seconds", manifest["timeout_seconds"])))
            if now >= task_deadline:
                row.update({"state": "timed_out", "status": "timed_out", "error": "deadline_exceeded"})
                finish(task_id, row, error="deadline_exceeded")
                progress = True
                continue
            if state(row) in success_states:
                if callable(result) and not item["result_called"]:
                    item["result_called"] = True
                    try:
                        merge(row, result(dict(row)), task_id)
                    except Exception as error:
                        row.update({"state": "failed", "status": "failed", "error": str(error)[:400]})
                if state(row) in failure_states:
                    finish(task_id, row, error=str(row.get("error") or state(row)))
                else:
                    finish(task_id, row)
                progress = True
                continue
            if state(row) in failure_states:
                finish(task_id, row, error=str(row.get("error") or state(row)))
                progress = True
                continue
            if callable(observe) and (item["last_poll"] < 0 or now - item["last_poll"] >= float(poll_interval_seconds)):
                item["last_poll"] = now
                try:
                    before = state(row)
                    merge(row, observe(dict(row)), task_id)
                    progress = progress or state(row) != before
                except TimeoutError:
                    row.update({"state": "timed_out", "status": "timed_out", "error": "observer_timeout"})
                    finish(task_id, row, error="observer_timeout")
                except Exception as error:
                    row.update({"state": "failed", "status": "failed", "error": str(error)[:400]})
                    finish(task_id, row, error=str(error)[:400])
            elif not callable(observe) and callable(result) and (item["last_poll"] < 0 or now - item["last_poll"] >= float(poll_interval_seconds)):
                item["last_poll"] = now
                try:
                    before = state(row)
                    merge(row, result(dict(row)), task_id)
                    progress = progress or state(row) != before
                except TimeoutError:
                    row.update({"state": "timed_out", "status": "timed_out", "error": "result_timeout"})
                    finish(task_id, row, error="result_timeout")
                except Exception as error:
                    row.update({"state": "failed", "status": "failed", "error": str(error)[:400]})
                    finish(task_id, row, error=str(error)[:400])

        if pending and not active and not progress:
            for task_id, task in list(pending.items()):
                row = {"task_id": task_id, "state": "blocked", "status": "blocked",
                       "depends_on": list(task.get("depends_on", ())), "error": "dag_no_progress",
                       "evidence_provenance": "unverified"}
                del pending[task_id]
                finish(task_id, row, error="dag_no_progress")
        if (pending or active) and not progress:
            remaining = max(0.0, deadline - time.monotonic())
            if remaining <= 0:
                continue
            time.sleep(min(float(poll_interval_seconds) or 0.01, remaining, 60.0))
    census = fanout_census(receipts)
    return {
        "receipts": receipts,
        "census": census,
        "task_states": {task_id: state(row) for task_id, row in sorted(completed.items())},
        "errors": errors,
        "started_at": started_at,
        "finished_at": time.time(),
        "real_or_simulated": census["real_or_simulated"],
        "evidence_provenance": census["evidence_provenance"],
        "simulation": False,
    }
