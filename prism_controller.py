"""Prism's project-scoped controller.

The controller is deliberately boring glue: validate the Orchid request,
authorize the principal, admit a durable command, perform one local/native
effect, and expose only the resulting public snapshot.  Provider adapters own
native sessions; this module never invents a handle or retries an unknown
effect.
"""

from __future__ import annotations

from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import time
import threading
import uuid
from typing import Any, Callable, Mapping

import orchid_contract
import prism_contract
from board import Store
from github_lifecycle import GitHubLifecycleError
from handoff import ProjectHandoffs, _canonical_json, _format_handoff, _validate_context
from prism_context import ContextStore
from prism_conversation import ConversationStore
from prism_deliberation import DeliberationStore
from prism_runtime_view import runtime_snapshot
from prism_resources import read_ps, sample_resources
from prism_usage import UsageStore
from projects import (canonical_workspace, project_key_for_workspace,
                      validate_project_name, _validate_streams_and_paths)
from prism_state import CommandLedger, PrincipalStore
from native_runtime import NativeSessionStore, resume_identity_changed
from native_sources import _redact
try:
    from dispatcher import DispatchRejected
except ImportError:  # pragma: no cover - legacy/minimal imports
    DispatchRejected = ValueError


PROJECT_ACTIONS = prism_contract.ACTIONS
LOCAL_ACTIONS = {
    "project.rename", "project.rebind", "task.create", "queue.pause", "context.update",
    "source.attach", "repository.bind", "handoff.fail", "handoff.activate", "task.retry",
    "conversation.attach", "peer.open", "peer.propose", "peer.challenge", "peer.revise",
    "peer.reveal", "peer.decide", "peer.observe", "wave.next", "autonomy.configure",
}
OWNER_ACTIONS = ("project.read", "project.events") + tuple(PROJECT_ACTIONS)
UNAVAILABLE_REASONS = {
    "dispatcher": "native dispatcher is not configured",
    "runtime": "native runtime factory is not configured",
    "github": "GitHub lifecycle is not configured",
    "review": "independent review writer is not configured",
}
_TASK_GITHUB_ACTIONS = frozenset({"github.draft", "github.commit", "github.merge", "github.release"})
_LOCAL_GITHUB_EFFECTS = frozenset({"github.commit", "github.merge", "github.release", "github.initialize"})


def _now() -> float:
    return time.time()


def _uuid(value: Any, name: str = "project_id") -> str:
    if type(value) is not str:
        raise ValueError(f"{name} must be a canonical UUID")
    try:
        if str(uuid.UUID(value)) != value:
            raise ValueError
    except (ValueError, AttributeError):
        raise ValueError(f"{name} must be a canonical UUID")
    return value


def _bounded(value: Any, name: str, *, public: bool = True) -> Any:
    try:
        return orchid_contract.json_value(value, public=public)
    except (TypeError, ValueError, OverflowError) as error:
        raise ValueError(f"invalid {name}") from error


def _hash(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value)).hexdigest()


def _safe_identifier(value: Any, name: str = "identifier") -> str:
    if type(value) is not str or not value.strip() or "\0" in value:
        raise ValueError(f"invalid {name}")
    try:
        orchid_contract.identifier(value)
    except ValueError as error:
        raise ValueError(f"invalid {name}") from error
    return value


def _decode_json(value: Any, default: Any) -> Any:
    try:
        decoded = json.loads(value) if isinstance(value, str) else value
    except (TypeError, ValueError, json.JSONDecodeError):
        return default
    return decoded


def _public_handle(value: Any) -> dict[str, Any] | None:
    """Project-facing native identity projection; omit private runtime scope."""
    if not isinstance(value, dict):
        return None
    fields = ("runtime", "route_id", "model", "effort", "requested_model", "observed_model",
              "native_session_id", "thread_id", "turn_id", "run_id", "execution_id", "conversation_id", "source_uri")
    return {key: value[key] for key in fields if key in value}


def _public_command(command: Mapping[str, Any]) -> dict[str, Any]:
    def scrub(value: Any) -> Any:
        if isinstance(value, dict):
            cleaned = {}
            for key, child in value.items():
                if key in {"profile", "executable", "owner_daemon_id", "process_start_identity",
                           "socket", "socket_path", "native_handle_json", "token", "owner_token"}:
                    continue
                if key in {"native_handle", "handle"}:
                    cleaned[key] = _public_handle(child)
                else:
                    cleaned[key] = scrub(child)
            return cleaned
        if isinstance(value, list):
            return [scrub(child) for child in value]
        return value

    result = command.get("result")
    if isinstance(result, dict):
        result = scrub(result)
        try:
            result = _bounded(result, "command result")
        except ValueError:
            result = {"availability": "unknown"}
    record = {
        "id": command.get("id") or command.get("command_id"),
        "command_id": command.get("command_id") or command.get("id"),
        "project_id": command.get("project_id"),
        "request_key": command.get("request_key"),
        "action": command.get("action"),
        "generation": command.get("generation"),
        "expected_revision": command.get("expected_revision"),
        "target_id": command.get("target_id"),
        "state": command.get("state"),
        "handle": _public_handle(command.get("handle")),
        "result": result,
        "created_at": command.get("created_at"),
        "updated_at": command.get("updated_at"),
    }
    if command.get("state") == "unknown":
        record["safe_reason"] = command.get("safe_reason")
    return _bounded(record, "public command")


def _result_status(command: Mapping[str, Any]) -> str:
    state = command.get("state")
    if state in {"observed", "reconciled"}:
        result = command.get("result")
        if isinstance(result, dict) and result.get("status") in orchid_contract.RESULT_STATES:
            return result["status"]
        return "completed"
    if state == "unknown":
        return "unknown"
    if state == "rejected":
        return "rejected"
    return "accepted"


class PrismController:
    """Public Prism controller over one v2 ``Store``."""

    def __init__(self, store: Store, *, state_dir: str | Path,
                 dispatcher=None, runtime_factory=None, health_probe=None,
                 github_factory=None, native_sources=None, routes=None,
                 delivery_helper=None, route_selector=None):
        if not isinstance(store, Store):
            raise TypeError("store must be a Store instance")
        self.store = store
        state = Path(state_dir)
        if not state.is_absolute() or str(state) != os.path.normpath(str(state)):
            raise ValueError("state_dir must be a canonical absolute path")
        if state.exists() and (state.is_symlink() or os.path.realpath(state) != str(state)):
            raise ValueError("state_dir cannot be a symlink")
        state.mkdir(parents=True, exist_ok=True)
        self.state_dir = state
        self.dispatcher = dispatcher
        self.runtime_factory = runtime_factory
        self.health_probe = health_probe
        self.github_factory = github_factory
        self.native_sources = native_sources
        self.routes = routes
        self.route_selector = route_selector
        self._handoff_lock = threading.RLock()
        self._timeline_lock = threading.Lock()
        self._timeline_round_robin = {}
        self.delivery_helper = delivery_helper
        self.handoffs = ProjectHandoffs(store)
        # Source imports are rooted per project workspace plus persisted
        # repository bindings.  Backend state_dir is never an import root.
        self.context = ContextStore(store)
        self.principals = PrincipalStore(store)
        self.ledger = CommandLedger(store)
        self.native_sessions = NativeSessionStore(store)
        self._ensure_v2()
        with self.store.connect() as db:
            self.conversations = (ConversationStore(store) if db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='prism_messages'").fetchone()
                                  else None)
            self.deliberations = (DeliberationStore(store) if db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='prism_peer_rounds'").fetchone()
                                  else None)
            self.usage = (UsageStore(store) if db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='prism_native_usage'").fetchone()
                          else None)

    def _ensure_v2(self) -> None:
        with self.store.connect() as db:
            columns = {row[1] for row in db.execute("PRAGMA table_info(prism_projects)")}
            required = {"name", "goal", "revision", "policy_json", "queue_paused", "product_version"}
            if not required <= columns:
                raise ValueError("PrismController requires Store(path, schema_version=2)")
            if db.execute('SELECT 1 FROM prism_tasks t JOIN prism_project_jobs p ON p.job_id=t.job_id WHERE t.project_id<>p.project_id LIMIT 1').fetchone():
                raise ValueError('conflicting job project bindings')
            db.execute('INSERT OR IGNORE INTO prism_project_jobs(project_id,job_id) SELECT project_id,job_id FROM prism_tasks')

    @staticmethod
    def descriptor() -> dict[str, Any]:
        return prism_contract.descriptor()

    def _project(self, project_id: str, *, db=None):
        project_id = _uuid(project_id)
        if db is not None:
            row = db.execute("SELECT * FROM prism_projects WHERE id=?", (project_id,)).fetchone()
            if row is None:
                raise ValueError("project not found")
            return row
        with self.store.connect() as connection:
            row = connection.execute("SELECT * FROM prism_projects WHERE id=?", (project_id,)).fetchone()
            if row is None:
                raise ValueError("project not found")
            return row

    @staticmethod
    def _workspace_available(row) -> tuple[str, str | None]:
        workspace = Path(row["workspace"])
        if not workspace.is_dir() or workspace.is_symlink() or workspace.resolve() != workspace:
            return "unavailable", "canonical workspace is missing"
        return "available", None

    def _public_project(self, row) -> dict[str, Any]:
        availability, _ = self._workspace_available(row)
        policy = _decode_json(row['policy_json'], {}) if 'policy_json' in row.keys() else {}
        autonomy = policy.get('autonomy', {}) if isinstance(policy, dict) else {}
        return {
            "id": row["id"], "name": row["name"], "uri": prism_contract.project_uri(row["id"]),
            "workspace": row["workspace"], "goal": row["goal"], "revision": row["revision"],
            "generation": row["generation"], "owner_session_id": row["owner_session_id"],
            "queue_paused": bool(row["queue_paused"]), "availability": availability,
            "autonomy": autonomy if isinstance(autonomy, dict) else {},
        }

    def _github_action_policy_enabled(self, action_id: str) -> bool:
        policy = getattr(self.delivery_helper, "policy", None)
        if not isinstance(policy, Mapping):
            return False
        if action_id == "github.draft":
            return (policy.get("allow_github_writes") is True or policy.get("allow") is True
                    or policy.get("github_writes") in {"draft", "create_draft", "allowed"})
        if action_id == "github.merge":
            return policy.get("allow_merge") is True
        if action_id == "github.release":
            return policy.get("allow_release") is True
        if action_id == "github.initialize":
            return policy.get("allow_initialize") is True
        return True

    def _actions(self, *, project: bool) -> list[dict[str, Any]]:
        actions = []
        for action_id, original in PROJECT_ACTIONS.items():
            item = dict(original)
            item["parameter_schema"] = json.loads(json.dumps(original["parameter_schema"]))
            item["available"] = True
            item["unavailable_reason"] = None
            properties = item['parameter_schema'].get('properties', {})
            if 'route_id' in properties:
                choices = [r['id'] for r in self._routes() if r.get('enabled') is True and r.get('trusted') is True]
                if action_id == 'source.attach' and self.native_sources is not None:
                    choices = ['auto', *self.native_sources.routes]
                if action_id == 'task.start' and self.route_selector is not None:
                    choices.insert(0, 'auto')
                if choices:
                    properties['route_id']['enum'] = choices
            if action_id.startswith("github.") and self.github_factory is None and self.delivery_helper is None:
                item["available"] = False
                item["unavailable_reason"] = UNAVAILABLE_REASONS["github"]
            elif action_id in {"github.draft", "github.merge", "github.release", "github.initialize"} and not self._github_action_policy_enabled(action_id):
                item["available"] = False
                item["unavailable_reason"] = "explicit GitHub write policy is required"
            elif action_id.startswith("review.") and self.delivery_helper is None:
                item["available"] = False
                item["unavailable_reason"] = UNAVAILABLE_REASONS["review"]
            elif action_id in {"task.start", "task.resume", "attempt.observe", "attempt.cancel"} and self.dispatcher is None:
                item["available"] = False
                item["unavailable_reason"] = UNAVAILABLE_REASONS["dispatcher"]
            elif action_id == "task.retry" and self.delivery_helper is None:
                item["available"] = False
                item["unavailable_reason"] = "delivery helper is not configured"
            elif action_id == "handoff.prepare" and self.runtime_factory is None:
                item["available"] = False
                item["unavailable_reason"] = UNAVAILABLE_REASONS["runtime"]
            elif action_id == "conversation.send" and (self.runtime_factory is None or self.conversations is None):
                item["available"] = False
                item["unavailable_reason"] = "project conversation or native runtime is unavailable"
            elif action_id == 'goal.continue' and (self.runtime_factory is None or self.conversations is None
                                                   or self.deliberations is None):
                item['available'] = False
                item['unavailable_reason'] = 'selected-owner continuation is unavailable'
            elif action_id == "conversation.attach" and (self.native_sources is None or self.conversations is None):
                item["available"] = False
                item["unavailable_reason"] = "native conversation source is unavailable"
            elif action_id == 'peer.ask' and (self.runtime_factory is None or self.route_selector is None):
                item['available'] = False
                item['unavailable_reason'] = 'verified native peer routing is unavailable'
            elif action_id == 'peer.observe' and self.runtime_factory is None:
                item['available'] = False
                item['unavailable_reason'] = 'native peer runtime is unavailable'
            elif action_id == 'wave.next' and self.deliberations is None:
                item['available'] = False
                item['unavailable_reason'] = 'project decision store is unavailable'
            elif action_id == 'wave.dispatch' and (self.dispatcher is None or self.route_selector is None):
                item['available'] = False
                item['unavailable_reason'] = 'native worker dispatcher or route selection is unavailable'
            elif action_id.startswith('peer.') and self.deliberations is None:
                item['available'] = False
                item['unavailable_reason'] = 'project peer decision store is unavailable'
            if not project and action_id not in {"project.create", "project.attach"}:
                item["available"] = False
                item["unavailable_reason"] = "project selection required"
            actions.append(item)
        return actions

    def _events(self, project_id: str, after: int = 0, *, limit: int = 200) -> list[dict[str, Any]]:
        if type(after) is not int or after < 0:
            raise ValueError("after cursor must be a non-negative integer")
        with self.store.connect() as db:
            rows = db.execute(
                "SELECT * FROM prism_project_events WHERE project_id=? AND seq>? ORDER BY seq LIMIT ?",
                (project_id, after, min(limit, 200)),
            ).fetchall()
        result = []
        for row in rows:
            payload = _decode_json(row["payload_json"], {})
            try:
                payload = _bounded(payload, "event payload")
            except ValueError:
                payload = {"availability": "unknown"}
            result.append({"cursor": row["seq"], "project_id": row["project_id"],
                           "object_type": row["object_type"], "object_id": row["object_id"],
                           "event_type": row["event_type"], "principal_id": row["principal_id"],
                           "generation": row["generation"], "revision": row["revision"],
                           "payload": payload, "at": row["at"]})
        return result

    def _task_rows(self, db, project_id: str) -> list[dict[str, Any]]:
        rows = db.execute(
            "SELECT t.*,j.task,j.state,j.version,j.created_at,j.updated_at "
            "FROM prism_tasks t JOIN jobs j ON j.id=t.job_id "
            "WHERE t.project_id=? ORDER BY j.created_at,j.id", (project_id,),
        ).fetchall()
        result = []
        for row in rows:
            criteria = _decode_json(row["criteria_json"], [])
            paths = _decode_json(row["paths_json"], [])
            dependencies = _decode_json(row["dependencies_json"], [])
            result.append({"id": row["job_id"], "title": row["title"], "task": row["task"],
                           "description": row["task"], "state": row["state"], "version": row["version"],
                           "stream_id": row["stream_id"], "paths": paths if isinstance(paths, list) else [],
                           "depends_on": dependencies if isinstance(dependencies, list) else [],
                           "criteria": criteria if isinstance(criteria, list) else []})
            terminal = db.execute(
                "SELECT c.id,c.state,c.result_json FROM attempts a JOIN external_commands c ON c.id=a.command_id "
                "WHERE a.job_id=? ORDER BY a.created_at DESC,a.id DESC LIMIT 1", (row['job_id'],),
            ).fetchone()
            if terminal:
                receipt = _decode_json(terminal['result_json'], {}) or {}
                output = receipt.get('result', receipt.get('output'))
                if output is not None and not isinstance(output, str):
                    output = json.dumps(output, ensure_ascii=False)
                result[-1]['latest_result'] = {
                    'operation_id': terminal['id'], 'status': terminal['state'],
                    'state': receipt.get('state', row['state']),
                    'output': output[:16384] if output else output,
                    'truncated': bool(output and len(output) > 16384),
                }
            capture = db.execute(
                "SELECT result_json FROM external_commands WHERE project_id=? AND target_id=? "
                "AND action='review.request' AND state='observed' ORDER BY created_at DESC,id DESC LIMIT 1",
                (project_id, row['job_id']),
            ).fetchone()
            if capture:
                review = (_decode_json(capture['result_json'], {}) or {}).get('review', {})
                if isinstance(review, dict) and review.get('fingerprint'):
                    decision = db.execute('SELECT id,decision,created_at FROM reviews WHERE job_id=? AND fingerprint=? '
                                          'ORDER BY created_at DESC LIMIT 1',
                                          (row['job_id'], review['fingerprint'])).fetchone()
                    result[-1]['latest_review'] = {
                        'id': decision['id'] if decision else None, 'fingerprint': review['fingerprint'],
                        'state': decision['decision'] if decision else 'pending',
                        'created_at': decision['created_at'] if decision else None,
                        'checks': review.get('checks', []),
                    }
        return result

    def _attempt_rows(self, db, project_id: str) -> list[dict[str, Any]]:
        columns = {row[1] for row in db.execute("PRAGMA table_info(attempts)")}
        native_column = "native_handle_json" if "native_handle_json" in columns else None
        select_native = ",a.native_handle_json" if native_column else ""
        rows = db.execute(
            "SELECT a.id,a.job_id,a.request_key,a.request_hash,a.runtime,a.route_id,a.native_id,a.state,"
            "a.created_at,a.updated_at" + select_native + " FROM attempts a "
            "JOIN prism_tasks t ON t.job_id=a.job_id WHERE t.project_id=? ORDER BY a.created_at,a.id",
            (project_id,),
        ).fetchall()
        result = []
        for row in rows:
            record = {key: row[key] for key in row.keys() if key != "native_handle_json"}
            if native_column and row["native_handle_json"]:
                handle = _decode_json(row["native_handle_json"], None)
                if isinstance(handle, dict):
                    try:
                        verified = prism_contract.native_handle(handle)
                        record["native_handle"] = {
                            **(_public_handle(verified) or {}),
                            "observed_state": row["state"],
                            "observed_at": row["updated_at"],
                            "evidence_ref": None,
                        }
                    except (TypeError, ValueError):
                        record["native_handle"] = None
            result.append(record)
        return result

    def _streams(self, db, project_id: str) -> list[dict[str, Any]]:
        rows = db.execute("SELECT * FROM prism_streams WHERE project_id=? ORDER BY id", (project_id,)).fetchall()
        result = []
        for row in rows:
            paths = _decode_json(row["paths_json"], [])
            deps = _decode_json(row["dependencies_json"], [])
            result.append({"id": row["id"], "name": row["name"], "role": row["role"],
                           "parent_id": row["parent_id"], "paths": paths if isinstance(paths, list) else [],
                           "dependencies": deps if isinstance(deps, list) else [],
                           "current_session_id": row["current_session_id"]})
        return result

    def _repositories(self, db, project_id: str) -> list[dict[str, Any]]:
        rows = db.execute("SELECT * FROM prism_repositories WHERE project_id=? ORDER BY id", (project_id,)).fetchall()
        return [{"id": row["id"], "project_id": row["project_id"], "workspace": row["workspace"],
                 "remote_identity": row["remote_identity"], "branch": row["branch"],
                 "commit_id": row["commit_id"], "state": row["state"]} for row in rows]

    def _github(self, db, project_id: str) -> list[dict[str, Any]]:
        rows = db.execute("SELECT * FROM prism_github_bindings WHERE project_id=? ORDER BY id", (project_id,)).fetchall()
        result = []
        for row in rows:
            binding = _decode_json(row["binding_json"], {})
            try:
                binding = _bounded(binding, "GitHub binding")
            except ValueError:
                binding = {"availability": "unknown"}
            result.append({"id": row["id"], "project_id": row["project_id"],
                           "repository_id": row["repository_id"], "job_id": row["job_id"],
                           "binding": binding, "observed_at": row["observed_at"]})
        return result

    def _routes(self) -> list[dict[str, Any]]:
        source = self.routes
        if callable(source):
            source = source()
        if isinstance(source, Mapping):
            entries = []
            for key, value in source.items():
                if isinstance(value, Mapping):
                    item = dict(value)
                    item.setdefault("id", key)
                    entries.append(item)
        elif isinstance(source, (list, tuple)):
            entries = [dict(item) for item in source if isinstance(item, Mapping)]
        else:
            entries = []
        allowed = {"id", "route_id", "profile_id", "provider", "model", "effort", "billing_mode", "enabled", "trusted",
                   "autostart_allowed", "capabilities", "state", "availability", "identity_verified",
                   "checked_at", "account_pool_id", "source", "confidence", "quota", "windows", "reason"}
        result = []
        for entry in entries:
            safe = {key: value for key, value in entry.items() if key in allowed}
            safe.setdefault("route_id", safe.get("id"))
            if isinstance(safe.get("capabilities"), (tuple, set)):
                safe["capabilities"] = list(safe["capabilities"])
            try:
                result.append(_bounded(safe, "route record"))
            except ValueError:
                result.append({"id": safe.get("id"), "provider": safe.get("provider"),
                               "state": "unknown", "availability": "unknown", "reason": "route evidence invalid"})
        return result

    def _handoffs(self, db, project_id: str) -> list[dict[str, Any]]:
        rows = db.execute(
            "SELECT id,state,target_route_id,candidate_session_id,updated_at "
            "FROM prism_handoffs WHERE project_id=? ORDER BY created_at,id",
            (project_id,),
        ).fetchall()
        return [{"id": row["id"], "state": row["state"],
                 "target_route_id": row["target_route_id"],
                 "candidate_native_id": row["candidate_session_id"],
                 "observed_at": row["updated_at"]} for row in rows]

    def _providers(self) -> list[dict[str, Any]]:
        records = []
        configured = self._routes()
        entries = configured or [{"provider": provider} for provider in ("codex", "claude", "antigravity")]
        seen = set()
        for route in entries:
            provider = route.get("provider")
            if provider not in {"codex", "claude", "antigravity"} or route.get('enabled') is False:
                continue
            item = {"provider": provider, "state": "unknown", "availability": "unknown",
                    "identity_verified": None, "checked_at": None, "quota": None, "windows": [],
                    "account_pool_id": None, "identity": {"account_id_hash": None, "source": None},
                    "source": None, "confidence": None,
                    "profile_id": route.get("profile_id")}
            if route.get("route_id"):
                item["route_id"] = route["route_id"]
            if self.health_probe is not None:
                try:
                    measured = None
                    if callable(self.health_probe):
                        if route.get("route_id"):
                            try:
                                measured = self.health_probe(route["route_id"])
                            except Exception:
                                measured = None
                        if measured is None:
                            measured = self.health_probe(provider)
                    elif isinstance(self.health_probe, Mapping):
                        measured = self.health_probe.get(route.get("route_id"), self.health_probe.get(provider))
                    if isinstance(measured, dict):
                        for key in item:
                            if key in measured and key != "provider":
                                item[key] = measured[key]
                        item["provider"] = provider
                except Exception:
                    item["availability"] = "unknown"
                    item["state"] = "unknown"
            try:
                records.append(_bounded(item, "provider health"))
            except ValueError:
                records.append({"provider": provider, "state": "unknown", "availability": "unknown",
                                "identity_verified": None, "checked_at": None, "quota": None, "windows": [],
                                "account_pool_id": None, "identity": {"account_id_hash": None, "source": None},
                                "source": None, "confidence": None, **({"route_id": route["route_id"]} if route.get("route_id") else {})})
            seen.add(provider)
        for provider in ("codex", "claude", "antigravity"):
            if provider not in seen:
                records.append({"provider": provider, "state": "unknown", "availability": "unknown",
                                "identity_verified": None, "checked_at": None, "quota": None, "windows": [],
                                "account_pool_id": None, "identity": {"account_id_hash": None, "source": None},
                                "source": None, "confidence": None})
        return records

    def _worker_evidence(self, db, project_id: str) -> list[dict[str, Any]]:
        rows = db.execute(
            "SELECT * FROM prism_worker_evidence WHERE project_id=? OR project_id IS NULL "
            "ORDER BY observed_at,id", (project_id,)).fetchall()
        result = []
        for row in rows:
            evidence = _decode_json(row["evidence_json"], {})
            try:
                evidence = _bounded(evidence, "worker evidence")
            except ValueError:
                evidence = {"availability": "unknown"}
            result.append({"id": row["id"], "job_id": row["job_id"], "source_url": row["source_url"],
                           "source_hash": row["source_hash"], "evidence": evidence,
                           "observed_at": row["observed_at"]})
        return result

    def _waves(self, db, project_id: str) -> list[dict[str, Any]]:
        rows = db.execute("SELECT id,action,state,target_id,result_json,created_at FROM external_commands "
            "WHERE project_id=? AND action IN ('wave.next','wave.dispatch') "
            "ORDER BY created_at DESC,id DESC LIMIT 20", (project_id,)).fetchall()
        return [{'operation_id': row['id'], 'action': row['action'], 'state': row['state'],
                 'target_id': row['target_id'], 'result': _decode_json(row['result_json'], {}),
                 'created_at': row['created_at']}
                for row in rows]

    def _goal_status(self, db, project, data: Mapping[str, Any]) -> dict[str, Any]:
        autonomy = data['project'].get('autonomy', {})
        if autonomy.get('enabled') is not True:
            return {'state': 'disabled', 'reason': 'project autonomy is disabled'}
        rounds = data.get('peer_rounds', [])
        if not rounds:
            return {'state': 'waiting_review', 'reason': 'waiting for an accepted worker result'}
        current = rounds[0]
        if current['owner_generation'] != project['generation']:
            return {'state': 'owner_changed', 'reason': 'decision belongs to a previous owner generation'}
        unknown = db.execute("SELECT id FROM external_commands WHERE project_id=? AND target_id=? "
            "AND action IN ('peer.ask','goal.continue') AND state='unknown' ORDER BY created_at LIMIT 1",
            (project['id'], current['id'])).fetchone()
        if unknown is not None:
            return {'state': 'needs_reconcile', 'reason': 'native decision effect is uncertain',
                    'operation_id': unknown['id']}
        if current['state'] == 'collecting':
            peer_ids = autonomy.get('peer_route_ids', [])
            if len(peer_ids) != 2:
                return {'state': 'needs_peer_routes', 'reason': 'choose two verified strong peer routes',
                        'round_id': current['id']}
            routes = {route.get('id'): route for route in data.get('routes', [])}
            unavailable = [route_id for route_id in peer_ids if not isinstance(routes.get(route_id), dict)
                           or routes[route_id].get('state') != 'ready'
                           or routes[route_id].get('availability') != 'available']
            if unavailable:
                return {'state': 'needs_peer_route', 'reason': 'strong peer route is unavailable or stale',
                        'round_id': current['id'], 'route_ids': unavailable}
            return {'state': 'collecting', 'reason': 'independent peer proposals are in progress',
                    'round_id': current['id']}
        if current['state'] == 'revealed':
            if sum(entry['kind'] == 'challenge' for entry in current['entries']) < 2:
                return {'state': 'discussing', 'reason': 'peers are comparing each other’s proposals',
                        'round_id': current['id']}
            running_owner = db.execute("SELECT id FROM external_commands WHERE project_id=? AND target_id=? "
                "AND action='goal.continue' AND state IN ('admitted','submitted') LIMIT 1",
                (project['id'], current['id'])).fetchone()
            if running_owner is not None:
                return {'state': 'owner_running', 'reason': 'selected owner is considering the peer evidence',
                        'round_id': current['id'], 'operation_id': running_owner['id']}
            binding = data['conversation'].get('owner_binding')
            if (data['conversation'].get('state') != 'ready' or not isinstance(binding, dict)
                    or binding.get('native_session_id') != project['owner_session_id']):
                return {'state': 'needs_owner_binding', 'reason': 'exact selected owner session is not ready',
                        'round_id': current['id']}
            return {'state': 'owner_pending', 'reason': 'selected owner must record a decision',
                    'round_id': current['id']}
        wave = next((item for item in data.get('waves', []) if item['action'] == 'wave.next'
                     and item['target_id'] == current['id']), None)
        if wave is None:
            return {'state': 'needs_next_wave', 'reason': 'selected owner has not created the next wave',
                    'round_id': current['id']}
        dispatch = next((item for item in data.get('waves', []) if item['action'] == 'wave.dispatch'
                         and item['target_id'] == wave['operation_id']), None)
        if dispatch is None:
            return {'state': 'wave_ready', 'reason': 'owner-approved tasks await route dispatch',
                    'wave_operation_id': wave['operation_id']}
        if (isinstance(dispatch.get('result'), dict) and dispatch['result'].get('blocked')):
            return {'state': 'workers_blocked', 'reason': 'some tasks could not start on current routes',
                    'wave_operation_id': wave['operation_id']}
        return {'state': 'executing', 'reason': 'worker results are not yet fully reviewed',
                'wave_operation_id': wave['operation_id']}

    def _conversation_status(self, db, project, *, except_command_id=None) -> dict[str, Any]:
        if self.conversations is None:
            return {'state': 'unavailable', 'owner_binding': None}
        pending = db.execute('''SELECT state FROM external_commands WHERE project_id=?
            AND action IN ('conversation.send','goal.continue') AND state IN ('admitted','submitted','unknown')
            AND id<>? ORDER BY created_at DESC LIMIT 1''',
            (project['id'], except_command_id or '')).fetchone()
        bindings = db.execute('''SELECT b.id,b.runtime,b.route_id,b.native_session_id,n.active_attempt_id,n.handle_json
            FROM prism_session_bindings b JOIN native_sessions n
            ON n.runtime=b.runtime AND n.profile=b.profile_scope
               AND n.native_session_id=b.native_session_id AND n.workspace=b.workspace
            JOIN prism_context_sources s ON s.id=b.source_id
            WHERE b.project_id=? AND b.owner_generation=? AND b.state IN ('attached','active','idle')
            AND s.availability='available'
            ORDER BY b.created_at DESC''', (project['id'], project['generation'])).fetchall()
        bindings = [row for row in bindings if _decode_json(row['handle_json'], {}).get('read_only') is True]
        if pending is not None:
            state = 'unknown' if pending['state'] == 'unknown' else 'busy'
        elif len(bindings) > 1:
            state = 'selection_required'
        elif bindings and bindings[0]['active_attempt_id'] is not None:
            state = 'busy'
        else:
            state = 'ready' if bindings else 'route_required'
        owner = (dict(bindings[0]) if len(bindings) == 1 else None)
        if owner is not None:
            owner.pop('active_attempt_id', None)
            owner.pop('handle_json', None)
        return {'state': state, 'owner_binding': owner}

    def _snapshot(self, project_id: str, *, connection_state: str = "current",
                  viewer: str | None = None) -> dict[str, Any]:
        with self.store.connect() as db:
            row = self._project(project_id, db=db)
            project = self._public_project(row)
            peer_ids = ([item['id'] for item in db.execute(
                'SELECT id FROM prism_peer_rounds WHERE project_id=? ORDER BY created_at DESC,id DESC LIMIT 20',
                (project_id,))] if self.deliberations is not None else [])
            data = {
                "project": project,
                "conversation": self._conversation_status(db, row),
                "projects": [project],
                "tasks": self._task_rows(db, project_id),
                "attempts": self._attempt_rows(db, project_id),
                "streams": self._streams(db, project_id),
                "context": self.context.get(project_id),
                "providers": self._providers(),
                "routes": self._routes(),
                "worker_evidence": self._worker_evidence(db, project_id),
                "repositories": self._repositories(db, project_id),
                "github": self._github(db, project_id),
                "handoffs": self._handoffs(db, project_id),
                "waves": self._waves(db, project_id),
                "peer_rounds": [self.deliberations.get(project_id, peer_id, viewer=viewer)
                                for peer_id in peer_ids],
                "events": self._events(project_id),
            }
            data['goal_manager'] = self._goal_status(db, row, data)
            return orchid_contract.snapshot(
                {"product_id": "prism", "object_type": "project", "object_id": project_id},
                row["revision"], float(_now()), data, self._actions(project=True), connection_state,
            )

    def catalog(self, token: str) -> dict[str, Any]:
        self.principals.authorize(token, "catalog.read", None)
        with self.store.connect() as db:
            rows = db.execute("SELECT * FROM prism_projects ORDER BY created_at,id").fetchall()
            projects = [self._public_project(row) for row in rows]
            revision = sum(row["revision"] for row in rows)
        data = {"projects": projects, "project": None, "tasks": [], "attempts": [], "streams": [],
                "context": {"goal": "", "plan": [], "decisions": [], "code_refs": [], "sources": [], "blockers": []},
                "providers": self._providers(), "routes": self._routes(), "worker_evidence": [], "repositories": [],
                "github": [], "handoffs": [], "events": []}
        return orchid_contract.snapshot({"product_id": "prism", "object_type": "catalog", "object_id": "catalog"},
                                        revision, float(_now()), data, self._actions(project=False), "current")

    def project_snapshot(self, project_id: str, token: str) -> dict[str, Any]:
        project_id = _uuid(project_id)
        principal = self.principals.authorize(token, "project.read", project_id)
        snapshot = self._snapshot(project_id, viewer=principal.get('session_id'))
        if principal["role"] == "worker" and str(principal.get("session_id", "")).startswith("prep-"):
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                project = self._project(project_id, db=db)
                handoff_id = principal["session_id"][5:]
                handoff = db.execute(
                    "SELECT packet_hash FROM prism_handoffs WHERE id=? AND project_id=?",
                    (handoff_id, project_id),
                ).fetchone()
                payload = {"project_id": project_id, "generation": project["generation"],
                           "revision": project["revision"], "goal": project["goal"],
                           "packet_hash": handoff["packet_hash"] if handoff else None}
                encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
                existing = db.execute(
                    "SELECT 1 FROM prism_project_events WHERE project_id=? AND object_type='context' "
                    "AND object_id=? AND event_type='successor.context.read' AND principal_id=? "
                    "AND payload_json=? LIMIT 1",
                    (project_id, handoff_id, principal["principal_id"], encoded),
                ).fetchone()
                if existing is None:
                    self._insert_project_event(
                        db, project_id, "context", handoff_id, "successor.context.read",
                        principal["principal_id"], project["generation"], project["revision"], payload,
                    )
        return snapshot

    def read_events(self, project_id: str, after_cursor: int = 0, token: str | None = None) -> dict[str, Any]:
        project_id = _uuid(project_id)
        if token is None:
            raise ValueError("principal required")
        self.principals.authorize(token, "project.events", project_id)
        events = self._events(project_id, after_cursor)
        return {"events": events, "after": after_cursor,
                "next_cursor": events[-1]["cursor"] if events else after_cursor,
                "has_more": len(events) >= 200}

    def read_timeline(self, project_id: str, after: int = 0, limit: int = 50,
                      token: str | None = None, before: int | None = None) -> dict[str, Any]:
        project_id = _uuid(project_id)
        if token is None:
            raise ValueError('principal required')
        self.principals.authorize(token, 'project.read', project_id)
        if self.conversations is None:
            raise ValueError('project conversation schema is unavailable')
        if (type(after) is not int or after < 0 or type(limit) is not int or not 1 <= limit <= 100 or
                (before is not None and (type(before) is not int or before < 1 or after != 0))):
            raise ValueError('invalid timeline cursor or limit')
        connection_state = 'current'
        if self.native_sources is not None and hasattr(self.native_sources, 'inspect_append'):
            with self.store.connect() as db:
                sources = db.execute('''SELECT * FROM prism_context_sources
                    WHERE project_id=? AND kind='conversation' ORDER BY observed_at,id LIMIT 1024''',
                    (project_id,)).fetchall()
                work = [(dict(source), self.conversations.cursor(source['id'], db=db),
                         db.execute('SELECT * FROM prism_session_bindings WHERE source_id=?',
                                    (source['id'],)).fetchone()) for source in sources]
            if len(work) > 8:
                connection_state = 'syncing'
                with self._timeline_lock:
                    start = self._timeline_round_robin.get(project_id, 0) % len(work)
                    self._timeline_round_robin[project_id] = (start + 8) % len(work)
                work = [work[(start + index) % len(work)] for index in range(8)]
            for source, cursor, binding in work:
                try:
                    projected = self.native_sources.inspect_append(
                        source, cursor or 0, max_bytes=8 * 1024 * 1024,
                        binding=dict(binding) if binding is not None else None)
                    if projected.get('state') != 'current':
                        connection_state = 'stale'
                        continue
                    if projected.get('has_more') and connection_state == 'current':
                        connection_state = 'syncing'
                    old = cursor['committed_byte_offset'] if cursor else 0
                    with self.store.connect() as db:
                        db.execute('BEGIN IMMEDIATE')
                        for item in projected.get('items', []):
                            if item.get('kind') == 'usage':
                                if self.usage is not None:
                                    self.usage.upsert(project_id, source['id'], item, db=db)
                            else:
                                self.conversations.append(project_id, {
                                    **item, 'native_source_id': source['id']}, db=db)
                        self.conversations.advance_cursor(
                            source['id'], old, projected['next_cursor'],
                            projected['source_identity'], db=db)
                except (ValueError, OSError, sqlite3.Error):
                    connection_state = 'stale'
        page = self.conversations.page(project_id, after, limit, before=before)
        page['connection_state'] = connection_state
        return page

    def read_runtime(self, project_id: str, token: str, after_message: int = 0,
                     after_event: int = 0, session_offset: int = 0,
                     selected_lane_id: str | None = None) -> dict[str, Any]:
        project_id = _uuid(project_id)
        self.principals.authorize(token, 'project.read', project_id)
        # Refresh attached native sources without asking a model to do work.
        timeline = self.read_timeline(project_id, after=0, limit=1, token=token)
        with self.store.connect() as db:
            result = runtime_snapshot(db, project_id, after_message, after_event,
                                      session_offset=session_offset,
                                      selected_lane_id=selected_lane_id)
            focused = result.get('selected_lane')
            if focused is not None:
                exact_session = (focused['kind'] != 'worker' or
                                 focused['child_id'] == focused['session_id'])
                focused['usage'] = (self.usage.totals(project_id, focused['session_id'], db=db)
                                    if self.usage is not None and exact_session else None)
            project_sessions = {row['id'] for row in db.execute('''SELECT n.id FROM native_sessions n
                JOIN prism_session_bindings b ON b.runtime=n.runtime
                AND b.profile_scope=n.profile AND b.native_session_id=n.native_session_id
                AND b.workspace=n.workspace WHERE b.project_id=?''', (project_id,))}
            project_sessions.update(row['session_ref'] for row in db.execute('''SELECT a.session_ref
                FROM attempts a JOIN prism_tasks t ON t.job_id=a.job_id
                WHERE t.project_id=? AND a.session_ref IS NOT NULL''', (project_id,)))
            session_rows = db.execute('''SELECT id,runtime,native_session_id,handle_json
                FROM native_sessions ORDER BY updated_at DESC LIMIT 1024''').fetchall() if project_sessions else []
        observed_at = time.time()
        try:
            load = os.getloadavg()[0]
        except OSError:
            load = None
        result['host_resources'] = {'load_1m': load, 'logical_cpus': os.cpu_count(),
                                    'observed_at': observed_at}
        if project_sessions:
            handles = []
            for row in session_rows:
                try:
                    handle = json.loads(row['handle_json']) if row['handle_json'] else {}
                except (TypeError, ValueError):
                    continue
                if isinstance(handle, dict):
                    handles.append({**handle, 'session_key': row['id'],
                                    'runtime': row['runtime'],
                                    'native_session_id': row['native_session_id']})
            try:
                resources = sample_resources(handles, read_ps(), observed_at)
            except (OSError, subprocess.SubprocessError, ValueError):
                resources = {}
            scoped = {}
            for handle in handles:
                if handle['session_key'] in project_sessions:
                    scoped.setdefault((handle['runtime'], handle['native_session_id']), []).append(
                        handle['session_key'])
            def lane_resources(lane):
                if lane is None or (lane['kind'] == 'worker' and
                                    lane['child_id'] != lane['session_id']):
                    return None
                matches = scoped.get((lane['runtime'], lane['session_id']), [])
                return resources.get(matches[0]) if len(matches) == 1 else None
            for lane in result['lane_overview']:
                lane['resources'] = lane_resources(lane)
            if focused is not None:
                focused['resources'] = lane_resources(focused)
        result['connection_state'] = timeline['connection_state']
        return result

    def result(self, operation_id: str, token: str) -> dict[str, Any]:
        operation_id = _safe_identifier(operation_id, "operation_id")
        command = self.ledger.get(operation_id)
        try:
            self.principals.authorize(token, "project.read", command["project_id"])
        except ValueError:
            # A global operator that submitted project.create/project.attach may
            # read that operation without a separate project-scoped token.
            self.principals.authorize(token, command["action"], command["project_id"])
        if command.get("action") == "handoff.prepare" and command.get("state") in {"submitted", "unknown"}:
            self._refresh_handoff_operation(operation_id, command)
            command = self.ledger.get(operation_id)
        if command.get("action") == "owner.continue" and command.get("state") == "submitted":
            self._refresh_owner_continue(operation_id, command)
            command = self.ledger.get(operation_id)
        if command.get('action') == 'conversation.send' and command.get('state') == 'unknown':
            self._recover_unknown_conversation_send(command, token)
            command = self.ledger.get(operation_id)
        if command.get('action') in {'conversation.send', 'goal.continue'} and command.get('state') == 'submitted':
            self._refresh_conversation_send(operation_id, command, token)
            command = self.ledger.get(operation_id)
        if command.get('action') == 'handoff.activate' and command.get('state') == 'observed':
            self._link_handoff_successor(command['project_id'], command['target_id'])
        return _public_command(command)

    def _recover_unknown_conversation_send(self, command: Mapping[str, Any], token: str) -> None:
        if command.get('action') != 'conversation.send' or command.get('state') != 'unknown':
            return
        with self.store.connect() as db:
            project = self._project(command['project_id'], db=db)
            if project['generation'] != command['generation']:
                return
        for route in self._routes():
            route_id = route.get('id')
            provider = route.get('provider')
            if provider not in {'codex', 'claude'} or not isinstance(route_id, str):
                continue
            journal = self._native_journal(command['command_id'], route_id)
            if (not isinstance(journal, dict) or journal.get('route_id') != route_id or
                    journal.get('workspace') != project['workspace'] or
                    journal.get('read_only') is not True or
                    journal.get('client_user_message_id') != command['command_id'] or
                    not isinstance(journal.get('handle'), dict)):
                continue
            prompt_hash = journal.get('prompt_hash')
            if not isinstance(prompt_hash, str) or len(prompt_hash) != 64:
                continue
            partial = journal['handle']
            with self.store.connect() as db:
                bound = db.execute('''SELECT native_session_id FROM prism_session_bindings
                    WHERE project_id=? AND route_id=? AND owner_generation=?
                    ORDER BY created_at DESC LIMIT 2''',
                    (command['project_id'], route_id, command['generation'])).fetchall()
                message = db.execute('SELECT sent_prompt_sha256 FROM prism_messages '
                    'WHERE project_id=? AND command_id=?',
                    (command['project_id'], command['command_id'])).fetchone()
            if len(bound) > 1:
                continue
            expected_thread = bound[0]['native_session_id'] if bound else None
            try:
                if provider == 'claude':
                    if (journal.get('phase') != 'resume_identity_unverified' or len(bound) != 1 or
                            partial.get('native_session_id') != expected_thread or
                            message is None or message['sent_prompt_sha256'] != prompt_hash):
                        continue
                    from adapters.claude import read_native_turn
                    proof = read_native_turn(partial.get('profile'), partial)
                    if (proof.get('session_id') != expected_thread or proof.get('completed') is not True or
                            proof.get('post_start_user_count') != 1 or
                            proof.get('native_user_text_sha256') != prompt_hash or
                            proof.get('model_observed') != route.get('model') or
                            not isinstance(proof.get('native_user_id'), str)):
                        continue
                    recovered = {**partial, 'execution_id': proof['native_user_id']}
                else:
                    runtime = self._runtime(route_id)
                    recovered = runtime.recover_codex_partial(
                        partial, prompt_hash=prompt_hash,
                        client_user_message_id=command['command_id'],
                        expected_thread_id=expected_thread)
                if not isinstance(recovered, dict):
                    continue
                recovered = {key: value for key, value in recovered.items()
                             if key not in {'prompt_hash', 'client_user_message_id', 'daemon_socket', 'command_id'}}
                handle = self._validate_handle(recovered, command['project_id'], route_id)
                if handle is None or handle.get('read_only') is not True:
                    continue
                with self.store.connect() as db:
                    foreign = db.execute('''SELECT project_id FROM prism_session_bindings
                        WHERE runtime=? AND profile_scope=? AND native_session_id=?
                        AND project_id<>? LIMIT 1''',
                        (provider, handle['profile'], handle['native_session_id'], command['project_id'])).fetchone()
                if foreign is not None:
                    continue
                self.native_sessions.reserve_conversation(handle, command['command_id'])
                self.ledger.recover_conversation_submission(command['command_id'], handle)
            except Exception:
                try:
                    current = self.ledger.get(command['command_id'])
                    if current['state'] in {'observed', 'reconciled', 'rejected'}:
                        self.native_sessions.release_conversation(command['command_id'])
                except Exception:
                    pass
                continue
            try:
                linked = self._link_conversation_handle(command['project_id'], route_id,
                                                        handle, project['workspace'], token)
                if self.native_sources is not None and not linked:
                    raise ValueError('native reply source is pending')
            except (ValueError, OSError, sqlite3.Error):
                with self.store.connect() as db:
                    self.conversations.append(command['project_id'], {
                        'kind': 'status', 'author_kind': 'system', 'author_display': 'Prism',
                        'text': 'Native command was recovered, but its reply source is not linked yet.',
                        'observed_state': 'unverified'}, db=db)
            message_id = str(uuid.uuid5(uuid.NAMESPACE_URL,
                                        'prism:send:' + command['command_id']))
            with self.store.connect() as db:
                db.execute('''UPDATE prism_messages SET observed_state=?,native_session_id=?,native_turn_id=?
                    WHERE id=? AND project_id=?''',
                    ('submitted', handle.get('native_session_id'), handle.get('turn_id'),
                     message_id, command['project_id']))
            return

    def _refresh_conversation_send(self, command_id: str, command: Mapping[str, Any], token: str):
        handle = command.get('handle')
        if not isinstance(handle, dict):
            return
        route_id = handle.get('route_id')
        if self._validate_handle(handle, command['project_id'], route_id) is None:
            return
        try:
            runtime = self._runtime(route_id)
            observation = runtime.observe(handle)
        except Exception:
            return
        fresh = observation.get('handle') if isinstance(observation, dict) else None
        if (handle.get('runtime') == 'antigravity' and isinstance(fresh, dict) and
                fresh.get('run_id') == handle.get('run_id') and fresh.get('conversation_id')):
            checked = self._validate_handle({**handle, **fresh}, command['project_id'], route_id)
            if checked is not None and checked.get('read_only') is True:
                with self.store.connect() as db:
                    db.execute('''UPDATE prism_messages SET native_session_id=?
                        WHERE project_id=? AND command_id=? AND native_source_id IS NULL''',
                        (checked['conversation_id'], command['project_id'], command_id))
                try:
                    self._link_conversation_handle(command['project_id'], route_id,
                                                   checked, checked['workspace'], token)
                except (ValueError, OSError, sqlite3.Error):
                    pass
        state = observation.get('state') if isinstance(observation, dict) else None
        if not isinstance(state, str) or not self._terminal_state(state):
            return
        if state.casefold() in {'failed', 'cancelled', 'canceled', 'rejected'}:
            result = {'status': 'rejected', 'state': state}
            message_state = 'failed'
        else:
            try:
                native_result = runtime.result(handle)
            except Exception:
                return
            if not isinstance(native_result, dict):
                return
            result = {'status': 'completed', 'result': native_result.get('output', native_result.get('result'))}
            message_state = 'completed'
        self.ledger.mark_observed(command_id, result)
        self.native_sessions.release_conversation(command_id)
        if command.get('action') == 'goal.continue':
            self._revoke_goal_principal(command_id, command)
        message_id = str(uuid.uuid5(uuid.NAMESPACE_URL, 'prism:send:' + command_id))
        with self.store.connect() as db:
            db.execute('UPDATE prism_messages SET observed_state=? WHERE id=? AND project_id=?',
                       (message_state, message_id, command['project_id']))

    def _revoke_goal_principal(self, command_id: str, command: Mapping[str, Any]) -> None:
        path = self.state_dir / 'principals' / f'{command_id}.json'
        if not path.is_file() or path.is_symlink() or path.resolve() != path:
            return
        try:
            principal = self.principals.authenticate(path.read_text(encoding='utf-8').strip())
            if (principal['role'] == 'owner' and principal['project_id'] == command['project_id']
                    and principal['generation'] == command['generation']):
                self.principals.revoke(principal['principal_id'])
        except (OSError, ValueError):
            pass
        path.unlink(missing_ok=True)

    def _request(self, request: Mapping[str, Any], *, project: bool,
                 revision: int | None) -> dict[str, Any]:
        if type(request) is not dict:
            raise ValueError("invalid action request")
        checked = _bounded(request, "action request")
        if revision is not None:
            return orchid_contract.action_request(checked, PROJECT_ACTIONS,
                                                  product_id="prism", current_revision=revision)
        # Catalog/project replays must validate the request envelope and
        # parameter schema before the ledger's cached-request lookup, while
        # leaving the authoritative revision comparison to that transaction.
        orchid_contract.exact_fields(
            checked, ("request_id", "ref", "action_id", "params", "expected_revision"))
        orchid_contract.identifier(checked["request_id"])
        orchid_contract.object_ref(checked["ref"])
        if checked["ref"]["product_id"] != "prism":
            raise ValueError("wrong product")
        action_id = checked["action_id"]
        action = PROJECT_ACTIONS.get(action_id) if isinstance(action_id, str) else None
        if action is None or action.get("available") is not True:
            raise ValueError("action unavailable")
        orchid_contract.parameters(checked["params"], action["parameter_schema"])
        orchid_contract.revision(checked["expected_revision"])
        return checked

    def _public_result(self, command: Mapping[str, Any], *, status: str | None = None,
                       safe_reason: str | None = None) -> dict[str, Any]:
        revision = command.get("revision")
        if revision is None:
            try:
                with self.store.connect() as db:
                    row = db.execute("SELECT revision FROM prism_projects WHERE id=?",
                                     (command["project_id"],)).fetchone()
                revision = row["revision"] if row else 0
            except (KeyError, TypeError):
                revision = 0
        status = status or _result_status(command)
        if safe_reason is None and status == "unknown":
            safe_reason = command.get("safe_reason")
        return orchid_contract.action_result(status,
                                              int(revision or 0),
                                              command.get("command_id") or command.get("id"), safe_reason)

    def _insert_project_event(self, db, project_id: str, object_type: str, object_id: str,
                              event_type: str, principal_id: str, generation: int, revision: int,
                              payload: Mapping[str, Any] | None = None) -> None:
        payload = _bounded(dict(payload or {}), "project event")
        db.execute(
            "INSERT INTO prism_project_events "
            "(project_id,object_type,object_id,event_type,principal_id,generation,revision,payload_json,at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (project_id, object_type, object_id, event_type, principal_id, generation, revision,
             json.dumps(payload, sort_keys=True, separators=(",", ":")), _now()),
        )

    def _create_or_attach(self, request: dict[str, Any], token: str, action: str) -> dict[str, Any]:
        # Catalog creation is the one mutation that cannot use CommandLedger.admit
        # before a project exists.  It creates the project, command, result and
        # event under one writer transaction and deduplicates by request key.
        params = request["params"]
        name = validate_project_name(params["name"])
        workspace = canonical_workspace(params["workspace"])
        goal = params.get("goal", "") if action == "project.create" else ""
        if type(goal) is not str or len(goal) > 65536 or "\0" in goal:
            raise ValueError("invalid project goal")
        request_hash = _hash(request)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            principal = self.principals.authorize(token, action, None, db=db)
            old = db.execute("SELECT * FROM external_commands WHERE request_key=? ORDER BY created_at,id LIMIT 1",
                             (request["request_id"],)).fetchone()
            if old:
                if old["payload_hash"] != request_hash or old["action"] != action:
                    raise ValueError("request key already belongs to another command")
                command = self.ledger._record(old)
                return self._public_result(command)
            catalog_revision = db.execute(
                "SELECT COALESCE(SUM(revision),0) FROM prism_projects"
            ).fetchone()[0]
            if request["expected_revision"] != catalog_revision:
                raise ValueError("stale catalog revision")
            key = project_key_for_workspace(workspace)
            row = db.execute("SELECT * FROM prism_projects WHERE key=? OR workspace=? LIMIT 1",
                             (key, str(workspace))).fetchone()
            if row is None:
                owner = principal.get("session_id") or f"owner-{uuid.uuid4()}"
                row_dict = self.handoffs.register(key, str(workspace), owner, name=name, goal=goal, db=db)
                row = db.execute("SELECT * FROM prism_projects WHERE id=?", (row_dict["id"],)).fetchone()
                self.context.update(row["id"], {"goal": goal, "plan": [], "decisions": [],
                                                "code_refs": [], "sources": [], "blockers": []}, db=db)
                # Every project has one explicit default stream.  Additional
                # streams are added through the direct setup API.
                stream_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"prism:{row['id']}:main"))
                db.execute("INSERT OR IGNORE INTO prism_streams "
                           "(id,project_id,parent_id,name,role,paths_json,dependencies_json,contracts_json,current_session_id) "
                           "VALUES(?,?,NULL,'main','owner','[]','[]','[]',NULL)", (stream_id, row["id"]))
            else:
                row = db.execute("SELECT * FROM prism_projects WHERE id=?", (row["id"],)).fetchone()
            command_id = str(uuid.uuid4())
            now = _now()
            current_revision = int(row["revision"])
            next_revision = current_revision + 1
            result = {"status": "completed", "project_id": row["id"],
                      "uri": prism_contract.project_uri(row["id"])}
            db.execute(
                "INSERT INTO external_commands "
                "(id,project_id,request_key,payload_hash,action,principal_id,generation,expected_revision,target_id,state,handle_json,result_json,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,'observed',NULL,?,?,?)",
                (command_id, row["id"], request["request_id"], request_hash, action,
                 principal["principal_id"], row["generation"], request["expected_revision"], row["id"],
                 json.dumps(result, sort_keys=True, separators=(",", ":")), now, now),
            )
            db.execute("UPDATE prism_projects SET revision=? WHERE id=? AND revision=?",
                       (next_revision, row["id"], current_revision))
            command_row = db.execute("SELECT * FROM external_commands WHERE id=?", (command_id,)).fetchone()
            self._insert_project_event(db, row["id"], "project", row["id"], "project.attached" if action == "project.attach" else "project.created",
                                       principal["principal_id"], row["generation"], next_revision,
                                       {"command_id": command_id})
            self._insert_project_event(db, row["id"], "external_command", command_id, "external_command.observed",
                                       principal["principal_id"], row["generation"], next_revision,
                                       {"state": "observed"})
            command = self.ledger._record(command_row)
            command["revision"] = next_revision
            return self._public_result(command, status="completed")

    def _target(self, action: str, params: Mapping[str, Any], project_id: str) -> str:
        if action == 'goal.continue':
            return params['round_id']
        if action == 'wave.dispatch':
            return params['wave_operation_id']
        if action == 'wave.next':
            return params['round_id']
        if action == 'peer.observe':
            return params['ask_operation_id']
        if action.startswith('peer.') and action != 'peer.open':
            return params['round_id']
        if action in {"task.start", "task.resume", "task.retry", "task.create"}:
            return params.get("task_id") or project_id
        if action in {"attempt.observe", "attempt.cancel"}:
            return params["attempt_id"]
        if action.startswith("github.") and params.get("repository_id"):
            if action in {"github.draft", "github.commit", "github.merge", "github.release"}:
                with self.store.connect() as db:
                    binding = db.execute(
                        "SELECT id FROM prism_github_bindings WHERE project_id=? AND repository_id=? AND job_id=?",
                        (project_id, params["repository_id"], params["task_id"]),
                    ).fetchone()
                if binding is None:
                    raise ValueError("GitHub task binding is not persisted for this task")
                return binding["id"]
            return params["repository_id"]
        if action.startswith("review.") and params.get("task_id"):
            return params["task_id"]
        if (action.startswith("handoff.") or action == "owner.continue") and params.get("handoff_id"):
            return params["handoff_id"]
        return project_id

    def _native_source_route(self, value: Any, preferred=None) -> str | None:
        if self.native_sources is None or not isinstance(value, str) or "://" not in value:
            return None
        if hasattr(self.native_sources, 'resolve_route'):
            return self.native_sources.resolve_route(value, preferred)
        provider = value.split(":", 1)[0].casefold()
        routes = getattr(self.native_sources, "routes", {})
        entries = routes.values() if isinstance(routes, Mapping) else routes
        for route in entries or ():
            if isinstance(route, Mapping) and str(route.get("provider", "")).casefold() == provider:
                return route.get("id")
        raise ValueError("no trusted native source route is configured")

    def read_source(self, actor: str, project_id: str, source_id: str,
                    cursor: int = 0, limit: int = 32768) -> dict[str, Any]:
        """Read a bounded redacted native source page through NativeSources."""
        if self.native_sources is None:
            raise ValueError("native source integration is not configured")
        project_id = _uuid(project_id)
        self.principals.authorize(actor, "project.read", project_id)
        return self.native_sources.read(project_id, source_id, actor, cursor=cursor, limit=limit)

    def _check_target_membership(self, project_id: str, action: str,
                                 params: Mapping[str, Any]) -> None:
        """Reject foreign task/attempt/handoff/repository targets before admission."""
        with self.store.connect() as db:
            self._project(project_id, db=db)
            if action in {"task.start", "task.resume", "task.retry"}:
                row = db.execute(
                    "SELECT t.paths_json,j.request_key FROM prism_tasks t JOIN jobs j ON j.id=t.job_id "
                    "WHERE t.job_id=? AND t.project_id=?",
                    (params["task_id"], project_id),
                ).fetchone()
                if row is None:
                    raise ValueError("task does not belong to project")
                if action == 'task.start' and row['request_key'].startswith('task:wave:'):
                    project = self._project(project_id, db=db)
                    policy = _decode_json(project['policy_json'], {})
                    autonomy = policy.get('autonomy', {}) if isinstance(policy, dict) else {}
                    allowed = autonomy.get('allowed_paths', []) if isinstance(autonomy, dict) else []
                    paths = _decode_json(row['paths_json'], [])
                    if (not isinstance(autonomy, dict) or autonomy.get('enabled') is not True
                            or project['queue_paused'] or not self._paths_in_scope(paths, allowed)):
                        raise ValueError('wave task exceeds current autonomous write scope')
            elif action in {"attempt.observe", "attempt.cancel"}:
                row = db.execute(
                    "SELECT 1 FROM attempts a JOIN prism_tasks t ON t.job_id=a.job_id "
                    "WHERE a.id=? AND t.project_id=?",
                    (params["attempt_id"], project_id),
                ).fetchone()
                if row is None:
                    raise ValueError("attempt does not belong to project")
            elif action in {"handoff.activate", "handoff.fail", "owner.continue"}:
                row = db.execute(
                    "SELECT 1 FROM prism_handoffs WHERE id=? AND project_id=?",
                    (params["handoff_id"], project_id),
                ).fetchone()
                if row is None:
                    raise ValueError("handoff does not belong to project")
            elif action == "task.create":
                stream_id = params.get("stream_id")
                if stream_id is not None and db.execute(
                        "SELECT 1 FROM prism_streams WHERE id=? AND project_id=?",
                        (stream_id, project_id)).fetchone() is None:
                    raise ValueError("stream does not belong to project")
                for dependency in params.get("depends_on", []):
                    if db.execute(
                            "SELECT 1 FROM prism_tasks WHERE job_id=? AND project_id=?",
                            (dependency, project_id)).fetchone() is None:
                        raise ValueError("task dependency does not belong to project")
            elif action == 'peer.open':
                for reviewed in params.get('reviewed_tasks', []):
                    if not self._accepted_review(project_id, reviewed['task_id'], reviewed['fingerprint']):
                        raise ValueError('peer question references an unaccepted or stale review')
            elif action == 'wave.next':
                self._validated_next_wave(project_id, params, db=db)
            elif action == 'goal.continue':
                peer_round = self.deliberations.get(project_id, params['round_id'])
                proposals = [entry for entry in peer_round['entries'] if entry['kind'] == 'proposal']
                if peer_round['state'] not in {'revealed', 'decided'} or len(proposals) != 2:
                    raise ValueError('two revealed peer positions required for owner continuation')
                if any(not self._accepted_review(project_id, item['task_id'], item['fingerprint'])
                       for item in peer_round['reviewed_tasks']):
                    raise ValueError('reviewed goal evidence changed before owner continuation')
                unresolved = db.execute("SELECT 1 FROM external_commands WHERE project_id=? "
                    "AND action='peer.ask' AND target_id=? AND state IN ('admitted','submitted','unknown') LIMIT 1",
                    (project_id, params['round_id'])).fetchone()
                if unresolved is not None:
                    raise ValueError('peer question has an unresolved native turn')
                project = self._project(project_id, db=db)
                if (peer_round['owner_generation'] != project['generation']
                        or peer_round['owner_session_id'] != project['owner_session_id']):
                    raise ValueError('peer decision belongs to a previous integration owner')
                policy = _decode_json(project['policy_json'], {})
                autonomy = policy.get('autonomy', {}) if isinstance(policy, dict) else {}
                if not isinstance(autonomy, dict) or autonomy.get('enabled') is not True or project['queue_paused']:
                    raise ValueError('bounded project autonomy is paused or disabled')
                status = self._conversation_status(db, project)
                binding = status.get('owner_binding')
                if (status['state'] != 'ready' or not isinstance(binding, dict)
                        or binding['native_session_id'] != project['owner_session_id']):
                    raise ValueError('exact selected native owner is not ready')
                route = next((row for row in self._routes() if row.get('id') == binding['route_id']), None)
                if route is None or not route.get('model'):
                    raise ValueError('selected owner route is unavailable')
                self._peer_route(project_id, binding['route_id'], route['model'])
            elif action == 'wave.dispatch':
                self._wave_dispatch_ready(project_id, params['wave_operation_id'])
            elif action == 'autonomy.configure':
                _validate_streams_and_paths([{'id': 'allowed', 'responsibility': 'allowed',
                                             'paths': params['allowed_paths']}])
                peer_ids = params.get('peer_route_ids', [])
                if len(peer_ids) not in {0, 2} or len(set(peer_ids)) != len(peer_ids):
                    raise ValueError('choose exactly two distinct strong peer routes or none')
                if peer_ids:
                    routes = {route.get('id'): route for route in self._routes()}
                    peers = [routes.get(route_id) for route_id in peer_ids]
                    if (any(route is None or route.get('enabled') is not True or
                            route.get('trusted') is not True or not route.get('model') for route in peers)
                            or peers[0]['model'] == peers[1]['model']):
                        raise ValueError('strong peer routes must be trusted and use distinct models')
            elif action == 'peer.observe':
                asked = db.execute("SELECT id FROM external_commands WHERE id=? AND project_id=? AND action='peer.ask'",
                                   (params['ask_operation_id'], project_id)).fetchone()
                if asked is None:
                    raise ValueError('peer ask operation does not belong to project')
            elif action.startswith('peer.') and action != 'peer.open':
                round_row = db.execute('SELECT 1 FROM prism_peer_rounds WHERE id=? AND project_id=?',
                                       (params['round_id'], project_id)).fetchone()
                if round_row is None:
                    raise ValueError('peer round does not belong to project')
                sources = []
                for source_id in params.get('source_refs', []):
                    source = db.execute('SELECT * FROM prism_context_sources WHERE id=? AND project_id=?',
                                        (source_id, project_id)).fetchone()
                    if source is None:
                        if not self._accepted_review(project_id, source_id):
                            raise ValueError('peer evidence does not belong to project')
                        continue
                    sources.append(source)
                if action in {'peer.propose', 'peer.challenge', 'peer.revise'}:
                    receipt = params['route_receipt']
                    matching = [source for source in sources if source['kind'] == 'conversation'
                                and source['availability'] == 'available'
                                and source['location'] == receipt['source_ref']]
                    if not matching:
                        raise ValueError('peer native source is unavailable or unlinked')
                    if not any(isinstance(handle, dict) and all(handle.get(key) == receipt[key]
                               for key in ('route_id', 'requested_model', 'observed_model', 'native_session_id'))
                               for handle in (_decode_json(source['native_handle_json'], {}) for source in matching)):
                        raise ValueError('peer route receipt does not match native source')
            elif action == "repository.bind":
                workspace = str(canonical_workspace(params["workspace"]))
                row = db.execute(
                    "SELECT 1 FROM prism_repositories WHERE workspace=? AND project_id<>? LIMIT 1",
                    (workspace, project_id),
                ).fetchone()
                if row is not None:
                    raise ValueError("repository is already bound to another project")
            elif action.startswith("github."):
                repository_id = params.get("repository_id")
                if repository_id is not None and db.execute(
                        "SELECT 1 FROM prism_repositories WHERE id=? AND project_id=?",
                        (repository_id, project_id)).fetchone() is None:
                    raise ValueError("repository does not belong to project")
                task_id = params.get("task_id")
                if task_id is not None and db.execute(
                        "SELECT 1 FROM prism_tasks WHERE job_id=? AND project_id=?",
                        (task_id, project_id)).fetchone() is None:
                    raise ValueError("task does not belong to project")
        if action == "source.attach":
            self.context.validate_source(project_id, params["path"])

    def _validate_handle(self, value: Any, project_id: str, route_id: str | None = None,
                         *, action: str = "observe", task_id=None) -> dict[str, Any] | None:
        if not isinstance(value, dict):
            return None
        try:
            handle = prism_contract.native_handle(value, action=action)
        except (TypeError, ValueError):
            return None
        with self.store.connect() as db:
            project = self._project(project_id, db=db)
            task = db.execute('SELECT j.workspace FROM jobs j JOIN prism_tasks t ON t.job_id=j.id WHERE t.project_id=? AND j.id=?',
                              (project_id, task_id)).fetchone() if task_id else None
        if task_id and task is None:
            return None
        if handle["workspace"] != (task['workspace'] if task else project['workspace']):
            return None
        if route_id is not None and handle.get("route_id") != route_id:
            return None
        configured = self.routes() if callable(self.routes) else self.routes
        configured = list(configured.values()) if isinstance(configured, Mapping) else configured
        if configured:
            route = next((r for r in configured if r.get('id') == route_id), None)
            if route is None or handle['profile'] != route.get('profile') or handle['runtime'] != route.get('provider'):
                return None
        return handle

    @staticmethod
    def _handle_from_receipt(receipt: Any) -> Any:
        if not isinstance(receipt, dict):
            return None
        return receipt.get("handle") or receipt.get("native_handle")

    def _dispatcher_call(self, method: str, target: str, **kwargs):
        fn = getattr(self.dispatcher, method, None)
        if not callable(fn):
            raise ValueError(f"dispatcher does not implement {method}")
        try:
            return fn(target, **kwargs)
        except TypeError:
            # Legacy dispatcher signatures do not know command_id/route_id;
            # project-bound paths cannot silently fall back to them.
            raise ValueError(f"dispatcher {method} does not accept project command identity")

    def _observe_attempt_without_handle(self, command_id: str, attempt_id: str) -> dict[str, Any]:
        """Allow read-only reconciliation through the dispatcher without a handle."""
        try:
            receipt = self._dispatcher_call("observe", attempt_id, command_id=command_id)
        except Exception:
            command = self.ledger.mark_unknown(command_id, "native attempt observation outcome is unknown")
            return self._public_result(command, status="unknown")
        if not isinstance(receipt, dict):
            command = self.ledger.mark_unknown(command_id, "native attempt observation returned no receipt")
            return self._public_result(command, status="unknown")
        persisted = self.ledger.get(command_id)
        if persisted["state"] != "admitted":
            return self._public_result(persisted)
        submitted = self.ledger.mark_submitted(
            command_id, {"kind": "attempt_observation", "attempt_id": attempt_id})
        result = receipt.get("result") if isinstance(receipt.get("result"), dict) else dict(receipt)
        if result.get("status") not in orchid_contract.RESULT_STATES:
            result = {"status": "completed", "attempt_id": attempt_id,
                      "observation": {key: value for key, value in receipt.items()
                                      if key in {"state", "status", "observed", "evidence_ref", "observed_at"}}}
        command = self.ledger.mark_observed(command_id, result)
        return self._public_result(command, status="completed")

    def _external_result(self, command_id: str, project_id: str, route_id: str | None,
                         receipt: Any, *, existing_handle: dict[str, Any] | None = None) -> dict[str, Any]:
        persisted = self.ledger.get(command_id)
        if persisted["state"] != "admitted":
            return self._public_result(persisted)
        if isinstance(receipt, dict) and receipt.get('external_effect') is False:
            rejected = self.ledger.reject(command_id, receipt.get('reason') or 'native operation was rejected before execution')
            return self._public_result(rejected, status='rejected')
        handle = self._handle_from_receipt(receipt) or existing_handle
        task_id = persisted['target_id'] if persisted['action'] in {'task.start', 'task.resume'} else None
        if persisted['action'].startswith('attempt.'):
            with self.store.connect() as db:
                task = db.execute('SELECT job_id FROM attempts WHERE id=?', (persisted['target_id'],)).fetchone()
            task_id = task['job_id'] if task else None
        verified = self._validate_handle(handle, project_id, route_id, task_id=task_id)
        if verified is None:
            command = self.ledger.mark_unknown(command_id, "native callback did not return a verified handle")
            return self._public_result(command, status="unknown")
        submitted = self.ledger.mark_submitted(command_id, verified)
        if persisted['action'] in {'task.start', 'task.resume', 'attempt.observe'}:
            self._attach_attempt_source(project_id, verified)
        state = receipt.get("state") if isinstance(receipt, dict) else None
        observed = receipt.get("observed") if isinstance(receipt, dict) else None
        result = receipt.get("result") if isinstance(receipt, dict) else None
        if (persisted['action'] == 'attempt.observe' or
                state in {"completed", "awaiting_review", "accepted", "rejected", "failed", "cancelled", "canceled"} or isinstance(result, dict)):
            if not isinstance(result, dict):
                result = {"status": "rejected" if state in {"failed", "rejected"} else "completed",
                          "state": state or "completed"}
            elif result.get("status") not in orchid_contract.RESULT_STATES:
                result = {"status": "completed", "observation": result}
            command = self.ledger.mark_observed(command_id, result)
            return self._public_result(command)
        # A verified native submission is accepted; observation is a separate
        # action and no textual "ready" field is treated as completion.
        return self._public_result(submitted, status="accepted")

    def _attach_attempt_source(self, project_id: str, handle: Mapping[str, Any]) -> None:
        """Link only the verified task's native history; failure never retries its turn."""
        if self.native_sources is None:
            return
        runtime = handle['runtime']
        native_id = (handle.get('conversation_id') if runtime == 'antigravity'
                     else handle.get('native_session_id'))
        if not native_id:
            return
        uri = {'codex': 'codex://threads/', 'claude': 'claude://sessions/',
               'antigravity': 'antigravity://conversations/'}[runtime] + native_id
        try:
            with self.store.connect() as db:
                project = db.execute('SELECT generation,owner_session_id FROM prism_projects WHERE id=?',
                                     (project_id,)).fetchone()
                if project is None:
                    return
                if db.execute('''SELECT 1 FROM prism_context_sources
                    WHERE project_id=? AND kind='conversation' AND location=?''',
                    (project_id, uri)).fetchone():
                    return
            issued = self.principals.issue('owner', project_id=project_id,
                generation=project['generation'], session_id=project['owner_session_id'],
                allowed_actions=('source.attach',), ttl=60)
        except (ValueError, OSError, sqlite3.Error):
            return
        try:
            try:
                self.native_sources.attach(project_id, uri, handle['route_id'], issued['token'])
            except (ValueError, OSError, sqlite3.Error):
                pass  # The native effect is saved; source availability remains separately unknown.
        finally:
            try:
                self.principals.revoke(issued['principal']['principal_id'])
            except (ValueError, sqlite3.Error):
                pass

    def _create_task(self, project_id: str, params: Mapping[str, Any], generation: int,
                     request_id: str, *, db=None) -> dict[str, Any]:
        title = params["title"].strip()
        description = params.get("description", title)
        criteria = params.get("criteria", [])
        paths = params.get("paths", [])
        depends_on = params.get("depends_on", [])
        stream_id = params.get("stream_id")
        if stream_id is not None:
            _safe_identifier(stream_id, "stream_id")
        if any(type(value) is not str or not value.strip() for value in criteria + paths + depends_on):
            raise ValueError("task criteria, paths and dependencies must be strings")
        if paths:
            _validate_streams_and_paths([{"id": "task", "responsibility": title, "paths": paths}])

        def write(connection):
            project = self._project(project_id, db=connection)
            if stream_id is not None and connection.execute("SELECT 1 FROM prism_streams WHERE id=? AND project_id=?",
                                                             (stream_id, project_id)).fetchone() is None:
                raise ValueError("stream does not belong to project")
            for dep in depends_on:
                if connection.execute("SELECT 1 FROM prism_tasks WHERE job_id=? AND project_id=?",
                                      (dep, project_id)).fetchone() is None:
                    raise ValueError("task dependency does not belong to project")
            job_key = f"task:{request_id}"
            old = connection.execute("SELECT * FROM jobs WHERE request_key=?", (job_key,)).fetchone()
            if old:
                if old["workspace"] != project["workspace"]:
                    raise ValueError("task request key belongs to another project")
                task = connection.execute("SELECT * FROM prism_tasks WHERE job_id=?", (old["id"],)).fetchone()
                if task is None:
                    raise ValueError("task request key has incomplete project binding")
                return {"id": task["job_id"], "title": task["title"]}
            now = _now()
            job_id = str(uuid.uuid4())
            fingerprint = hashlib.sha256(json.dumps([description, project["workspace"]], separators=(",", ":")).encode()).hexdigest()
            connection.execute(
                "INSERT INTO jobs (id,request_key,fingerprint,task,workspace,state,owner,token,version,created_at,updated_at) "
                "VALUES(?,?,?,?,?,'queued',NULL,NULL,0,?,?)",
                (job_id, job_key, fingerprint, description, project["workspace"], now, now),
            )
            acceptance_hash = _hash({"criteria": criteria, "paths": paths, "depends_on": depends_on})
            connection.execute(
                "INSERT INTO prism_tasks (job_id,project_id,stream_id,title,criteria_json,paths_json,dependencies_json,acceptance_hash,repository_id,created_generation) "
                "VALUES(?,?,?,?,?,?,?,?,NULL,?)",
                (job_id, project_id, stream_id, title, json.dumps(criteria, ensure_ascii=False),
                 json.dumps(paths, ensure_ascii=False), json.dumps(depends_on, ensure_ascii=False), acceptance_hash, generation),
            )
            Store.event(connection, job_id, "queued")
            connection.execute('INSERT INTO prism_project_jobs(project_id,job_id) VALUES(?,?)', (project_id, job_id))
            return {"id": job_id, "title": title}

        if db is not None:
            return write(db)
        with self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            return write(connection)

    def _persist_owner_continue(self, project_id: str, handoff_id: str,
                                handle: Mapping[str, Any], state: str,
                                command_id: str, result: Any = None) -> None:
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT summary_json,sha256,revision FROM prism_context_sources "
                "WHERE project_id=? AND kind='result' AND location=?",
                (project_id, f"handoff:{handoff_id}"),
            ).fetchone()
            summary = _decode_json(row["summary_json"], {}) if row else {}
            if not isinstance(summary, dict):
                summary = {}
            summary.update({"owner_continue_command_id": command_id,
                            "owner_continue_state": state, "owner_continue_observed_at": _now()})
            if result is not None:
                summary["owner_continue_result"] = result
            db.execute(
                "UPDATE prism_context_sources SET native_handle_json=?,summary_json=?,observed_at=? "
                "WHERE project_id=? AND kind='result' AND location=?",
                (json.dumps(dict(handle), sort_keys=True, separators=(",", ":")),
                 json.dumps(summary, sort_keys=True, ensure_ascii=False, separators=(",", ":")), _now(),
                 project_id, f"handoff:{handoff_id}"),
            )

    def _refresh_owner_continue(self, command_id: str, command: Mapping[str, Any] | None = None):
        command = command or self.ledger.get(command_id)
        if command.get("action") != "owner.continue" or command.get("state") != "submitted":
            return self._public_result(command)
        handoff_id = command["target_id"]
        with self.store.connect() as db:
            row = db.execute(
                "SELECT native_handle_json,summary_json FROM prism_context_sources "
                "WHERE project_id=? AND kind='result' AND location=?",
                (command["project_id"], f"handoff:{handoff_id}"),
            ).fetchone()
        if row is None:
            return self._public_result(command, status="unknown", safe_reason="owner continuation handle is missing")
        handle = _decode_json(row["native_handle_json"], None)
        summary = _decode_json(row["summary_json"], {})
        if not isinstance(handle, dict) or not isinstance(summary, dict):
            return self._public_result(command, status="unknown", safe_reason="owner continuation evidence is invalid")
        try:
            runtime = self._runtime(summary["route_id"])
            observed = runtime.observe(handle)
        except Exception:
            return self._public_result(command, status="accepted")
        state = observed.get("state") if isinstance(observed, dict) else None
        if not isinstance(state, str) or state.casefold() not in {"completed", "awaiting_review", "success", "accepted", "failed", "cancelled", "canceled"}:
            return self._public_result(command, status="accepted")
        if state.casefold() in {"failed", "cancelled", "canceled"}:
            result = {"status": "rejected", "safe_reason": "owner continuation did not complete"}
        else:
            try:
                result = runtime.result(handle)
            except Exception:
                return self._public_result(command, status="accepted")
            if not isinstance(result, dict):
                return self._public_result(command, status="accepted")
            result = {"status": "completed", "result": result.get("output", result.get("result", result))}
        self._persist_owner_continue(command["project_id"], handoff_id, handle,
                                     "observed", command_id, result)
        return self._public_result(self.ledger.mark_observed(command_id, result))

    def _owner_continue(self, command_id: str, project_id: str,
                        params: Mapping[str, Any], principal: Mapping[str, Any]) -> dict[str, Any]:
        handoff_id = _safe_identifier(params["handoff_id"], "handoff_id")
        with self.store.connect() as db:
            handoff = db.execute(
                "SELECT * FROM prism_handoffs WHERE id=? AND project_id=?", (handoff_id, project_id)
            ).fetchone()
            if handoff is None or handoff["state"] != "committed":
                raise ValueError("activated owner handoff is required")
            project = self._project(project_id, db=db)
            if principal.get("role") == "owner":
                if principal.get("generation") != project["generation"] \
                        or principal.get("session_id") != project["owner_session_id"]:
                    raise ValueError("current activated owner authority is required")
            elif principal.get("role") != "operator":
                raise ValueError("owner or operator authority is required")
            source = db.execute(
                "SELECT native_handle_json,summary_json FROM prism_context_sources "
                "WHERE project_id=? AND kind='result' AND location=?",
                (project_id, f"handoff:{handoff_id}"),
            ).fetchone()
            if source is None:
                raise ValueError("activated owner native handle is missing")
            handle = _decode_json(source["native_handle_json"], None)
            summary = _decode_json(source["summary_json"], {})
            readiness = summary.get("readiness") if isinstance(summary, dict) else None
            preparation_id = readiness.get("candidate_principal") if isinstance(readiness, dict) else None
            if not isinstance(handle, dict) or not isinstance(preparation_id, str):
                raise ValueError("activated owner readiness is incomplete")
            if self._candidate_id(handle) != handoff["candidate_session_id"] \
                    or handoff["candidate_session_id"] != project["owner_session_id"]:
                raise ValueError("activated owner native handle mismatch")
            principal_row = db.execute(
                "SELECT role,project_id,generation,session_id,revoked FROM prism_principals WHERE id=?",
                (preparation_id,),
            ).fetchone()
            if (principal_row is None or principal_row["role"] != "owner"
                    or principal_row["project_id"] != project_id
                    or principal_row["generation"] != project["generation"]
                    or principal_row["session_id"] != project["owner_session_id"]
                    or principal_row["revoked"]):
                raise ValueError("promoted owner preparation principal is invalid")
        verified = self._validate_handle(handle, project_id, handoff["target_route_id"])
        if verified is None:
            raise ValueError("activated owner handle failed integrity validation")
        principal_file = self.state_dir / "principals" / f"{handoff_id}.json"
        if (not principal_file.is_file() or principal_file.is_symlink()
                or principal_file.resolve() != principal_file):
            raise ValueError("promoted owner principal file is unavailable")
        promoted_token = principal_file.read_text(encoding="utf-8").strip()
        promoted = self.principals.authenticate(promoted_token)
        if (promoted["role"] != "owner" or promoted["principal_id"] != preparation_id
                or promoted["project_id"] != project_id
                or promoted["generation"] != project["generation"]
                or promoted["session_id"] != project["owner_session_id"]):
            raise ValueError("promoted owner credential is invalid")
        with self.store.connect() as db:
            overlap = db.execute(
                "SELECT 1 FROM external_commands WHERE project_id=? AND state IN ('admitted','submitted') "
                "AND action='owner.continue' AND id<>? LIMIT 1", (project_id, command_id),
            ).fetchone()
        if overlap is not None:
            raise ValueError("another owner continuation is already active")
        context = self.context.packet(project_id)
        prompt = json.dumps({"project_id": project_id, "handoff_id": handoff_id,
                             "context_packet": context, "prompt": params["prompt"]},
                            sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        packet = {"command_id": command_id, "attempt_id": handoff_id,
                  "workspace": project["workspace"], "prompt": prompt,
                  "read_only": bool(handle.get("read_only", True)), "principal_file": str(principal_file)}
        try:
            runtime = self._runtime(handoff["target_route_id"])
            receipt = runtime.resume(verified, packet)
        except DispatchRejected as error:
            rejected = self.ledger.reject(command_id, getattr(error, "reason", str(error)))
            return self._public_result(rejected, status="rejected")
        except Exception:
            unknown = self.ledger.mark_unknown(command_id, "owner continuation outcome is unknown")
            return self._public_result(unknown, status="unknown")
        result = self._external_result(command_id, project_id, handoff["target_route_id"], receipt)
        state = self.ledger.get(command_id)["state"]
        self._persist_owner_continue(project_id, handoff_id, self._handle_from_receipt(receipt) or verified,
                                     state, command_id, receipt.get("result") if isinstance(receipt, dict) else None)
        return result

    def _runtime(self, route_id: str):
        if self.runtime_factory is None:
            raise ValueError(UNAVAILABLE_REASONS["runtime"])
        runtime = self.runtime_factory(route_id)
        if runtime is None:
            raise ValueError("requested runtime route is unavailable")
        return runtime

    def _peer_route(self, project_id: str, route_id: str, model: str) -> dict[str, Any]:
        if self.route_selector is None:
            raise ValueError('verified native peer routing is unavailable')
        decision = self.route_selector(project_id, None)
        candidates = decision.get('candidates', []) if isinstance(decision, Mapping) else []
        eligible = next((row for row in candidates if isinstance(row, Mapping)
                         and row.get('id') == route_id and row.get('model') == model), None)
        configured = next((row for row in self._routes() if row.get('id') == route_id), None)
        if (eligible is None or configured is None or configured.get('model') != model
                or configured.get('enabled') is not True or configured.get('trusted') is not True
                or configured.get('autostart_allowed') is False):
            raise ValueError('requested peer route/model is unavailable under current policy')
        return dict(configured)

    @staticmethod
    def _peer_pool_key(route: Mapping[str, Any]) -> str:
        provider = route.get('provider') or route.get('runtime') or 'unknown'
        pool = route.get('account_pool_id')
        scope = f'{provider}:{pool if isinstance(pool, str) and pool else "unknown"}'
        return hashlib.sha256(scope.encode('utf-8')).hexdigest()

    def _peer_previous_handle(self, project_id: str, round_id: str,
                              route_id: str, model: str) -> dict[str, Any] | None:
        with self.store.connect() as db:
            rows = db.execute("SELECT handle_json FROM external_commands WHERE project_id=? "
                "AND target_id=? AND action='peer.ask' AND state IN ('observed','reconciled') "
                "ORDER BY created_at DESC,id DESC", (project_id, round_id)).fetchall()
            for row in rows:
                handle = _decode_json(row['handle_json'], None)
                if isinstance(handle, dict):
                    bound = db.execute('''SELECT handle_json,active_attempt_id FROM native_sessions
                        WHERE runtime=? AND profile=? AND native_session_id=?''',
                        (handle.get('runtime'), handle.get('profile'), handle.get('native_session_id'))).fetchone()
                    if bound is not None and bound['active_attempt_id'] is None:
                        latest = _decode_json(bound['handle_json'], None)
                        execution_key = {'codex': 'turn_id', 'claude': 'execution_id',
                                         'antigravity': 'run_id'}.get(handle.get('runtime'))
                        if (isinstance(latest, dict) and latest.get('route_id') == handle.get('route_id')
                                and execution_key and handle.get(execution_key)
                                and latest.get(execution_key) == handle.get(execution_key)):
                            handle = latest
                if (not isinstance(handle, dict) or handle.get('route_id') != route_id
                        or handle.get('requested_model') != model
                        or handle.get('observed_model') != model or handle.get('read_only') is not True
                        or self._validate_handle(handle, project_id, route_id) is None):
                    continue
                busy = db.execute('''SELECT active_attempt_id FROM native_sessions
                    WHERE runtime=? AND profile=? AND native_session_id=?''',
                    (handle['runtime'], handle['profile'], handle['native_session_id'])).fetchone()
                if busy is not None and busy['active_attempt_id'] is not None:
                    raise ValueError('exact peer native session is busy')
                return handle
        return None

    def _peer_resume_origin(self, project_id: str, round_id: str,
                            command_id: str, submitted_handle: Mapping[str, Any]) -> dict[str, Any] | None:
        with self.store.connect() as db:
            rows = db.execute("SELECT handle_json FROM external_commands WHERE project_id=? "
                "AND target_id=? AND action='peer.ask' AND id<>? "
                "AND state IN ('observed','reconciled') ORDER BY created_at DESC,id DESC",
                (project_id, round_id, command_id)).fetchall()
        for row in rows:
            old = _decode_json(row['handle_json'], None)
            if (isinstance(old, dict) and old.get('runtime') == submitted_handle.get('runtime')
                    and old.get('route_id') == submitted_handle.get('route_id')
                    and old.get('profile') == submitted_handle.get('profile')
                    and old.get('native_session_id') == submitted_handle.get('native_session_id')):
                return dict(submitted_handle)
        return None

    def _finish_peer_session(self, command_id: str, handle: Mapping[str, Any]) -> None:
        try:
            self.native_sessions.release_conversation(command_id)
            self.native_sessions.bind(handle)
        except (ValueError, sqlite3.Error):
            command = self.ledger.get(command_id)
            with self.store.connect() as db:
                project = self._project(command['project_id'], db=db)
                self._insert_project_event(db, command['project_id'], 'peer', command_id,
                    'peer.session.continuity_unverified', command['principal_id'],
                    project['generation'], project['revision'], {'reason': 'exact native session lease could not be finalized'})

    def _accepted_review(self, project_id: str, task_id: str, fingerprint: str | None = None) -> bool:
        with self.store.connect() as db:
            member = db.execute('SELECT 1 FROM prism_tasks WHERE job_id=? AND project_id=?',
                                (task_id, project_id)).fetchone()
        if member is None:
            return False
        from review import Reviews
        status = Reviews(self.store, 'prism-review-status-reader-' * 2).review_status(task_id)
        return (isinstance(status, dict) and status.get('valid') is True
                and status.get('decision') == 'accepted'
                and (fingerprint is None or status.get('fingerprint') == fingerprint))

    @staticmethod
    def _accepted_review_record(db, project_id: str, task_id: str, fingerprint: str) -> bool:
        row = db.execute('''SELECT j.state,j.version,r.job_version,r.decision,r.fingerprint
            FROM prism_tasks t JOIN jobs j ON j.id=t.job_id
            JOIN reviews r ON r.job_id=t.job_id
            WHERE t.project_id=? AND t.job_id=?
            ORDER BY r.created_at DESC,r.id DESC LIMIT 1''', (project_id, task_id)).fetchone()
        return (row is not None and row['state'] == 'accepted' and row['decision'] == 'accepted'
                and row['version'] == row['job_version'] + 1 and row['fingerprint'] == fingerprint)

    @staticmethod
    def _paths_in_scope(paths: Any, allowed: Any) -> bool:
        return (type(paths) is list and type(allowed) is list
                and all(type(path) is str for path in paths)
                and all(type(root) is str for root in allowed)
                and all(any(path == root or path.startswith(root + '/') for root in allowed)
                        for path in paths))

    def _validated_next_wave(self, project_id: str, params: Mapping[str, Any], *, db=None,
                             admitted=False) -> list[dict[str, Any]]:
        if db is None:
            with self.store.connect() as connection:
                return self._validated_next_wave(project_id, params, db=connection, admitted=admitted)
        project = self._project(project_id, db=db)
        peer_round = self.deliberations.get(project_id, params['round_id'])
        reviewed = peer_round['reviewed_tasks']
        if (peer_round['state'] != 'decided' or not reviewed
                or peer_round['owner_generation'] != project['generation']
                or peer_round['owner_session_id'] != project['owner_session_id']
                or not project['goal'].strip()):
            raise ValueError('current reviewed owner decision and project goal required')
        if not all(item['task_id'] in peer_round['decision_sources'] and
                   (self._accepted_review_record(db, project_id, item['task_id'], item['fingerprint'])
                    if admitted else self._accepted_review(project_id, item['task_id'], item['fingerprint']))
                   for item in reviewed):
            raise ValueError('next wave requires current accepted review evidence')
        policy = _decode_json(project['policy_json'], {})
        autonomy = policy.get('autonomy', {}) if isinstance(policy, dict) else {}
        if not isinstance(autonomy, dict) or autonomy.get('enabled') is not True or project['queue_paused']:
            raise ValueError('bounded project autonomy is not enabled')
        limit = autonomy.get('max_tasks_per_wave', 5)
        max_waves = autonomy.get('max_waves', 10)
        if (type(limit) is not int or not 1 <= limit <= 20 or
                type(max_waves) is not int or not 1 <= max_waves <= 100 or
                len(params['tasks']) > limit):
            raise ValueError('next wave exceeds configured limits')
        used = db.execute("SELECT count(*) FROM external_commands WHERE project_id=? AND action='wave.next' "
            "AND state IN ('admitted','submitted','observed','unknown','reconciled')",
            (project_id,)).fetchone()[0]
        limit_reached = used >= max_waves + (1 if admitted else 0)
        if limit_reached:
            raise ValueError('project wave limit reached')
        allowed_paths = autonomy.get('allowed_paths', [])
        if (type(allowed_paths) is not list or len(allowed_paths) > 200
                or any(type(path) is not str for path in allowed_paths)):
            raise ValueError('invalid autonomous write scope')
        if allowed_paths:
            _validate_streams_and_paths([{'id': 'allowed', 'responsibility': 'allowed',
                                         'paths': allowed_paths}])
        reviewed_ids = {item['task_id'] for item in reviewed}
        tasks = [dict(task) for task in params['tasks']]
        proposed = []
        for index, task in enumerate(tasks):
            paths = task.get('paths', [])
            if not self._paths_in_scope(paths, allowed_paths):
                raise ValueError('next wave path exceeds saved write scope')
            dependencies = task.get('depends_on', [])
            if not dependencies or any(dependency not in reviewed_ids for dependency in dependencies):
                raise ValueError('next wave dependency lacks reviewed evidence')
            proposed.append({'id': f'next-{index}', 'responsibility': task['title'], 'paths': paths})
        active = db.execute("SELECT t.job_id,t.title,t.paths_json FROM prism_tasks t JOIN jobs j ON j.id=t.job_id "
            "WHERE t.project_id=? AND j.state NOT IN ('accepted','rejected','failed','cancelled')",
            (project_id,)).fetchall()
        claimed = [{'id': row['job_id'], 'responsibility': row['title'],
                    'paths': _decode_json(row['paths_json'], [])} for row in active]
        _validate_streams_and_paths([*claimed, *proposed])
        return tasks

    def _wave_task_ids(self, project_id: str, wave_operation_id: str) -> list[str]:
        command = self.ledger.get(wave_operation_id)
        if (command['project_id'] != project_id or command['action'] != 'wave.next'
                or command['state'] not in {'observed', 'reconciled'}
                or not isinstance(command.get('result'), dict)):
            raise ValueError('reviewed wave creation is not complete')
        task_ids = command['result'].get('task_ids')
        if (type(task_ids) is not list or not task_ids or len(task_ids) > 20
                or any(type(task_id) is not str for task_id in task_ids)
                or len(set(task_ids)) != len(task_ids)):
            raise ValueError('reviewed wave has no exact tasks')
        with self.store.connect() as db:
            if any(db.execute('SELECT 1 FROM prism_tasks WHERE job_id=? AND project_id=?',
                              (task_id, project_id)).fetchone() is None for task_id in task_ids):
                raise ValueError('reviewed wave task binding changed')
        return task_ids

    def _wave_dispatch_ready(self, project_id: str, wave_operation_id: str) -> list[str]:
        task_ids = self._wave_task_ids(project_id, wave_operation_id)
        wave = self.ledger.get(wave_operation_id)
        peer_round = self.deliberations.get(project_id, wave['target_id'])
        if peer_round['state'] != 'decided' or not peer_round['reviewed_tasks']:
            raise ValueError('reviewed peer decision is unavailable')
        if not all(self._accepted_review(project_id, item['task_id'], item['fingerprint'])
                   for item in peer_round['reviewed_tasks']):
            raise ValueError('reviewed worker evidence changed before dispatch')
        with self.store.connect() as db:
            project = self._project(project_id, db=db)
            policy = _decode_json(project['policy_json'], {})
            autonomy = policy.get('autonomy', {}) if isinstance(policy, dict) else {}
            if not isinstance(autonomy, dict) or autonomy.get('enabled') is not True or project['queue_paused']:
                raise ValueError('bounded project autonomy is paused or disabled')
            allowed = autonomy.get('allowed_paths', [])
            if type(allowed) is not list:
                raise ValueError('autonomous write scope is invalid')
            for task_id in task_ids:
                task = db.execute('SELECT paths_json,dependencies_json FROM prism_tasks WHERE job_id=?',
                                  (task_id,)).fetchone()
                paths = _decode_json(task['paths_json'], [])
                dependencies = _decode_json(task['dependencies_json'], [])
                reviewed_ids = {item['task_id'] for item in peer_round['reviewed_tasks']}
                if (not self._paths_in_scope(paths, allowed) or not isinstance(dependencies, list)
                        or not dependencies or any(item not in reviewed_ids for item in dependencies)):
                    raise ValueError('wave task exceeds current reviewed scope')
        return task_ids

    @staticmethod
    def _peer_final_text(receipt: Mapping[str, Any]) -> str | None:
        output = receipt.get('output')
        if isinstance(output, Mapping):
            output = output.get('output')
        return output.strip() if type(output) is str and output.strip() else None

    def _peer_native_result(self, command_id: str, project_id: str, round_id: str,
                            route_id: str, model: str, receipt: Any,
                            previous_handle: Mapping[str, Any] | None = None) -> dict[str, Any]:
        prior = self.ledger.get(command_id)
        if isinstance(receipt, Mapping) and receipt.get('external_effect') is False:
            if prior['state'] == 'admitted':
                rejected = self.ledger.reject(command_id,
                    receipt.get('reason') or 'native peer request was rejected before execution')
                if previous_handle is not None:
                    self._finish_peer_session(command_id, previous_handle)
                return self._public_result(rejected, status='rejected')
            if prior['state'] == 'submitted':
                rejected = self.ledger.mark_observed(command_id, {'status': 'rejected',
                    'reason': receipt.get('reason') or 'native peer request was rejected before execution'})
                if previous_handle is not None:
                    self._finish_peer_session(command_id, previous_handle)
                return self._public_result(rejected, status='rejected')
            return self._public_result(prior)
        handle = self._handle_from_receipt(receipt)
        verified = self._validate_handle(handle, project_id, route_id)
        if (verified is None or verified.get('requested_model') != model
                or verified.get('observed_model') not in (None, model)
                or verified.get('read_only') is not True):
            command = (self.ledger.mark_unknown(command_id,
                'exact peer native handle or model is unverified') if prior['state'] in {'admitted', 'submitted'}
                else prior)
            return self._public_result(command, status='unknown')
        if previous_handle is not None and not resume_identity_changed(verified['runtime'], previous_handle, verified):
            command = (self.ledger.mark_unknown(command_id,
                'peer resume did not prove a new native execution') if prior['state'] in {'admitted', 'submitted'}
                else prior)
            return self._public_result(command, status='unknown')
        if prior['state'] == 'admitted' or previous_handle is not None:
            try:
                self.native_sessions.reserve_conversation(verified, command_id)
            except (ValueError, sqlite3.Error):
                command = (self.ledger.mark_unknown(command_id,
                    'exact peer native session reservation is uncertain')
                    if prior['state'] in {'admitted', 'submitted'} else prior)
                return self._public_result(command, status='unknown')
        command = (self.ledger.mark_submitted(command_id, verified)
                   if prior['state'] == 'admitted' else prior)
        state = receipt.get('state') if isinstance(receipt, Mapping) else None
        if state in {'failed', 'rejected', 'cancelled', 'canceled'}:
            if receipt.get('observed') is not True:
                command = (self.ledger.mark_unknown(command_id, 'peer failure has no native observation')
                           if command['state'] == 'submitted' else command)
                return self._public_result(command, status='unknown')
            result = {'status': 'rejected', 'state': state}
            command = (self.ledger.reconcile(command_id, result) if command['state'] == 'unknown'
                       else self.ledger.mark_observed(command_id, result))
            self._finish_peer_session(command_id, verified)
            return self._public_result(command, status='rejected')
        if state not in {'awaiting_review', 'completed', 'accepted'}:
            return self._public_result(command, status='unknown' if command['state'] == 'unknown' else 'accepted')
        answer = self._peer_final_text(receipt) if receipt.get('observed') is True else None
        if answer is None or verified.get('observed_model') != model:
            command = (self.ledger.mark_unknown(command_id,
                'peer answer or observed model is unavailable') if command['state'] == 'submitted'
                else command)
            return self._public_result(command, status='unknown')
        native_id = verified['native_session_id']
        uri = verified.get('source_uri') or {
            'codex': f'codex://threads/{native_id}',
            'claude': f'claude://sessions/{native_id}',
            'antigravity': f'antigravity://conversations/{verified.get("conversation_id") or native_id}',
        }[verified['runtime']]
        try:
            peer_round = self.deliberations.get(project_id, round_id)
            kind = 'proposal' if peer_round['state'] == 'collecting' else 'challenge'
            evidence_refs = [uri, *(item['task_id'] for item in peer_round['reviewed_tasks'])]
            self.deliberations.record(round_id, native_id, kind, answer, evidence_refs, {
                'route_id': route_id, 'requested_model': model, 'observed_model': model,
                'native_session_id': native_id, 'source_ref': uri}, 'native:' + command_id)
        except (ValueError, KeyError, sqlite3.Error):
            command = (self.ledger.mark_unknown(command_id,
                'observed peer answer could not be linked to the decision round')
                if command['state'] == 'submitted' else command)
            return self._public_result(command, status='unknown')
        result = {'status': 'completed', 'round_id': round_id,
                  'source_uri': uri, 'evidence_ref': receipt.get('evidence_ref')}
        command = (self.ledger.reconcile(command_id, result) if command['state'] == 'unknown'
                   else self.ledger.mark_observed(command_id, result))
        self._finish_peer_session(command_id, verified)
        return self._public_result(command, status='completed')

    def _github_call(self, action: str, project_id: str, params: Mapping[str, Any], command_id: str | None = None):
        if self.github_factory is None:
            raise ValueError(UNAVAILABLE_REASONS["github"])
        try:
            lifecycle = self.github_factory(project_id)
        except TypeError:
            lifecycle = self.github_factory()
        if action == "github.sync":
            method_name, args = "sync", (params["repository_id"],)
        elif action == "github.worktree":
            method_name, args = "prepare_worktree", (project_id, params["task_id"], params["repository_id"])
        else:
            with self.store.connect() as db:
                project = self._project(project_id, db=db)
                policy = _decode_json(project["policy_json"], {})
                if not isinstance(policy, dict):
                    policy = {}
                policy.update({"action": action, "target_id": self._target(action, params, project_id)})
                if command_id is not None:
                    policy["command_admission"] = {"command_id": command_id}
                if action in _TASK_GITHUB_ACTIONS:
                    task = db.execute("SELECT * FROM prism_tasks WHERE project_id=? AND job_id=?",
                                      (project_id, params["task_id"])).fetchone()
                    if task is None:
                        raise ValueError("GitHub task does not belong to project")
                    binding = db.execute("SELECT id FROM prism_github_bindings WHERE project_id=? AND repository_id=? AND job_id=?",
                                         (project_id, params["repository_id"], params["task_id"])).fetchone()
                    if binding is None:
                        raise ValueError("GitHub task binding is not persisted")
                    binding_id = binding["id"]
                    policy["target_id"] = binding_id
                    if action == "github.draft":
                        method_name, args = "create_draft", (binding_id, task["title"], task["task"], policy)
                    elif action == "github.commit":
                        method_name, args = "commit_task", (binding_id, params["message"], policy)
                    elif action == "github.merge":
                        policy["review_fingerprint"] = params["review_fingerprint"]
                        if params.get("merge_method") is not None:
                            policy["merge_method"] = params["merge_method"]
                        method_name, args = "merge", (binding_id, policy)
                    else:
                        method_name, args = "release", (binding_id, params["tag"], params["title"], params["notes"], policy)
                elif action == "github.initialize":
                    workspace = project["workspace"]
                    if "selected_paths" not in params:
                        raise ValueError("selected_paths are required for repository initialization")
                    if params.get("message") is not None:
                        policy["message"] = params["message"]
                    method_name, args = "initialize_repository", (project_id, workspace, params["selected_paths"], policy)
                else:
                    raise ValueError(f"unsupported GitHub action: {action}")
        method = getattr(lifecycle, method_name, None)
        if not callable(method):
            raise ValueError(f"GitHub lifecycle does not implement {method_name}")
        return method(*args)

    def _current_source_revision(self, project_id: str) -> str:
        """Bind readiness to Git-visible files or a bounded non-Git tree."""
        base = self.context.source_revision(project_id)
        project = self._project(project_id)
        root = Path(project["workspace"])
        digest = hashlib.sha256(base.encode("utf-8"))
        if not root.is_dir():
            return f"{base}:unavailable"
        git_dir = root / ".git"
        files: list[Path] = []
        git_inventory = git_dir.exists()
        if git_inventory:
            try:
                probe = subprocess.run(
                    ["git", "--no-optional-locks", "-C", str(root), "ls-files", "-co", "--exclude-standard", "-z"],
                    capture_output=True, timeout=15, check=False,
                )
            except (OSError, subprocess.SubprocessError) as error:
                raise ValueError("Git file inventory is unavailable") from error
            if probe.returncode != 0 or len(probe.stdout or b"") > 4 * 1024 * 1024:
                raise ValueError("Git file inventory is unavailable or too large")
            for raw in (probe.stdout or b"").split(b"\0"):
                if raw:
                    path = root / raw.decode("utf-8", "surrogateescape")
                    if path.is_file() and not path.is_symlink():
                        files.append(path)
        else:
            total = 0
            for directory, directories, names in os.walk(root, followlinks=False):
                directories[:] = sorted(directories)
                for name in sorted(names):
                    path = Path(directory) / name
                    if path.is_symlink() or not path.is_file():
                        continue
                    files.append(path)
                    total += 1
                    if total > 4096:
                        raise ValueError("non-Git workspace is too large to verify")
        for path in sorted(files, key=lambda value: str(value)):
            stat = path.stat()
            relative = str(path.relative_to(root))
            digest.update(relative.encode("utf-8", "surrogateescape"))
            digest.update(f":{stat.st_size}:{stat.st_mtime_ns}".encode("ascii"))
            if stat.st_size <= 4 * 1024 * 1024:
                digest.update(path.read_bytes())
            else:
                if not git_inventory:
                    raise ValueError("non-Git large file cannot be fully verified")
                hashed = subprocess.run(
                    ["git", "--no-optional-locks", "-C", str(root), "hash-object", "--no-filters", str(path.relative_to(root))],
                    capture_output=True, text=True, timeout=15, check=False,
                )
                if hashed.returncode != 0 or not hashed.stdout.strip():
                    raise ValueError("Git file hash is unavailable")
                digest.update(b"git-hash\0" + hashed.stdout.strip().encode("ascii"))
        return f"{base}:{digest.hexdigest()}"

    def _write_preparation_principal(self, handoff_id: str, token: str) -> str:
        root = self.state_dir / "principals"
        if root.exists() and (root.is_symlink() or os.path.realpath(root) != str(root)):
            raise ValueError("preparation principal directory is not canonical")
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(root, 0o700)
        path = root / f"{handoff_id}.json"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            fd = os.open(path, flags, 0o600)
        except FileExistsError:
            raise ValueError("preparation principal already exists")
        try:
            os.write(fd, token.encode("utf-8"))
        finally:
            os.close(fd)
        os.chmod(path, 0o600)
        return str(path)

    @staticmethod
    def _readiness_prompt(handoff: Mapping[str, Any], source_revision: str) -> str:
        challenge = {
            "protocol": "prism.successor.readiness.v1",
            "handoff_id": handoff["id"],
            "project_id": handoff["project_id"],
            "packet_hash": handoff["packet_hash"],
            "source_revision": source_revision,
            "goal": handoff["packet"]["goal"],
            "read_only": True,
        }
        return (
            "Perform one read-only successor readiness challenge. Do not edit files, start workers, "
            "or change project state. First call prism_project for the exact project_id in the challenge "
            "through the scoped MCP context, then return a JSON object containing the exact challenge fields "
            "packet_hash, source_revision, goal, read_only=true, and context_read with the returned "
            "project_id, generation, revision, goal, and packet_hash.\n"
            + json.dumps({"challenge": challenge, "context_packet": handoff["packet"]},
                         sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        )

    def _persist_handoff_observation(self, project_id: str, handoff_id: str,
                                     handle: Mapping[str, Any], summary: Mapping[str, Any],
                                     packet_hash: str, source_revision: str) -> None:
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "INSERT INTO prism_context_sources "
                "(id,project_id,kind,location,native_handle_json,sha256,revision,availability,summary_json,observed_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(project_id,kind,location) DO UPDATE SET native_handle_json=excluded.native_handle_json,"
                "sha256=excluded.sha256,revision=excluded.revision,availability=excluded.availability,"
                "summary_json=excluded.summary_json,observed_at=excluded.observed_at",
                (str(uuid.uuid5(uuid.NAMESPACE_URL, f"handoff:{handoff_id}")), project_id, "result",
                 f"handoff:{handoff_id}", json.dumps(handle, sort_keys=True, separators=(",", ":")),
                 packet_hash, source_revision, "available",
                 json.dumps(dict(summary), sort_keys=True, ensure_ascii=False, separators=(",", ":")), _now()),
            )

    def _pending_handoff(self, command: Mapping[str, Any]) -> dict[str, Any] | None:
        with self.store.connect() as db:
            rows = db.execute(
                "SELECT * FROM prism_context_sources WHERE project_id=? AND kind='result'",
                (command["project_id"],),
            ).fetchall()
        for row in rows:
            summary = _decode_json(row["summary_json"], {})
            if not isinstance(summary, dict) or summary.get("command_id") != command["command_id"]:
                continue
            handle = _decode_json(row["native_handle_json"], None)
            if not isinstance(handle, dict):
                return None
            return {"row": row, "summary": summary, "handle": handle,
                    "handoff_id": summary.get("handoff_id")}
        return None

    def _native_journal(self, command_id: str, route_id: str) -> dict[str, Any] | None:
        candidates = [self.state_dir / "native-commands" / f"{command_id}.json"]
        configured = self.routes() if callable(self.routes) else self.routes
        entries = configured.values() if isinstance(configured, Mapping) else (configured or [])
        for route in entries:
            if isinstance(route, Mapping) and route.get("id") == route_id and route.get("state_dir"):
                candidates.append(Path(route["state_dir"]) / "native-commands" / f"{command_id}.json")
        for path in candidates:
            try:
                if path.is_symlink() or path.resolve() != path or not path.is_file() or path.stat().st_size > 1024 * 1024:
                    continue
                info = path.stat()
                if info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_mode & 0o077:
                    continue
                value = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                continue
            if isinstance(value, dict) and value.get("command_id") == command_id:
                return value
        return None

    def _recover_pending_handoff(self, command: Mapping[str, Any]) -> dict[str, Any] | None:
        if command.get("action") != "handoff.prepare" or command.get("state") != "unknown":
            return None
        with self.store.connect() as db:
            handoff = db.execute(
                "SELECT * FROM prism_handoffs WHERE project_id=? AND request_id=? LIMIT 1",
                (command["project_id"], command["request_key"]),
            ).fetchone()
            if handoff is None or handoff["state"] != "prepared":
                return None
            project = self._project(command["project_id"], db=db)
            preparation = db.execute(
                "SELECT id FROM prism_principals WHERE project_id=? AND role='worker' AND generation=? AND session_id=? "
                "ORDER BY expires_at DESC LIMIT 1",
                (command["project_id"], handoff["from_generation"], f"prep-{handoff['id']}"),
            ).fetchone()
        journal = self._native_journal(command["command_id"], handoff["target_route_id"])
        if journal is None or journal.get("route_id") != handoff["target_route_id"]:
            return None
        if journal.get("workspace") != project["workspace"] or not isinstance(journal.get("handle"), dict):
            return None
        handle = self._validate_handle(journal["handle"], command["project_id"], handoff["target_route_id"])
        if handle is None or preparation is None:
            return None
        context = json.loads(handoff["packet_json"])
        source_revision = self._current_source_revision(command["project_id"])
        summary = {
            "state": "pending", "recovered": True, "command_id": command["command_id"],
            "handoff_id": handoff["id"], "route_id": handoff["target_route_id"],
            "packet_hash": handoff["packet_hash"], "source_revision": source_revision,
            "workspace": project["workspace"], "goal": context.get("goal", ""),
            "candidate_principal": preparation["id"], "journal_phase": journal.get("phase"),
            "observed_at": _now(),
        }
        self._persist_handoff_observation(command["project_id"], handoff["id"], handle,
                                          summary, handoff["packet_hash"], source_revision)
        return {"summary": summary, "handle": handle, "handoff_id": handoff["id"],
                "command": command}

    @staticmethod
    def _terminal_state(value: Any) -> bool:
        return isinstance(value, str) and value.casefold() in {
            "completed", "awaiting_review", "success", "succeeded", "finished", "accepted",
        }

    @staticmethod
    def _probe_id(handle: Mapping[str, Any]) -> str | None:
        # Session/thread IDs identify the reusable conversation, not the
        # read-only turn. A readiness proof needs the actual turn/run/execution.
        for field in ("turn_id", "execution_id", "run_id"):
            value = handle.get(field)
            if isinstance(value, str) and value.strip():
                return value
        return None

    def _candidate_id(self, handle: Mapping[str, Any]) -> str | None:
        for field in ("native_session_id", "thread_id", "run_id", "execution_id"):
            value = handle.get(field)
            if isinstance(value, str) and value.strip():
                return value
        return None

    def _readiness_proof(self, receipt: Mapping[str, Any], pending: Mapping[str, Any],
                         source_revision: str, project: Mapping[str, Any]) -> dict[str, Any] | None:
        output = receipt.get("output")
        if output is None:
            output = receipt.get("result")
        if isinstance(output, dict) and isinstance(output.get("output"), dict):
            output = output["output"]
        if isinstance(output, str):
            raw = output.strip()
            if raw.startswith('```'):
                lines = raw.splitlines()
                if len(lines) < 3 or lines[0].lower() not in {'```', '```json'} or lines[-1] != '```':
                    return None
                raw = '\n'.join(lines[1:-1])
            try:
                output = _bounded(json.loads(raw), 'readiness proof', public=False)
            except (ValueError, TypeError):
                return None
        if not isinstance(output, dict):
            return None
        proof = output.get("proof") if isinstance(output.get("proof"), dict) else output
        expected = pending["summary"]
        proof_source = proof.get("source_revision", proof.get("source_commit"))
        context_read = proof.get("context_read")
        if not isinstance(context_read, dict):
            return None
        current_context = self.context.packet(project['id'])
        current_context.pop('packet_hash', None)
        with self.store.connect() as db:
            frozen_row = db.execute('SELECT packet_json FROM prism_handoffs WHERE id=? AND project_id=?',
                                    (pending['handoff_id'], project['id'])).fetchone()
        if frozen_row is None:
            return None
        frozen = json.loads(frozen_row['packet_json'])
        context_unchanged = _hash(current_context) == _hash({key: frozen.get(key) for key in current_context})
        if (proof.get("packet_hash") != expected.get("packet_hash")
                or proof_source != source_revision
                or proof.get("goal") != expected.get("goal")
                or proof.get("read_only") is not True
                or context_read.get("project_id") != project["id"]
                or context_read.get("generation") != project["generation"]
                or type(context_read.get('revision')) is not int
                or not 0 <= context_read['revision'] <= project['revision']
                or not context_unchanged
                or context_read.get("goal") != project["goal"]
                or context_read.get("packet_hash") != expected.get("packet_hash")):
            return None
        return proof

    def _context_read_verified(self, project_id: str, handoff_id: str,
                               principal_id: str, project: Mapping[str, Any],
                               packet_hash: str) -> bool:
        with self.store.connect() as db:
            rows = db.execute(
                "SELECT payload_json,generation,revision FROM prism_project_events "
                "WHERE project_id=? AND object_type='context' AND object_id=? "
                "AND event_type='successor.context.read' AND principal_id=?",
                (project_id, handoff_id, principal_id),
            ).fetchall()
        for row in rows:
            payload = _decode_json(row["payload_json"], {})
            if (row["generation"] == project["generation"] and row["revision"] <= project["revision"]
                    and isinstance(payload, dict)
                    and payload.get("project_id") == project_id
                    and payload.get("generation") == project["generation"]
                    and payload.get("revision") == row['revision']
                    and payload.get("goal") == project["goal"]
                    and payload.get("packet_hash") == packet_hash):
                return True
        return False

    def _cancel_pending_handoff(self, pending: Mapping[str, Any]) -> str:
        """Cancel only the exact candidate; preserve unknown cancellation honestly."""
        try:
            runtime = self._runtime(pending["summary"]["route_id"])
            observed = runtime.observe(pending["handle"])
            state = observed.get("state") if isinstance(observed, dict) else None
            if isinstance(state, str) and state.casefold() in {
                    "completed", "awaiting_review", "failed", "cancelled", "canceled", "accepted"}:
                return "not_needed"
            receipt = runtime.cancel(pending["handle"])
            cancel_state = receipt.get("state") if isinstance(receipt, dict) else None
            if isinstance(cancel_state, str) and cancel_state.casefold() in {"cancelled", "canceled"}:
                return "cancelled"
            return "unknown"
        except Exception:
            return "unknown"

    def _fail_handoff_cleanup(self, pending: Mapping[str, Any] | None,
                              handoff_id: str, reason: str) -> str:
        cancel_state = "not_needed"
        if pending is not None:
            cancel_state = self._cancel_pending_handoff(pending)
            summary = dict(pending["summary"])
            summary.update({"state": "failed", "safe_reason": reason,
                            "cancellation": cancel_state, "observed_at": _now()})
            self._persist_handoff_observation(
                pending["command"]["project_id"], handoff_id, pending["handle"],
                summary, summary["packet_hash"], summary["source_revision"],
            )
            prep_id = summary.get("candidate_principal")
            if isinstance(prep_id, str):
                with self.store.connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    db.execute("UPDATE prism_principals SET revoked=1 WHERE id=?", (prep_id,))
            command = pending.get("command")
            if command and command.get("state") == "submitted":
                if cancel_state == "unknown":
                    self.ledger.mark_unknown(command["command_id"], "handoff candidate cancellation is unknown")
                else:
                    self.ledger.mark_observed(
                        command["command_id"], {"status": "rejected", "safe_reason": reason,
                                                 "handoff_id": handoff_id},
                    )
        self.handoffs.fail(handoff_id, reason)
        return cancel_state

    def _reject_pending_handoff(self, command_id: str, pending: Mapping[str, Any],
                                reason: str) -> dict[str, Any]:
        cancellation = self._fail_handoff_cleanup(pending, pending["handoff_id"], reason)
        if cancellation == "unknown":
            command = self.ledger.get(command_id)
            return self._public_result(command, status="unknown",
                                       safe_reason="handoff candidate cancellation is unknown")
        command = self.ledger.get(command_id)
        if command["state"] == "submitted":
            command = self.ledger.mark_observed(
                command_id, {"status": "rejected", "safe_reason": reason,
                             "handoff_id": pending["handoff_id"]},
            )
        elif command["state"] == "unknown":
            command = self.ledger.reconcile(
                command_id, {"status": "rejected", "safe_reason": reason,
                             "handoff_id": pending["handoff_id"]},
            )
        return self._public_result(command, status="rejected")

    def _refresh_handoff_operation(self, command_id: str,
                                   command: Mapping[str, Any] | None = None) -> dict[str, Any]:
        with self._handoff_lock:
            return self._refresh_handoff_locked(command_id)

    def poll_handoffs(self):
        with self.store.connect() as db:
            pending = db.execute("SELECT id FROM external_commands WHERE action='handoff.prepare' AND state IN ('submitted','unknown') ORDER BY created_at LIMIT 20").fetchall()
        for item in pending:
            self._refresh_handoff_operation(item['id'])
        return {'state': 'completed', 'observed': len(pending)}

    def poll_goal_reviews(self, limit: int = 20, *, launch_lock=None) -> dict[str, Any]:
        """Advance bounded, policy-enabled review questions without inventing model decisions."""
        if type(limit) is not int or not 1 <= limit <= 20:
            raise ValueError('goal poll limit must be 1..20')
        result = {'state': 'completed', 'opened': 0, 'asked': 0, 'observed': 0,
                  'revealed': 0, 'continued': 0, 'dispatched': 0, 'waiting': 0}
        with self.store.connect() as db:
            projects = db.execute('SELECT id,name,goal,generation,policy_json,queue_paused FROM prism_projects '
                                  'ORDER BY created_at,id').fetchall()
        for project in projects:
            if sum(result[key] for key in ('opened', 'asked', 'observed', 'revealed',
                                           'continued', 'dispatched')) >= limit:
                break
            policy = _decode_json(project['policy_json'], {})
            autonomy = policy.get('autonomy', {}) if isinstance(policy, dict) else {}
            enabled_at = policy.get('autonomy_enabled_at') if isinstance(policy, dict) else None
            if (not isinstance(autonomy, dict) or autonomy.get('enabled') is not True
                    or type(enabled_at) not in (float, int) or project['queue_paused']
                    or not project['goal'].strip()):
                continue
            project_id = project['id']
            with self.store.connect() as db:
                active = db.execute("SELECT id,state FROM prism_peer_rounds WHERE project_id=? "
                    "AND owner_generation=? AND state IN ('collecting','revealed') "
                    "ORDER BY created_at,id LIMIT 1",
                    (project_id, project['generation'])).fetchone()
                # ponytail: newest 20 reviewed tasks per project; page the queue if a live backlog exceeds this ceiling.
                candidates = [] if active else db.execute('''SELECT r.job_id,r.fingerprint,t.title,j.request_key
                    FROM reviews r JOIN prism_tasks t ON t.job_id=r.job_id
                    JOIN jobs j ON j.id=t.job_id
                    WHERE t.project_id=? AND r.decision='accepted' AND r.created_at>=?
                    AND NOT EXISTS (SELECT 1 FROM prism_peer_rounds p,
                        json_each(p.reviewed_tasks_json) e WHERE p.project_id=t.project_id
                        AND p.owner_generation=?
                        AND json_extract(e.value,'$.task_id')=r.job_id
                        AND json_extract(e.value,'$.fingerprint')=r.fingerprint)
                    ORDER BY r.created_at DESC,r.id DESC LIMIT 20''',
                    (project_id, enabled_at, project['generation'])).fetchall()
            issued = self.principals.issue('operator',
                allowed_actions=('peer.open', 'peer.ask', 'peer.observe', 'peer.reveal',
                                 'goal.continue', 'wave.dispatch', 'task.start'), ttl=120)
            token = issued['token']
            try:
                with self.store.connect() as db:
                    ready_wave = db.execute("SELECT c.id FROM external_commands c WHERE c.project_id=? "
                        "AND c.action='wave.next' AND c.state IN ('observed','reconciled') "
                        "AND NOT EXISTS (SELECT 1 FROM external_commands d WHERE d.project_id=c.project_id "
                        "AND d.action='wave.dispatch' AND d.target_id=c.id) "
                        "ORDER BY c.created_at,c.id LIMIT 1", (project_id,)).fetchone()
                if ready_wave is not None:
                    dispatch_key = str(uuid.uuid5(uuid.NAMESPACE_URL,
                        f"goal-wave-dispatch:{ready_wave['id']}"))
                    with self.store.connect() as db:
                        revision = self._project(project_id, db=db)['revision']
                    try:
                        with (launch_lock if launch_lock is not None else nullcontext()):
                            dispatched = self.submit_action({'request_id': dispatch_key,
                                'ref': {'product_id': 'prism', 'object_type': 'project',
                                        'object_id': project_id},
                                'action_id': 'wave.dispatch',
                                'params': {'wave_operation_id': ready_wave['id']},
                                'expected_revision': revision}, token)
                    except ValueError:
                        result['waiting'] += 1
                    else:
                        result['dispatched' if dispatched['status'] == 'completed' else 'waiting'] += 1
                    continue
                if active is None:
                    batch = None
                    for candidate in candidates:
                        if not self._accepted_review(project_id, candidate['job_id'], candidate['fingerprint']):
                            continue
                        key = candidate['request_key']
                        if key.startswith('task:wave:') and ':' in key[10:]:
                            prefix = key.rsplit(':', 1)[0] + ':'
                            with self.store.connect() as db:
                                wave_jobs = db.execute('''SELECT j.id,j.state,t.title,
                                    (SELECT fingerprint FROM reviews WHERE job_id=j.id
                                     ORDER BY created_at DESC,id DESC LIMIT 1) AS fingerprint
                                    FROM jobs j JOIN prism_tasks t ON t.job_id=j.id
                                    WHERE t.project_id=? AND j.request_key LIKE ?
                                    ORDER BY j.created_at,j.id''',
                                    (project_id, prefix + '%')).fetchall()
                            if (not wave_jobs or any(row['state'] not in
                                    {'accepted', 'rejected', 'failed', 'cancelled'} for row in wave_jobs)):
                                continue
                            accepted = [row for row in wave_jobs if row['state'] == 'accepted']
                            if (not accepted or any(not row['fingerprint'] or not
                                    self._accepted_review(project_id, row['id'], row['fingerprint'])
                                    for row in accepted)):
                                continue
                            batch = [{'task_id': row['id'], 'fingerprint': row['fingerprint'],
                                      'title': row['title']} for row in accepted]
                        else:
                            batch = [{'task_id': candidate['job_id'],
                                      'fingerprint': candidate['fingerprint'], 'title': candidate['title']}]
                        break
                    if not batch:
                        continue
                    request_id = str(uuid.uuid5(uuid.NAMESPACE_URL,
                        f"goal-review:{project_id}:{project['generation']}:"
                        f"{_hash([(item['task_id'],item['fingerprint']) for item in batch])}"))
                    with self.store.connect() as db:
                        revision = self._project(project_id, db=db)['revision']
                    question = (f"Мета: {project['goal'][:400]}. Після прийнятого результату "
                                f"«{', '.join(item['title'] for item in batch)[:180]}» який наступний перевірюваний крок?")
                    opened = self.submit_action({'request_id': request_id,
                        'ref': {'product_id': 'prism', 'object_type': 'project', 'object_id': project_id},
                        'action_id': 'peer.open', 'params': {'question': question,
                            'reviewed_tasks': [{'task_id': item['task_id'],
                                                'fingerprint': item['fingerprint']} for item in batch]},
                        'expected_revision': revision}, token)
                    if opened['status'] != 'completed':
                        result['waiting'] += 1
                        continue
                    result['opened'] += 1
                    with self.store.connect() as db:
                        active = db.execute('SELECT id,state FROM prism_peer_rounds '
                            'WHERE project_id=? AND request_key=?', (project_id, request_id)).fetchone()
                if active is None:
                    result['waiting'] += 1
                    continue
                with self.store.connect() as db:
                    model_rows = db.execute("SELECT kind,route_receipt_json FROM prism_peer_entries "
                        "WHERE round_id=?", (active['id'],)).fetchall()
                proposals = [row for row in model_rows if row['kind'] == 'proposal']
                if active['state'] == 'collecting' and len(proposals) == 2:
                    with self.store.connect() as db:
                        revision = self._project(project_id, db=db)['revision']
                    reveal_key = str(uuid.uuid5(uuid.NAMESPACE_URL, f"goal-peer-reveal:{active['id']}"))
                    revealed = self.submit_action({'request_id': reveal_key,
                        'ref': {'product_id': 'prism', 'object_type': 'project', 'object_id': project_id},
                        'action_id': 'peer.reveal', 'params': {'round_id': active['id']},
                        'expected_revision': revision}, token)
                    result['revealed' if revealed['status'] == 'completed' else 'waiting'] += 1
                    continue
                phase = 'initial' if active['state'] == 'collecting' else 'challenge'
                relevant = [row for row in model_rows if row['kind'] ==
                            ('proposal' if phase == 'initial' else 'challenge')]
                if phase == 'challenge' and len(relevant) >= 2:
                    continue_key = str(uuid.uuid5(uuid.NAMESPACE_URL,
                        f"goal-owner-continue:{active['id']}"))
                    with self.store.connect() as db:
                        existing = db.execute("SELECT id,state,updated_at FROM external_commands WHERE project_id=? "
                            "AND request_key=? AND action='goal.continue'",
                            (project_id, continue_key)).fetchone()
                        revision = self._project(project_id, db=db)['revision']
                    if existing is not None:
                        if existing['state'] == 'submitted' and _now() - existing['updated_at'] >= 20:
                            self.result(existing['id'], token)
                            result['observed'] += 1
                        else:
                            result['waiting'] += 1
                        continue
                    try:
                        continued = self.submit_action({'request_id': continue_key,
                            'ref': {'product_id': 'prism', 'object_type': 'project',
                                    'object_id': project_id},
                            'action_id': 'goal.continue', 'params': {'round_id': active['id']},
                            'expected_revision': revision}, token)
                    except ValueError:
                        result['waiting'] += 1
                    else:
                        result['continued' if continued['status'] in
                            {'accepted', 'completed', 'unknown'} else 'waiting'] += 1
                    continue
                route_ids = autonomy.get('peer_route_ids', [])
                if type(route_ids) is not list or len(route_ids) != 2:
                    result['waiting'] += 1
                    continue
                proposed_models = {(_decode_json(row['route_receipt_json'], {}) or {}).get('observed_model')
                                   for row in relevant}
                route_map = {route.get('id'): route for route in self._routes()}
                for route_id in route_ids:
                    route = route_map.get(route_id)
                    if not isinstance(route, dict) or not route.get('model'):
                        result['waiting'] += 1
                        continue
                    if route['model'] in proposed_models:
                        continue
                    ask_key = str(uuid.uuid5(uuid.NAMESPACE_URL,
                        f"goal-peer-{phase}:{active['id']}:{route_id}"))
                    with self.store.connect() as db:
                        existing = db.execute('SELECT id,state,updated_at,handle_json FROM external_commands '
                            "WHERE project_id=? AND request_key=? AND action='peer.ask'",
                            (project_id, ask_key)).fetchone()
                    if existing is not None:
                        if (existing['state'] == 'submitted' and existing['handle_json']
                                and _now() - existing['updated_at'] >= 20):
                            with self.store.connect() as db:
                                revision = self._project(project_id, db=db)['revision']
                            observe_key = str(uuid.uuid5(uuid.NAMESPACE_URL,
                                f"goal-peer-observe:{existing['id']}:{int(_now() // 20)}"))
                            self.submit_action({'request_id': observe_key,
                                'ref': {'product_id': 'prism', 'object_type': 'project', 'object_id': project_id},
                                'action_id': 'peer.observe', 'params': {'ask_operation_id': existing['id']},
                                'expected_revision': revision}, token)
                            result['observed'] += 1
                        else:
                            result['waiting'] += 1
                        break
                    with self.store.connect() as db:
                        revision = self._project(project_id, db=db)['revision']
                    try:
                        asked = self.submit_action({'request_id': ask_key,
                            'ref': {'product_id': 'prism', 'object_type': 'project', 'object_id': project_id},
                            'action_id': 'peer.ask', 'params': {'round_id': active['id'],
                                'route_id': route_id, 'model': route['model']},
                            'expected_revision': revision}, token)
                    except ValueError:
                        result['waiting'] += 1
                    else:
                        result['asked' if asked['status'] in {'accepted', 'completed', 'unknown'} else 'waiting'] += 1
                    break  # One new strong-model call per project per tick.
            finally:
                self.principals.revoke(issued['principal']['principal_id'])
        return result

    def _refresh_handoff_locked(self, command_id):
        command = self.ledger.get(command_id)
        if command.get("action") != "handoff.prepare" or command.get("state") not in {"submitted", "unknown"}:
            return self._public_result(command)
        pending = self._pending_handoff(command) if command.get("state") == "submitted" else self._recover_pending_handoff(command)
        if pending is None or not pending.get("handoff_id"):
            return self._public_result(command, status="accepted")
        pending = {**pending, "command": command}
        project = self._project(command["project_id"])
        if project["workspace"] != pending["summary"].get("workspace"):
            return self._reject_pending_handoff(command_id, pending, "workspace changed during readiness")
        try:
            current_revision = self._current_source_revision(command["project_id"])
        except Exception:
            return self._reject_pending_handoff(command_id, pending, "source revision could not be verified")
        if current_revision != pending["summary"].get("source_revision"):
            return self._reject_pending_handoff(command_id, pending, "source revision changed during readiness")
        try:
            runtime = self._runtime(pending["summary"]["route_id"])
            observed = runtime.observe(pending["handle"])
        except Exception:
            # Keep the exact submitted command and prepared handoff for a later
            # read-only poll; never start another native session.
            return self._public_result(command, status="accepted")
        state = observed.get("state") if isinstance(observed, dict) else None
        if isinstance(state, str) and state.casefold() in {"failed", "cancelled", "canceled"}:
            return self._reject_pending_handoff(command_id, pending, "native readiness run did not complete")
        if not self._terminal_state(state):
            return self._public_result(command, status="accepted")
        try:
            result = runtime.result(pending["handle"])
        except Exception:
            return self._public_result(command, status="accepted")
        if not isinstance(result, dict) or not self._terminal_state(result.get("state")):
            return self._public_result(command, status="accepted")
        proof = self._readiness_proof(result, pending, current_revision, project)
        probe_id = self._probe_id(pending["handle"])
        candidate = self._candidate_id(pending["handle"])
        if proof is None or probe_id is None or candidate is None:
            return self._reject_pending_handoff(command_id, pending, "native readiness proof is missing or mismatched")
        principal_id = pending["summary"].get("candidate_principal")
        with self.store.connect() as db:
            principal = db.execute(
                "SELECT id,role,project_id,generation,allowed_actions_json FROM prism_principals WHERE id=?",
                (principal_id,),
            ).fetchone()
        allowed = _decode_json(principal["allowed_actions_json"], []) if principal else []
        if (principal is None or principal["role"] != "worker"
                or principal["project_id"] != command["project_id"]
                or principal["generation"] != project["generation"]
                or not set(allowed) <= {"project.read", "project.events"}):
            return self._reject_pending_handoff(command_id, pending, "readiness principal is not read-scoped")
        if not self._context_read_verified(command["project_id"], pending["handoff_id"],
                                           principal_id, project, pending["summary"]["packet_hash"]):
            return self._reject_pending_handoff(command_id, pending, "scoped project context read is missing")
        proof_hash = _hash(result)
        receipt_data = {
            "handoff_id": pending["handoff_id"], "project_id": command["project_id"],
            "source_generation": project["generation"],
            "target_route_id": pending["summary"]["route_id"],
            "native_handle": pending["handle"], "canonical_workspace": project["workspace"],
            "workspace_revision": current_revision, "packet_hash": pending["summary"]["packet_hash"],
            "source_commit": current_revision, "read_only_probe_id": probe_id,
            "read_only_probe_hash": proof_hash, "observed_at": _now(),
            "candidate_principal": principal_id,
        }
        try:
            prism_contract.readiness_receipt(receipt_data)
            handoff = self.handoffs.record_candidate(
                pending["handoff_id"], candidate, pending["summary"]["route_id"],
                pending["summary"]["packet_hash"],
            )
        except Exception:
            return self._reject_pending_handoff(command_id, pending, "native readiness candidate was rejected")
        summary = dict(pending["summary"])
        summary.update({"state": "ready", "readiness": receipt_data,
                        "evidence_ref": result.get("evidence_ref"), "observed_at": _now()})
        self._persist_handoff_observation(
            command["project_id"], pending["handoff_id"], pending["handle"], summary,
            summary["packet_hash"], summary["source_revision"],
        )
        result_value = {"status": "completed", "handoff_id": pending["handoff_id"],
                        "native_handle": pending["handle"], "evidence_ref": result.get("evidence_ref")}
        command = (self.ledger.reconcile(command_id, result_value)
                   if command["state"] == "unknown" else self.ledger.mark_observed(command_id, result_value))
        return self._public_result(command, status="completed")

    def _prepare_handoff(self, command_id: str, project_id: str, params: Mapping[str, Any],
                         principal: Mapping[str, Any], request_id: str) -> dict[str, Any]:
        route_id = _safe_identifier(params["route_id"], "route_id")
        project = self._project(project_id)
        if self.native_sources is not None:
            with self.store.connect() as db:
                for source in db.execute("SELECT * FROM prism_context_sources WHERE project_id=? AND kind='conversation'", (project_id,)).fetchall():
                    self.native_sources._refresh(db, source, for_read=False)
        context = self.context.packet(project_id)
        context.pop("packet_hash", None)
        if any(source.get("availability") == "stale" for source in context.get("sources", [])):
            raise ValueError("context source hash is stale; refresh before successor preparation")
        actor = principal.get("session_id") or project["owner_session_id"]
        handoff = self.handoffs.prepare(project_id, request_id, actor, project["generation"], route_id, context)
        source_revision = self._current_source_revision(project_id)
        prep = self.principals.issue(
            "worker", project_id=project_id, generation=project["generation"],
            session_id=f"prep-{handoff['id']}", allowed_actions=("project.read", "project.events"), ttl=900,
        )
        principal_file = self._write_preparation_principal(handoff["id"], prep["token"])
        prompt = self._readiness_prompt(handoff, source_revision)
        dispatch_packet = {
            "command_id": command_id, "attempt_id": handoff["id"],
            "workspace": project["workspace"], "prompt": prompt, "read_only": True,
            "principal_file": principal_file,
        }
        try:
            runtime = self._runtime(route_id)
            receipt = runtime.start(dispatch_packet)
            handle = self._validate_handle(self._handle_from_receipt(receipt), project_id, route_id)
            if handle is None:
                self.ledger.mark_unknown(command_id, "successor start did not return a verified native handle")
                return self._public_result(self.ledger.get(command_id), status="unknown")
            submitted = self.ledger.mark_submitted(command_id, handle)
            summary = {
                "state": "pending", "command_id": command_id, "handoff_id": handoff["id"],
                "route_id": route_id, "packet_hash": handoff["packet_hash"],
                "source_revision": source_revision, "goal": context["goal"],
                "workspace": project["workspace"],
                "candidate_principal": prep["principal"]["principal_id"],
                "start_state": receipt.get("state") if isinstance(receipt, dict) else None,
                "observed_at": _now(),
            }
            self._persist_handoff_observation(project_id, handoff["id"], handle, summary,
                                              handoff["packet_hash"], source_revision)
            if isinstance(receipt, dict) and self._terminal_state(receipt.get("state")):
                return self._refresh_handoff_operation(command_id, submitted)
            return self._public_result(submitted, status="accepted")
        except Exception as error:
            try:
                self.ledger.mark_unknown(command_id, str(error)[:400])
            except Exception:
                pass
            return self._public_result(self.ledger.get(command_id), status="unknown")

    def _activate_handoff_transaction(self, db, project_id: str, handoff_id: str,
                                      actor: str, expected_generation: int, *,
                                      command_id: str | None = None,
                                      principal_id: str | None = None) -> dict[str, Any]:
        """Run readiness, unresolved-command and owner-generation CAS together."""
        handoff_id = _safe_identifier(handoff_id, "handoff_id")
        if type(actor) is not str or not actor.strip() or "\0" in actor:
            raise ValueError("invalid handoff actor")
        if type(expected_generation) is not int or expected_generation < 1:
            raise ValueError("invalid handoff generation")
        h = db.execute("SELECT * FROM prism_handoffs WHERE id=?", (handoff_id,)).fetchone()
        if h is None or h["project_id"] != project_id:
            raise ValueError("handoff does not belong to project")
        if h["state"] != "ready":
            raise ValueError("handoff candidate is not verified and ready")
        readiness = db.execute(
            "SELECT summary_json FROM prism_context_sources "
            "WHERE project_id=? AND kind='result' AND location=?",
            (project_id, f"handoff:{handoff_id}"),
        ).fetchone()
        if readiness is None:
            raise ValueError("handoff readiness receipt is missing")
        readiness_summary = _decode_json(readiness["summary_json"], {})
        readiness_receipt = readiness_summary.get("readiness") if isinstance(readiness_summary, dict) else None
        preparation_id = readiness_receipt.get("candidate_principal") if isinstance(readiness_receipt, dict) else None
        if type(preparation_id) is not str or not preparation_id.strip():
            raise ValueError("handoff preparation principal is missing")
        prep = db.execute(
            "SELECT id,role,project_id,generation,session_id,allowed_actions_json,expires_at,revoked "
            "FROM prism_principals WHERE id=?",
            (preparation_id,),
        ).fetchone()
        if (prep is None or prep["project_id"] != project_id
                or prep["role"] != "worker" or prep["generation"] != h["from_generation"]
                or prep["session_id"] != f"prep-{handoff_id}"):
            raise ValueError("handoff preparation principal mismatch")
        prep_actions = _decode_json(prep["allowed_actions_json"], [])
        if not isinstance(prep_actions, list) or not set(prep_actions) <= {"project.read", "project.events"}:
            raise ValueError("handoff preparation principal is not read-scoped")
        if readiness_receipt.get("native_handle", {}).get("native_session_id") not in {
                h["candidate_session_id"], readiness_receipt.get("native_handle", {}).get("thread_id"),
                readiness_receipt.get("native_handle", {}).get("run_id")}:
            raise ValueError("handoff preparation principal native identity mismatch")
        activation_command = None
        if command_id is not None:
            activation_command = db.execute(
                "SELECT * FROM external_commands WHERE id=?", (command_id,)
            ).fetchone()
            if (activation_command is None or activation_command["project_id"] != project_id
                    or activation_command["state"] != "admitted"):
                raise ValueError("activation command is not admitted")
        if bool(prep["revoked"]) or prep["expires_at"] <= _now():
            raise ValueError("expired or revoked preparation principal")
        self.ledger.assert_transfer_safe(db, project_id, except_command_id=command_id)
        if self.native_sources is not None:
            for source in db.execute("SELECT * FROM prism_context_sources WHERE project_id=? AND kind='conversation'", (project_id,)).fetchall():
                self.native_sources._refresh(db, source, for_read=False)
        project = db.execute("SELECT * FROM prism_projects WHERE id=?", (project_id,)).fetchone()
        if readiness_receipt.get('source_commit') != self._current_source_revision(project_id):
            raise ValueError('source changed after successor readiness')
        current_context = self.context.packet(project_id)
        current_context.pop('packet_hash', None)
        frozen = json.loads(h['packet_json'])
        if _hash(current_context) != _hash({key: frozen.get(key) for key in current_context}):
            raise ValueError('context changed after successor readiness')
        if (project["owner_session_id"] != actor or project["generation"] != expected_generation
                or project["owner_session_id"] != h["from_owner"]
                or project["generation"] != h["from_generation"]):
            raise ValueError("stale handoff owner or generation")
        old_revision = project["revision"]
        new_generation = expected_generation + 1
        new_revision = old_revision + 1
        changed = db.execute(
            "UPDATE prism_projects SET owner_session_id=?,generation=?,revision=? "
            "WHERE id=? AND owner_session_id=? AND generation=? AND revision=?",
            (h["candidate_session_id"], new_generation, new_revision, project_id,
             actor, expected_generation, old_revision),
        ).rowcount
        if changed != 1:
            raise ValueError("stale generation or owner mismatch")
        changed = db.execute(
            "UPDATE prism_handoffs SET state='committed',updated_at=? WHERE id=? AND state='ready'",
            (_now(), handoff_id),
        ).rowcount
        if changed != 1:
            raise ValueError("handoff activation raced another contender")
        renewed_expiry = _now() + 6 * 3600
        changed = db.execute(
            "UPDATE prism_principals SET role='owner',generation=?,session_id=?,"
            "allowed_actions_json=?,expires_at=? WHERE id=? AND project_id=? "
            "AND role='worker' AND generation=?",
            (new_generation, h["candidate_session_id"],
             json.dumps(list(OWNER_ACTIONS), separators=(",", ":")), renewed_expiry,
             preparation_id, project_id, h["from_generation"]),
        ).rowcount
        if changed != 1:
            raise ValueError("preparation principal promotion failed")
        result = {"status": "completed", "handoff_id": handoff_id,
                  "owner_session_id": h["candidate_session_id"], "generation": new_generation}
        if command_id is not None:
            result_json = json.dumps(result, sort_keys=True, separators=(",", ":"))
            changed = db.execute(
                "UPDATE external_commands SET state='observed',result_json=?,updated_at=? "
                "WHERE id=? AND state='admitted'",
                (result_json, _now(), command_id),
            ).rowcount
            if changed != 1:
                raise ValueError("activation command changed during transfer")
            principal_id = principal_id or activation_command["principal_id"]
        principal_id = principal_id or actor
        self._insert_project_event(db, project_id, "handoff", handoff_id, "handoff.committed",
                                   principal_id, new_generation, new_revision,
                                   {"command_id": command_id} if command_id else {})
        if command_id is not None:
            self._insert_project_event(db, project_id, "external_command", command_id,
                                       "external_command.observed", principal_id,
                                       expected_generation, new_revision, {"state": "observed"})
            command = db.execute("SELECT * FROM external_commands WHERE id=?", (command_id,)).fetchone()
            public_command = self.ledger._record(command)
            public_command["revision"] = new_revision
            return {"result": result, "command": public_command, "revision": new_revision}
        committed = db.execute("SELECT * FROM prism_handoffs WHERE id=?", (handoff_id,)).fetchone()
        handoff = _format_handoff(committed)
        handoff.update({"owner_session_id": h["candidate_session_id"], "generation": new_generation})
        return {"result": result, "handoff": handoff, "revision": new_revision}

    def _activate_handoff(self, command_id: str, project_id: str, params: Mapping[str, Any],
                          principal: Mapping[str, Any]) -> dict[str, Any]:
        handoff_id = _safe_identifier(params["handoff_id"], "handoff_id")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            project = self._project(project_id, db=db)
            actor = principal.get("session_id") or project["owner_session_id"]
            transfer = self._activate_handoff_transaction(
                db, project_id, handoff_id, actor, project["generation"], command_id=command_id,
                principal_id=principal["principal_id"],
            )
        self._link_handoff_successor(project_id, handoff_id)
        return self._public_result(transfer["command"], status="completed")

    def _link_handoff_successor(self, project_id: str, handoff_id: str) -> None:
        if self.conversations is None or self.native_sources is None:
            return
        with self.store.connect() as db:
            handoff = db.execute('''SELECT state,target_route_id,candidate_session_id
                FROM prism_handoffs WHERE id=? AND project_id=?''',
                (handoff_id, project_id)).fetchone()
            source = db.execute('''SELECT native_handle_json FROM prism_context_sources
                WHERE project_id=? AND kind='result' AND location=?''',
                (project_id, f'handoff:{handoff_id}')).fetchone()
            project = self._project(project_id, db=db)
            if handoff is None or handoff['state'] != 'committed' or source is None:
                return
            handle = _decode_json(source['native_handle_json'], None)
            route_id = handoff['target_route_id']
            if (self._validate_handle(handle, project_id, route_id) is None or
                    handle.get('read_only') is not True or
                    self._candidate_id(handle) != handoff['candidate_session_id']):
                return
            existing = db.execute('''SELECT s.availability FROM prism_session_bindings b
                JOIN prism_context_sources s ON s.id=b.source_id
                WHERE b.project_id=? AND b.owner_generation=? AND b.route_id=?
                AND b.native_session_id=? LIMIT 1''',
                (project_id, project['generation'], route_id, handoff['candidate_session_id'])).fetchone()
            if existing is not None and existing['availability'] == 'available':
                return
        issued = self.principals.issue('operator', allowed_actions=('source.attach',), ttl=60)
        try:
            self._link_conversation_handle(project_id, route_id, handle,
                                           project['workspace'], issued['token'])
        except (ValueError, OSError, sqlite3.Error):
            pass  # The exact handoff result remains retriable through prism_result.
        finally:
            self.principals.revoke(issued['principal']['principal_id'])

    def _send_target(self, project_id: str, params: Mapping[str, Any], command_id: str):
        if self.conversations is None or self.runtime_factory is None:
            raise ValueError('project conversation or native runtime is unavailable')
        with self.store.connect() as db:
            project = self._project(project_id, db=db)
            status = self._conversation_status(db, project, except_command_id=command_id)
            route_id = params.get('route_id')
            if status['state'] in {'busy', 'unknown'}:
                raise ValueError('current native send is unresolved; inspect its exact operation')
            if status['state'] == 'selection_required':
                raise ValueError('select one exact native owner session before sending')
            binding = status.get('owner_binding')
            if route_id is None:
                if status['state'] == 'ready' and binding is not None:
                    route_id = binding['route_id']
                elif self.route_selector is not None:
                    decision = self.route_selector(project_id, None)
                    route_id = decision.get('route_id') if isinstance(decision, Mapping) else None
                    if not route_id:
                        raise ValueError('no eligible native agent; inspect account usage or select a route')
                else:
                    raise ValueError('select a verified agent route or link one current native session')
            elif binding is not None and route_id != binding['route_id']:
                raise ValueError('transfer the active owner before selecting another route')
            route = next((row for row in self._routes() if row.get('id') == route_id), None)
            if (route is None or route.get('enabled') is not True or
                    route.get('trusted') is not True or route.get('autostart_allowed') is False):
                raise ValueError('selected native agent route is not enabled and trusted')
            expected_native = params.get('target_owner_native_session_id')
            if expected_native is not None and (binding is None or
                    expected_native != binding['native_session_id']):
                raise ValueError('native owner session changed')
            if binding is not None:
                profile_row = db.execute('SELECT profile_scope FROM prism_session_bindings WHERE id=?',
                                         (binding['id'],)).fetchone()
                row = db.execute('''SELECT handle_json FROM native_sessions WHERE runtime=? AND profile=?
                    AND native_session_id=? AND workspace=? AND active_attempt_id IS NULL''',
                    (binding['runtime'], profile_row['profile_scope'],
                     binding['native_session_id'], project['workspace'])).fetchone()
                if row is None:
                    raise ValueError('exact native owner session is busy or unavailable')
                handle = _decode_json(row['handle_json'], None)
                if self._validate_handle(handle, project_id, route_id) is None:
                    raise ValueError('native owner handle failed scope validation')
                if handle.get('read_only') is not True:
                    raise ValueError('writable native sessions require an owned task worktree')
            else:
                handle = None
            return route_id, handle, project['workspace']

    def _send_conversation(self, command_id: str, project_id: str,
                           params: Mapping[str, Any], route_id: str,
                           previous_handle: Mapping[str, Any] | None,
                           workspace: str, token: str, *, owner_mode: bool = False) -> dict[str, Any]:
        message_id = str(uuid.uuid5(uuid.NAMESPACE_URL, 'prism:send:' + command_id))
        packet = {'command_id': command_id, 'attempt_id': command_id,
                  'workspace': workspace, 'prompt': params['text'],
                  'read_only': True}
        if previous_handle is None:
            context = self.context.packet(project_id)
            packet['prompt'] = json.dumps({'project_uri': prism_contract.project_uri(project_id),
                'context_packet': context, 'user_message': params['text']},
                ensure_ascii=False, sort_keys=True)
        safe_prompt = _redact(packet['prompt'])[0]
        with self.store.connect() as db:
            db.execute('UPDATE prism_messages SET sent_prompt_sha256=? WHERE id=? AND project_id=?',
                       (hashlib.sha256(safe_prompt.encode('utf-8')).hexdigest(),
                        message_id, project_id))
        issued = None
        try:
            with self.store.connect() as db:
                project = self._project(project_id, db=db)
            if owner_mode:
                issued = self.principals.issue('owner', project_id=project_id,
                    generation=project['generation'], session_id=project['owner_session_id'],
                    allowed_actions=('project.read', 'project.events', 'source.read',
                                     'peer.open', 'peer.ask', 'peer.observe', 'peer.decide',
                                     'wave.next', 'wave.dispatch', 'task.start'), ttl=3600)
            else:
                issued = self.principals.issue('worker', project_id=project_id,
                    generation=project['generation'], session_id='chat-' + command_id,
                    allowed_actions=('project.read', 'project.events', 'source.read',
                                     'task.create', 'task.start', 'task.resume',
                                     'attempt.observe', 'review.request'), ttl=24 * 3600)
            packet['principal_file'] = self._write_preparation_principal(command_id, issued['token'])
        except Exception:
            if issued is not None:
                self.principals.revoke(issued['principal']['principal_id'])
            command = self.ledger.reject(command_id, 'scoped project credential is unavailable')
            with self.store.connect() as db:
                db.execute('UPDATE prism_messages SET observed_state=? WHERE id=? AND project_id=?',
                           ('rejected', message_id, project_id))
            return self._public_result(command, status='rejected')
        reserved = False
        if previous_handle is not None:
            try:
                self.native_sessions.reserve_conversation(previous_handle, command_id)
                reserved = True
            except ValueError:
                command = self.ledger.reject(command_id, 'exact native session is already reserved')
                self.principals.revoke(issued['principal']['principal_id'])
                Path(packet['principal_file']).unlink(missing_ok=True)
                with self.store.connect() as db:
                    db.execute('UPDATE prism_messages SET observed_state=? WHERE id=? AND project_id=?',
                               ('rejected', message_id, project_id))
                return self._public_result(command, status='rejected')
        try:
            runtime = self._runtime(route_id)
            receipt = (runtime.resume(previous_handle, packet) if previous_handle is not None
                       else runtime.start(packet))
        except DispatchRejected as error:
            command = self.ledger.reject(command_id, getattr(error, 'reason', str(error)))
            state = 'rejected'
        except Exception:
            command = self.ledger.mark_unknown(command_id, 'native send acknowledgement is unknown')
            state = 'unknown'
        else:
            candidate = self._handle_from_receipt(receipt)
            verified = self._validate_handle(candidate, project_id, route_id)
            reservation_failed = False
            if verified is not None:
                try:
                    self.native_sessions.reserve_conversation(verified, command_id)
                    reserved = True
                except ValueError:
                    command = self.ledger.mark_unknown(command_id, 'native session reservation is uncertain')
                    state = 'unknown'
                    reservation_failed = True
            if not reservation_failed:
                result = self._external_result(command_id, project_id, route_id, receipt)
                command = self.ledger.get(command_id)
                state = ('completed' if result['status'] == 'completed' else
                         'rejected' if result['status'] == 'rejected' else
                         'unknown' if result['status'] == 'unknown' else 'submitted')
                handle = command.get('handle')
                if isinstance(handle, dict) and state not in {'unknown', 'rejected'}:
                    try:
                        linked = self._link_conversation_handle(project_id, route_id, handle, workspace, token)
                        if self.native_sources is not None and not linked:
                            raise ValueError('native reply source is pending')
                    except (ValueError, OSError, sqlite3.Error):
                        with self.store.connect() as db:
                            self.conversations.append(project_id, {'kind': 'status', 'author_kind': 'system',
                                'author_display': 'Prism',
                                'text': 'Native reply source is not linked yet; inspect the exact operation before continuing.',
                                'observed_state': 'unverified'}, db=db)
        if reserved and command['state'] in {'observed', 'reconciled', 'rejected'}:
            self.native_sessions.release_conversation(command_id)
        if state == 'rejected' or (owner_mode and command['state'] in {'observed', 'reconciled'}):
            self.principals.revoke(issued['principal']['principal_id'])
            Path(packet['principal_file']).unlink(missing_ok=True)
        with self.store.connect() as db:
            confirmed_handle = command.get('handle') if isinstance(command.get('handle'), dict) else {}
            db.execute('''UPDATE prism_messages SET observed_state=?,
                native_session_id=COALESCE(?,native_session_id),
                native_turn_id=COALESCE(?,native_turn_id)
                WHERE id=? AND project_id=?''',
                (state, confirmed_handle.get('native_session_id'), confirmed_handle.get('turn_id'),
                 message_id, project_id))
        return self._public_result(command)

    def _link_conversation_handle(self, project_id: str, route_id: str,
                                  handle: Mapping[str, Any], workspace: str,
                                  token: str) -> bool:
        self.native_sessions.bind(handle)
        if self.native_sources is None:
            return False
        runtime = handle['runtime']
        native_id = handle.get('conversation_id') if runtime == 'antigravity' else handle.get('native_session_id')
        if not native_id:
            return False
        uri_host = {'codex': 'threads', 'claude': 'sessions', 'antigravity': 'conversations'}[runtime]
        source = self.native_sources.attach(project_id,
            f'{runtime}://{uri_host}/{native_id}', route_id, token)
        self.conversations.bind_session(project_id, {
            'runtime': runtime, 'route_id': route_id,
            'profile_scope': handle['profile'],
            'native_session_id': native_id, 'workspace': workspace}, source['id'])
        return True

    def submit_action(self, request: Mapping[str, Any], token: str) -> dict[str, Any]:
        if type(request) is not dict:
            raise ValueError("invalid action request")
        action = request.get("action_id")
        if type(action) is not str or action not in PROJECT_ACTIONS:
            raise ValueError("unknown Prism action")
        ref = request.get("ref")
        if type(ref) is not dict:
            raise ValueError("invalid action reference")
        if ref.get("object_type") == "catalog":
            if action not in {"project.create", "project.attach"}:
                raise ValueError("catalog action is unavailable")
            checked = self._request(request, project=False, revision=None)
            return self._create_or_attach(checked, token, action)
        project_id = _uuid(ref.get("object_id"))
        with self.store.connect() as db:
            project = self._project(project_id, db=db)
            revision = project["revision"]
        checked = self._request(request, project=True, revision=None)
        descriptors = {item["action_id"]: item for item in self._actions(project=True)}
        if not descriptors[action]["available"]:
            raise ValueError(descriptors[action]["unavailable_reason"])
        principal = self.principals.authorize(token, action, project_id)
        params = checked["params"]
        if action == 'goal.continue' and principal['role'] != 'operator':
            raise ValueError('goal continuation requires project operator authority')
        if action == 'autonomy.configure' and principal['role'] != 'operator':
            raise ValueError('project autonomy limits require operator authority')
        if action == 'wave.next' and principal['role'] != 'owner':
            raise ValueError('selected owner required to create the next wave')
        if action == 'wave.dispatch':
            if principal['role'] not in {'owner', 'operator'}:
                raise ValueError('selected owner or project operator required to dispatch the next wave')
            if principal['role'] == 'operator':
                with self.store.connect() as db:
                    origin = db.execute('''SELECT c.generation,p.role,p.session_id,
                        project.generation AS current_generation,project.owner_session_id
                        FROM external_commands c JOIN prism_principals p ON p.id=c.principal_id
                        JOIN prism_projects project ON project.id=c.project_id
                        WHERE c.id=? AND c.project_id=? AND c.action='wave.next'
                        AND c.state IN ('observed','reconciled')''',
                        (params['wave_operation_id'], project_id)).fetchone()
                if (origin is None or origin['role'] != 'owner'
                        or origin['generation'] != origin['current_generation']
                        or origin['session_id'] != origin['owner_session_id']):
                    raise ValueError('operator dispatch requires a current selected-owner wave')
            self.principals.authorize(token, 'task.start', project_id)
        if action.startswith('peer.'):
            if action == 'peer.decide' and principal['role'] != 'owner':
                raise ValueError('selected owner required for peer decision control')
            if action in {'peer.open', 'peer.ask', 'peer.observe', 'peer.reveal'} and principal['role'] not in {'owner', 'worker', 'operator'}:
                raise ValueError('operator, strong peer or selected owner required for decision question')
            if action == 'peer.reveal' and principal['role'] == 'worker':
                raise ValueError('only selected owner or operator may reveal peer positions')
            if action in {'peer.propose', 'peer.challenge', 'peer.revise'}:
                if principal['role'] not in {'owner', 'worker'} or principal.get('session_id') != params['route_receipt']['native_session_id']:
                    raise ValueError('peer principal must match exact native session')
        with self.store.connect() as db:
            replay = db.execute('SELECT target_id FROM external_commands WHERE project_id=? AND request_key=?',
                                (project_id, checked['request_id'])).fetchone()
        if replay is None:
            self._check_target_membership(project_id, action, params)
            goal_prompt = None
            if action == 'goal.continue':
                peer_round = self.deliberations.get(project_id, params['round_id'])
                goal_prompt = json.dumps({'project_uri': prism_contract.project_uri(project_id),
                    'goal': project['goal'], 'decision_question': peer_round['question'],
                    'reviewed_tasks': peer_round['reviewed_tasks'],
                    'owner_choice': peer_round['choice'], 'owner_rationale': peer_round['rationale'],
                    'peer_positions': [{'model': entry['route_receipt']['observed_model'],
                        'kind': entry['kind'], 'text': entry['text'][:2000],
                        'source_refs': entry['source_refs'][:10]} for entry in peer_round['entries']],
                    'instruction': 'You are the selected integration owner. Compare the verified evidence. '
                        'If no choice is recorded and one is justified, call peer.decide. If a choice is already '
                        'recorded, retain it. Then call wave.next and wave.dispatch within saved autonomy limits. '
                        'If unresolved, use a bounded peer.ask, propose an experiment, or request a user decision. '
                        'Do not infer permission from this text; use only admitted Prism actions.'},
                    ensure_ascii=False, sort_keys=True)
            selected_peer_route = (self._peer_route(project_id, params['route_id'], params['model'])
                                   if action == 'peer.ask' else None)
            peer_pool_key = self._peer_pool_key(selected_peer_route) if selected_peer_route else None
            route_pool_keys = ({route['id']: self._peer_pool_key(route) for route in self._routes()
                                if route.get('id')} if action == 'peer.ask' else {})
            previous_peer_handle = None
            if action == 'peer.ask':
                peer_round = self.deliberations.get(project_id, params['round_id'])
                if peer_round['state'] == 'revealed':
                    if not any(entry['kind'] == 'proposal' and
                               entry['route_receipt']['observed_model'] == params['model']
                               for entry in peer_round['entries']):
                        raise ValueError('challenge requires an original verified peer proposal')
                    previous_peer_handle = self._peer_previous_handle(
                        project_id, params['round_id'], params['route_id'], params['model'])
                    if previous_peer_handle is None:
                        raise ValueError('exact native peer session is unavailable for challenge')
            target_id = self._target(action, params, project_id)
        else:
            goal_prompt = None
            selected_peer_route = None
            peer_pool_key = None
            route_pool_keys = {}
            previous_peer_handle = None
            target_id = replay['target_id']
        on_admit = None
        created_task_ids = []
        if action == 'conversation.send':
            on_admit = lambda db, row: self.conversations.append(project_id, {
                'id': str(uuid.uuid5(uuid.NAMESPACE_URL, 'prism:send:' + row['id'])),
                'kind': 'user', 'author_kind': 'user', 'author_display': 'User',
                'text': params['text'], 'observed_state': 'accepted',
                'command_id': row['id']}, db=db)
        elif action == 'goal.continue':
            on_admit = lambda db, row: self.conversations.append(project_id, {
                'id': str(uuid.uuid5(uuid.NAMESPACE_URL, 'prism:send:' + row['id'])),
                'kind': 'system', 'author_kind': 'system', 'author_display': 'Prism manager',
                'text': f"Selected owner is comparing peer decision {params['round_id']} with the project goal.",
                'observed_state': 'accepted', 'command_id': row['id']}, db=db)
        elif action == 'peer.ask':
            def guard_peer_start(db, row):
                round_row = db.execute('SELECT state FROM prism_peer_rounds WHERE id=? AND project_id=?',
                                       (params['round_id'], project_id)).fetchone()
                if round_row is None or round_row['state'] == 'decided':
                    raise ValueError('peer decision round is closed')
                if round_row['state'] == 'collecting':
                    proposals = db.execute("SELECT route_receipt_json FROM prism_peer_entries WHERE round_id=? "
                        "AND kind='proposal'", (params['round_id'],)).fetchall()
                    if (len(proposals) >= 2 or any(
                            _decode_json(entry['route_receipt_json'], {}).get('observed_model') == params['model']
                            for entry in proposals)):
                        raise ValueError('independent peer model already proposed')
                pending = db.execute("SELECT state,handle_json FROM external_commands WHERE project_id=? "
                    "AND target_id=? AND action='peer.ask' AND id<>? "
                    "AND state IN ('admitted','submitted','unknown')",
                    (project_id, params['round_id'], row['id'])).fetchall()
                entry_count = db.execute('SELECT count(*) FROM prism_peer_entries WHERE round_id=?',
                                         (params['round_id'],)).fetchone()[0]
                if ((round_row['state'] == 'collecting' and entry_count + len(pending) >= 2)
                        or (round_row['state'] == 'revealed' and entry_count + len(pending) >= 6)):
                    raise ValueError('bounded peer discussion limit reached')
                for previous in pending:
                    handle = _decode_json(previous['handle_json'], None)
                    if (previous['state'] != 'submitted' or not isinstance(handle, dict)
                            or handle.get('route_id') == params['route_id']
                            or (round_row['state'] == 'collecting'
                                and handle.get('requested_model') == params['model'])):
                        raise ValueError('peer native start is unresolved; reconcile exact operation')
                active = db.execute("SELECT handle_json,result_json FROM external_commands WHERE action='peer.ask' "
                    "AND state IN ('admitted','submitted','unknown') AND id<>?",
                    (row['id'],)).fetchall()
                for other in active:
                    handle = _decode_json(other['handle_json'], None)
                    reservation = _decode_json(other['result_json'], {})
                    pool = reservation.get('peer_pool_key') if isinstance(reservation, dict) else None
                    if pool is None and not isinstance(handle, dict):
                        raise ValueError('unattributed active peer start needs reconciliation')
                    if pool is None:
                        pool = route_pool_keys.get(handle.get('route_id')) or self._peer_pool_key(handle)
                    if pool == peer_pool_key:
                        raise ValueError('peer account pool already has an unresolved start')
                db.execute('UPDATE external_commands SET result_json=? WHERE id=?',
                    (json.dumps({'peer_pool_key': peer_pool_key}, sort_keys=True), row['id']))
            on_admit = guard_peer_start
        elif action == 'wave.next':
            def create_reviewed_wave(db, row):
                tasks = self._validated_next_wave(project_id, params, db=db, admitted=True)
                for index, task in enumerate(tasks):
                    created = self._create_task(project_id, task, row['generation'],
                        f"wave:{checked['request_id']}:{index}", db=db)
                    created_task_ids.append(created['id'])
            on_admit = create_reviewed_wave
        elif action == 'autonomy.configure':
            def set_autonomy_policy(db, _row):
                current = db.execute('SELECT policy_json FROM prism_projects WHERE id=?',
                                     (project_id,)).fetchone()
                policy = _decode_json(current['policy_json'], {})
                if not isinstance(policy, dict):
                    policy = {}
                previous = policy.get('autonomy', {}) if isinstance(policy.get('autonomy'), dict) else {}
                autonomy = {key: params[key] for key in
                    ('enabled', 'max_tasks_per_wave', 'max_waves', 'allowed_paths')}
                if 'peer_route_ids' in params:
                    autonomy['peer_route_ids'] = params['peer_route_ids']
                elif 'peer_route_ids' in previous:
                    autonomy['peer_route_ids'] = previous['peer_route_ids']
                policy['autonomy'] = autonomy
                if params['enabled'] is True:
                    if previous.get('enabled') is not True or 'autonomy_enabled_at' not in policy:
                        policy['autonomy_enabled_at'] = _now()
                else:
                    policy.pop('autonomy_enabled_at', None)
                db.execute('UPDATE prism_projects SET policy_json=? WHERE id=?',
                           (json.dumps(policy, ensure_ascii=False, sort_keys=True), project_id))
            on_admit = set_autonomy_policy
        elif action == 'wave.dispatch':
            def guard_wave_dispatch(db, row):
                active = db.execute("SELECT 1 FROM external_commands WHERE project_id=? "
                    "AND target_id=? AND action='wave.dispatch' AND id<>? "
                    "AND state IN ('admitted','submitted','unknown') LIMIT 1",
                    (project_id, params['wave_operation_id'], row['id'])).fetchone()
                if active is not None:
                    raise ValueError('another wave dispatch is unresolved')
            on_admit = guard_wave_dispatch
        try:
            command = self.ledger.admit(token, checked, action=action, target_id=target_id,
                                        on_admit=on_admit)
        except sqlite3.IntegrityError as error:
            if action == 'conversation.send':
                raise ValueError('another project message is awaiting exact native resolution') from error
            raise
        if not command.get("dispatch_allowed"):
            if action == 'peer.open' and command['state'] == 'admitted':
                with self.store.connect() as db:
                    peer_round = db.execute('SELECT id,state FROM prism_peer_rounds WHERE project_id=? AND request_key=?',
                                            (project_id, checked['request_id'])).fetchone()
                if peer_round is None:
                    raise ValueError('incomplete peer question requires reconciliation')
                command = self.ledger.complete_local(command['id'], {'status': 'completed',
                    'project_id': project_id, 'round_id': peer_round['id'], 'state': peer_round['state']})
            if action == 'autonomy.configure' and command['state'] == 'admitted':
                with self.store.connect() as db:
                    policy = _decode_json(self._project(project_id, db=db)['policy_json'], {})
                stored = policy.get('autonomy', {}) if isinstance(policy, dict) else {}
                if not isinstance(stored, dict) or any(stored.get(key) != value for key, value in params.items()):
                    raise ValueError('incomplete autonomy policy command requires reconciliation')
                command = self.ledger.complete_local(command['id'], {'status': 'completed',
                    'project_id': project_id, 'autonomy': params})
            if action == 'wave.next' and command['state'] == 'admitted':
                with self.store.connect() as db:
                    rows = [db.execute('SELECT id FROM jobs WHERE request_key=?',
                        (f"task:wave:{checked['request_id']}:{index}",)).fetchone()
                        for index in range(len(params['tasks']))]
                if any(row is None for row in rows):
                    raise ValueError('incomplete next-wave command requires reconciliation')
                try:
                    command = self.ledger.complete_local(command['id'], {'status': 'completed',
                        'project_id': project_id, 'task_ids': [row['id'] for row in rows]})
                except ValueError:
                    command = self.ledger.get(command['id'])
            return self._public_result(command)
        command_id = command["command_id"]
        try:
            if action == 'goal.continue':
                if self.deliberations.get(project_id, params['round_id'])['state'] not in {'revealed', 'decided'}:
                    rejected = self.ledger.reject(command_id, 'peer decision changed before owner continuation')
                    return self._public_result(rejected, status='rejected')
                with self.store.connect() as db:
                    status = self._conversation_status(db, self._project(project_id, db=db),
                                                       except_command_id=command_id)
                binding = status.get('owner_binding')
                if status['state'] != 'ready' or not isinstance(binding, dict):
                    rejected = self.ledger.reject(command_id, 'exact selected native owner is not ready')
                    return self._public_result(rejected, status='rejected')
                try:
                    route_id, previous, workspace = self._send_target(project_id,
                        {'route_id': binding['route_id'],
                         'target_owner_native_session_id': binding['native_session_id']}, command_id)
                except ValueError as error:
                    rejected = self.ledger.reject(command_id, str(error)[:400])
                    return self._public_result(rejected, status='rejected')
                if previous is None:
                    rejected = self.ledger.reject(command_id, 'owner continuation needs an exact native session')
                    return self._public_result(rejected, status='rejected')
                return self._send_conversation(command_id, project_id, {'text': goal_prompt},
                    route_id, previous, workspace, token, owner_mode=True)
            if action == 'wave.dispatch':
                started, blocked = [], []
                for task_id in self._wave_task_ids(project_id, params['wave_operation_id']):
                    with self.store.connect() as db:
                        job = db.execute('SELECT state FROM jobs WHERE id=?', (task_id,)).fetchone()
                        pending = db.execute("SELECT state FROM external_commands WHERE project_id=? "
                            "AND action='task.start' AND target_id=? "
                            "AND state IN ('admitted','submitted','unknown') LIMIT 1",
                            (project_id, task_id)).fetchone()
                    if pending is not None:
                        blocked.append({'task_id': task_id, 'reason': 'existing native start requires observation'})
                        continue
                    if job is None or job['state'] != 'queued':
                        blocked.append({'task_id': task_id, 'reason': 'task is not queued'})
                        continue
                    try:
                        decision = self.route_selector(project_id, task_id)
                    except ValueError:
                        decision = None
                    route_id = decision.get('route_id') if isinstance(decision, Mapping) else None
                    if not route_id:
                        blocked.append({'task_id': task_id, 'reason': 'no eligible fresh worker route'})
                        continue
                    with self.store.connect() as db:
                        current_revision = self._project(project_id, db=db)['revision']
                    request = {'request_id': str(uuid.uuid5(uuid.NAMESPACE_URL,
                        f"wave-start:{checked['request_id']}:{task_id}")),
                        'ref': {'product_id': 'prism', 'object_type': 'project', 'object_id': project_id},
                        'action_id': 'task.start', 'params': {'task_id': task_id, 'route_id': route_id},
                        'expected_revision': current_revision}
                    started_result = self.submit_action(request, token)
                    item = {'task_id': task_id, 'route_id': route_id, 'operation_id': started_result['operation_id'],
                            'status': started_result['status']}
                    (started if started_result['status'] in {'accepted', 'completed'} else blocked).append(item)
                result = self.ledger.complete_local(command_id, {'status': 'completed',
                    'project_id': project_id, 'wave_operation_id': params['wave_operation_id'],
                    'started': started, 'blocked': blocked})
                return self._public_result(result, status='completed')
            if action == 'autonomy.configure':
                result = self.ledger.complete_local(command_id, {'status': 'completed',
                    'project_id': project_id, 'autonomy': params})
                return self._public_result(result, status='completed')
            if action == 'wave.next':
                result = self.ledger.complete_local(command_id, {'status': 'completed',
                    'project_id': project_id, 'task_ids': created_task_ids})
                return self._public_result(result, status='completed')
            if action == 'peer.observe':
                asked = self.ledger.get(params['ask_operation_id'])
                if asked['project_id'] != project_id or asked['action'] != 'peer.ask' or asked['state'] not in {'submitted', 'unknown'}:
                    raise ValueError('exact active peer ask operation required')
                previous = asked.get('handle')
                if (not isinstance(previous, dict) or not previous.get('route_id')
                        or not previous.get('requested_model') or
                        self._validate_handle(previous, project_id, previous['route_id']) is None):
                    raise ValueError('peer ask has no verified native handle to observe')
                try:
                    receipt = self._runtime(previous['route_id']).observe(previous)
                except Exception:
                    rejected = self.ledger.reject(command_id, 'native peer observation is unavailable')
                    return self._public_result(rejected, status='rejected')
                origin = self._peer_resume_origin(project_id, asked['target_id'], asked['id'], previous)
                updated = self._peer_native_result(asked['id'], project_id, asked['target_id'],
                    previous['route_id'], previous['requested_model'], receipt, origin)
                result = self.ledger.complete_local(command_id, {'status': 'completed',
                    'ask_operation_id': asked['id'], 'ask_status': updated['status']})
                return self._public_result(result, status='completed')
            if action == 'peer.ask':
                peer_round = self.deliberations.get(project_id, params['round_id'])
                context = self.context.packet(project_id)
                packet = {'command_id': command_id, 'attempt_id': command_id,
                          'workspace': project['workspace'], 'read_only': True,
                          'prompt': json.dumps({'project_uri': prism_contract.project_uri(project_id),
                              'goal': project['goal'], 'decision_question': peer_round['question'],
                              'reviewed_tasks': peer_round['reviewed_tasks'],
                              'visible_peer_discussion': peer_round['entries'],
                              'context_packet': context,
                              'instruction': 'Give a concise recommendation with evidence. Do not change files or start workers.'},
                              ensure_ascii=False, sort_keys=True)}
                if previous_peer_handle is not None:
                    try:
                        self.native_sessions.reserve_conversation(previous_peer_handle, command_id)
                    except (ValueError, sqlite3.Error):
                        return self._public_result(self.ledger.reject(command_id,
                            'exact peer native session is already reserved'), status='rejected')
                    try:
                        self.ledger.mark_submitted(command_id, previous_peer_handle)
                    except (ValueError, sqlite3.Error):
                        current = self.ledger.get(command_id)
                        if current['state'] == 'admitted':
                            rejected = self.ledger.reject(command_id, 'peer command could not reserve native submission')
                            self._finish_peer_session(command_id, previous_peer_handle)
                            return self._public_result(rejected, status='rejected')
                        return self._public_result(current, status='unknown')
                try:
                    runtime = self._runtime(selected_peer_route['id'])
                    receipt = (runtime.resume(previous_peer_handle, packet) if previous_peer_handle is not None
                               else runtime.start(packet))
                except DispatchRejected as error:
                    reason = getattr(error, 'reason', str(error))
                    if previous_peer_handle is not None:
                        rejected = self.ledger.mark_observed(command_id, {'status': 'rejected', 'reason': reason})
                        self._finish_peer_session(command_id, previous_peer_handle)
                    else:
                        rejected = self.ledger.reject(command_id, reason)
                    return self._public_result(rejected, status='rejected')
                except Exception:
                    return self._public_result(self.ledger.mark_unknown(command_id,
                        'peer native start outcome is unknown'), status='unknown')
                return self._peer_native_result(command_id, project_id, params['round_id'],
                    params['route_id'], params['model'], receipt, previous_peer_handle)
            if action.startswith('peer.'):
                if action == 'peer.open':
                    peer_round = self.deliberations.open(project_id, params['question'],
                        project['generation'], checked['request_id'], params.get('reviewed_tasks', []))
                elif action == 'peer.reveal':
                    peer_round = self.deliberations.reveal(params['round_id'], project['generation'])
                elif action == 'peer.decide':
                    peer_round = self.deliberations.decide(params['round_id'], principal['session_id'],
                        project['generation'], params['choice'], params['rationale'], params['source_refs'])
                else:
                    kind = {'peer.propose': 'proposal', 'peer.challenge': 'challenge',
                            'peer.revise': 'revised_proposal'}[action]
                    self.deliberations.record(params['round_id'], principal['session_id'], kind,
                        params['text'], params['source_refs'], params['route_receipt'], checked['request_id'])
                    peer_round = self.deliberations.get(project_id, params['round_id'],
                                                         viewer=principal['session_id'])
                result = self.ledger.complete_local(command_id, {'status': 'completed',
                    'project_id': project_id, 'round_id': peer_round['id'], 'state': peer_round['state']})
                return self._public_result(result, status='completed')
            if action == 'conversation.send':
                try:
                    target = self._send_target(project_id, params, command_id)
                except Exception as error:
                    reason = str(error)[:400] if isinstance(error, ValueError) else 'native route preflight is unavailable'
                    rejected = self.ledger.reject(command_id, reason)
                    message_id = str(uuid.uuid5(uuid.NAMESPACE_URL, 'prism:send:' + command_id))
                    with self.store.connect() as db:
                        message_state = ('blocked' if reason ==
                            'current native send is unresolved; inspect its exact operation' else 'rejected')
                        db.execute('UPDATE prism_messages SET observed_state=? WHERE id=? AND project_id=?',
                                   (message_state, message_id, project_id))
                    return self._public_result(rejected, status='rejected')
                return self._send_conversation(command_id, project_id, params, *target, token)
            if action == 'conversation.attach':
                if self.conversations is None or self.native_sources is None:
                    raise ValueError('project conversation source is unavailable')
                with self.store.connect() as db:
                    source = db.execute('''SELECT * FROM prism_context_sources
                        WHERE id=? AND project_id=? AND kind='conversation' ''',
                        (params['source_id'], project_id)).fetchone()
                    project = self._project(project_id, db=db)
                    if source is None or params['workspace'] != project['workspace']:
                        raise ValueError('source or workspace does not belong to project')
                    handle = _decode_json(source['native_handle_json'], {})
                    route = self.native_sources.routes.get(handle.get('route_id'))
                    if route is None or source['availability'] != 'available':
                        raise ValueError('native source route is unavailable')
                    workspaces = handle.get('attached_workspaces')
                    project_root = Path(project['workspace'])
                    if (not isinstance(workspaces, list) or not workspaces or
                            any(type(value) is not str or not Path(value).is_absolute() or
                                not Path(value).resolve(strict=False).is_relative_to(project_root)
                                for value in workspaces)):
                        raise ValueError('native source workspace is not verified for live binding')
                    binding = self.conversations.bind_session(project_id, {
                        'runtime': route['provider'], 'route_id': route['id'],
                        'profile_scope': route['profile'],
                        'native_session_id': handle['native_session_id'],
                        'workspace': project['workspace']}, source['id'], db=db)
                result = self.ledger.complete_local(command_id, {'status': 'completed',
                    'project_id': project_id, 'binding_id': binding['id']})
                return self._public_result(result, status='completed')
            if action == "project.rename":
                self.handoffs.rename(project_id, validate_project_name(params["name"]))
                return self._public_result(self.ledger.complete_local(command_id, {"status": "completed", "project_id": project_id}), status="completed")
            if action == "project.rebind":
                self.handoffs.rebind(project_id, str(canonical_workspace(params["workspace"])))
                return self._public_result(self.ledger.complete_local(command_id, {"status": "completed", "project_id": project_id}), status="completed")
            if action == "task.create":
                task = self._create_task(project_id, params, project["generation"], checked["request_id"])
                result = self.ledger.complete_local(command_id, {"status": "completed", "project_id": project_id, "task_id": task["id"]})
                return self._public_result(result, status="completed")
            if action == "queue.pause":
                with self.store.connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    db.execute("UPDATE prism_projects SET queue_paused=? WHERE id=?", (1 if params["paused"] else 0, project_id))
                result = self.ledger.complete_local(command_id, {"status": "completed", "project_id": project_id, "paused": params["paused"]})
                return self._public_result(result, status="completed")
            if action == "source.attach":
                native_route = self._native_source_route(params["path"], params.get('route_id'))
                if native_route is not None:
                    if params["kind"] != "conversation":
                        raise ValueError("native source URIs require conversation kind")
                    source = self.native_sources.attach(project_id, params["path"], native_route, token)
                else:
                    source = self.context.attach(project_id, params["path"], params["kind"])
                result = self.ledger.complete_local(command_id, {"status": "completed", "project_id": project_id, "source_id": source["id"], "availability": source["availability"]})
                return self._public_result(result, status="completed")
            if action == "context.update":
                current = self.context.get(project_id)
                updated = {key: params.get(key, current[key])
                           for key in ("goal", "plan", "decisions", "code_refs", "blockers")}
                self.context.update(project_id, {**updated, "sources": current["sources"]})
                result = self.ledger.complete_local(command_id, {"status": "completed", "project_id": project_id})
                return self._public_result(result, status="completed")
            if action == "repository.bind":
                if self.delivery_helper is not None:
                    receipt = self.delivery_helper.execute(action, params, command, token)
                    result = self.ledger.complete_local(command_id, receipt)
                    return self._public_result(result, status='completed')
                workspace = canonical_workspace(params["workspace"])
                repository_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"repository:{project_id}:{workspace}"))
                with self.store.connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    db.execute("INSERT OR IGNORE INTO prism_repositories (id,project_id,workspace,remote_identity,branch,commit_id,state) VALUES(?,?,?,NULL,NULL,NULL,'local')",
                               (repository_id, project_id, str(workspace)))
                result = self.ledger.complete_local(command_id, {"status": "completed", "project_id": project_id, "repository_id": repository_id})
                return self._public_result(result, status="completed")
            if action == "handoff.fail":
                handoff_id = params["handoff_id"]
                with self.store.connect() as db:
                    row = db.execute("SELECT id,project_id,state FROM prism_handoffs WHERE id=? AND project_id=?",
                                     (handoff_id, project_id)).fetchone()
                    source = db.execute(
                        "SELECT native_handle_json,summary_json FROM prism_context_sources "
                        "WHERE project_id=? AND kind='result' AND location=?",
                        (project_id, f"handoff:{handoff_id}"),
                    ).fetchone()
                if row is None:
                    raise ValueError("handoff does not belong to project")
                pending = None
                if source is None:
                    with self.store.connect() as db:
                        handoff_request = db.execute(
                            "SELECT request_id FROM prism_handoffs WHERE id=? AND project_id=?",
                            (handoff_id, project_id),
                        ).fetchone()
                        recovery_command = db.execute(
                            "SELECT * FROM external_commands WHERE project_id=? AND action='handoff.prepare' "
                            "AND request_key=? ORDER BY created_at DESC LIMIT 1",
                            (project_id, handoff_request["request_id"] if handoff_request else ""),
                        ).fetchone()
                    if recovery_command is not None and recovery_command["state"] == "unknown":
                        pending = self._recover_pending_handoff(self.ledger._record(recovery_command))
                if source is not None:
                    summary = _decode_json(source["summary_json"], {})
                    handle = _decode_json(source["native_handle_json"], None)
                    if isinstance(summary, dict):
                        prep_id = summary.get("candidate_principal")
                        readiness = summary.get("readiness")
                        if not isinstance(prep_id, str) and isinstance(readiness, dict):
                            prep_id = readiness.get("candidate_principal")
                        if isinstance(prep_id, str):
                            with self.store.connect() as db:
                                db.execute("BEGIN IMMEDIATE")
                                db.execute("UPDATE prism_principals SET revoked=1 WHERE id=?", (prep_id,))
                    if isinstance(summary, dict) and isinstance(handle, dict) and summary.get("state") in {"pending", "ready"}:
                        pending_command = self.ledger.get(summary["command_id"]) if summary.get("command_id") else None
                        pending = {"summary": summary, "handle": handle,
                                   "handoff_id": handoff_id,
                                   "command": pending_command}
                cancellation = self._fail_handoff_cleanup(pending, handoff_id, params["reason"])
                result = self.ledger.complete_local(command_id, {
                    "status": "completed", "project_id": project_id, "handoff_id": handoff_id,
                    "state": "failed", "cancellation": cancellation,
                })
                return self._public_result(result, status="completed")
            if action == "handoff.prepare":
                return self._prepare_handoff(command_id, project_id, params, principal, checked["request_id"])
            if action == "handoff.activate":
                return self._activate_handoff(command_id, project_id, params, principal)
            if action == "owner.continue":
                return self._owner_continue(command_id, project_id, params, principal)
            if (action.startswith("review.") or action.startswith("github.") or action == "task.retry") and self.delivery_helper is not None:
                try:
                    receipt = self.delivery_helper.execute(action, params, command, token)
                except DispatchRejected as error:
                    rejected = self.ledger.reject(command_id, getattr(error, "reason", str(error)))
                    return self._public_result(rejected, status="rejected")
                except Exception:
                    unknown = self.ledger.mark_unknown(command_id, "delivery effect outcome is unknown")
                    return self._public_result(unknown, status="unknown")
                if not isinstance(receipt, dict):
                    unknown = self.ledger.mark_unknown(command_id, "delivery helper returned no receipt")
                    return self._public_result(unknown, status="unknown")
                status = receipt.get("status")
                if status == "rejected":
                    rejected = self.ledger.reject(command_id, receipt.get("safe_reason", "delivery rejected"))
                    return self._public_result(rejected, status="rejected")
                if status != "completed":
                    unknown = self.ledger.mark_unknown(command_id, "delivery receipt is not completed")
                    return self._public_result(unknown, status="unknown")
                complete_effect = getattr(self.ledger, "complete_effect", None)
                if action in _LOCAL_GITHUB_EFFECTS:
                    handle = receipt.get("handle") or receipt.get("binding") or {
                        "github_action": action, "target": command.get("target_id"),
                    }
                    persisted = self.ledger.get(command_id)
                    if persisted["state"] == "admitted":
                        persisted = self.ledger.mark_submitted(command_id, _bounded(handle, "GitHub receipt"))
                    if persisted["state"] == "submitted":
                        completed = self.ledger.mark_observed(command_id, receipt)
                    else:
                        completed = persisted
                elif action.startswith('github.') and callable(complete_effect):
                    completed = complete_effect(command_id, receipt)
                elif action.startswith("review.") or action == 'task.retry':
                    completed = self.ledger.complete_local(command_id, receipt)
                else:
                    raise ValueError("delivery effect ledger integration is unavailable")
                return self._public_result(completed, status="completed")
            if action in {"task.start", "task.resume", "attempt.observe", "attempt.cancel"}:
                if action == "task.start":
                    try:
                        selected_route = params['route_id']
                        if selected_route == 'auto':
                            decision = self.route_selector(project_id, params['task_id']) if self.route_selector else {}
                            selected_route = decision.get('route_id')
                            if not selected_route:
                                raise DispatchRejected('no eligible worker; inspect provider usage and routing exclusions')
                            with self.store.connect() as db:
                                self._insert_project_event(db, project_id, 'task', params['task_id'], 'route.selected',
                                    principal['principal_id'], project['generation'], project['revision'], decision)
                        receipt = self._dispatcher_call("start", params["task_id"], route_id=selected_route, command_id=command_id)
                    except DispatchRejected as error:
                        rejected = self.ledger.reject(command_id, getattr(error, "reason", str(error)))
                        return self._public_result(rejected, status="rejected")
                    except Exception:
                        command = self.ledger.mark_unknown(command_id, "native start outcome is unknown")
                        return self._public_result(command, status="unknown")
                    return self._external_result(command_id, project_id, selected_route, receipt)
                if action == "task.resume":
                    try:
                        receipt = self._dispatcher_call("resume", params["task_id"],
                                                       prompt=params["prompt"], command_id=command_id)
                    except DispatchRejected as error:
                        rejected = self.ledger.reject(command_id, getattr(error, "reason", str(error)))
                        return self._public_result(rejected, status="rejected")
                    except Exception:
                        command = self.ledger.mark_unknown(command_id, "native resume outcome is unknown")
                        return self._public_result(command, status="unknown")
                    return self._external_result(command_id, project_id, None, receipt)
                with self.store.connect() as db:
                    att = db.execute("SELECT a.*,t.project_id FROM attempts a JOIN prism_tasks t ON t.job_id=a.job_id WHERE a.id=? AND t.project_id=?",
                                     (params["attempt_id"], project_id)).fetchone()
                if att is None:
                    raise ValueError("attempt does not belong to project")
                existing = _decode_json(att["native_handle_json"], None) if "native_handle_json" in att.keys() else None
                verified = self._validate_handle(existing, project_id, att["route_id"], action="cancel" if action == "attempt.cancel" else "observe", task_id=att['job_id'])
                if verified is None:
                    if action == "attempt.observe":
                        return self._observe_attempt_without_handle(command_id, params["attempt_id"])
                    command = self.ledger.reject(command_id, "attempt has no verified native handle")
                    return self._public_result(command, status="rejected")
                try:
                    receipt = self._dispatcher_call("cancel" if action == "attempt.cancel" else "observe", params["attempt_id"], command_id=command_id)
                except DispatchRejected as error:
                    rejected = self.ledger.reject(command_id, getattr(error, "reason", str(error)))
                    return self._public_result(rejected, status="rejected")
                except Exception:
                    command = self.ledger.mark_unknown(command_id, "native attempt outcome is unknown")
                    return self._public_result(command, status="unknown")
                return self._external_result(command_id, project_id, att["route_id"], receipt, existing_handle=verified)
            if action.startswith("github."):
                try:
                    receipt = self._github_call(action, project_id, params, command_id)
                except GitHubLifecycleError as error:
                    if error.phase == "post_effect":
                        command = self.ledger.mark_unknown(command_id, "GitHub operation outcome is unknown")
                        return self._public_result(command, status="unknown")
                    rejected = self.ledger.reject(command_id, str(error)[:400])
                    return self._public_result(rejected, status="rejected")
                except Exception:
                    command = self.ledger.mark_unknown(command_id, "GitHub operation outcome is unknown")
                    return self._public_result(command, status="unknown")
                if not isinstance(receipt, dict):
                    command = self.ledger.mark_unknown(command_id, "GitHub lifecycle returned no verified receipt")
                    return self._public_result(command, status="unknown")
                evidence = {"github_action": action, "target": target_id}
                handle = receipt.get("handle") or receipt.get("binding") or evidence
                persisted = self.ledger.get(command_id)
                if persisted["state"] == "admitted":
                    persisted = self.ledger.mark_submitted(command_id, _bounded(handle, "GitHub receipt"))
                status = receipt.get("status") or receipt.get("state")
                result = receipt.get("result") if isinstance(receipt.get("result"), dict) else dict(receipt)
                if status in orchid_contract.RESULT_STATES:
                    result["status"] = status
                    command = self.ledger.mark_observed(command_id, result) if persisted["state"] == "submitted" else persisted
                    return self._public_result(command)
                return self._public_result(persisted, status="accepted")
            raise ValueError("action is not implemented")
        except Exception as error:
            try:
                if action in LOCAL_ACTIONS:
                    rejected = self.ledger.reject(command_id, str(error)[:400])
                    return self._public_result(rejected, status='rejected')
                uncertain = self.ledger.mark_unknown(command_id, 'operation failed after admission; reconcile exact effect')
                return self._public_result(uncertain, status='unknown')
            except Exception:
                pass
            raise

    def prepare_continuation(self, project_id: str, request_id: str, target_route_id: str,
                             actor: str, expected_generation: int,
                             context: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Prepare an immutable continuation packet for trusted integration code."""
        project_id = _uuid(project_id)
        if type(request_id) is not str or not request_id.strip() or "\0" in request_id:
            raise ValueError("invalid continuation request id")
        if type(actor) is not str or not actor.strip() or "\0" in actor:
            raise ValueError("invalid continuation actor")
        if type(expected_generation) is not int or expected_generation < 1:
            raise ValueError("invalid continuation generation")
        project = self._project(project_id)
        if context is None:
            context = self.context.packet(project_id)
            context.pop("packet_hash", None)
        checked = _validate_context(dict(context))
        if any(source.get("availability") == "stale" for source in checked.get("sources", [])):
            raise ValueError("context source hash is stale; refresh before continuation")
        handoff = self.handoffs.prepare(project_id, request_id, actor, expected_generation,
                                        _safe_identifier(target_route_id, "target route"), checked)
        with self.store.connect() as db:
            principal = db.execute(
                "SELECT id FROM prism_principals WHERE project_id=? AND role='worker' "
                "AND generation=? AND session_id=? ORDER BY expires_at DESC LIMIT 1",
                (project_id, expected_generation, f"prep-{handoff['id']}"),
            ).fetchone()
        if principal is None:
            issued = self.principals.issue(
                "worker", project_id=project_id, generation=expected_generation,
                session_id=f"prep-{handoff['id']}",
                allowed_actions=("project.read", "project.events"), ttl=900,
            )
            principal_id = issued["principal"]["principal_id"]
        else:
            principal_id = principal["id"]
        handoff["preparation_principal_id"] = principal_id
        return handoff

    def verify_successor(self, handoff_id: str, readiness: Mapping[str, Any]) -> dict[str, Any]:
        """Verify a native successor receipt before making it activatable."""
        if type(readiness) is not dict:
            raise ValueError("readiness receipt is required")
        handoff_id = _safe_identifier(handoff_id, "handoff_id")
        with self.store.connect() as db:
            handoff = db.execute("SELECT * FROM prism_handoffs WHERE id=?", (handoff_id,)).fetchone()
            if handoff is None:
                raise ValueError("handoff not found")
            project = self._project(handoff["project_id"], db=db)
        checked = prism_contract.readiness_receipt(dict(readiness))
        if checked["handoff_id"] != handoff_id or checked["project_id"] != handoff["project_id"]:
            raise ValueError("readiness project/handoff mismatch")
        if checked["source_generation"] != handoff["from_generation"]:
            raise ValueError("readiness generation mismatch")
        if checked["target_route_id"] != handoff["target_route_id"]:
            raise ValueError("readiness route mismatch")
        if checked["packet_hash"] != handoff["packet_hash"]:
            raise ValueError("readiness packet mismatch")
        if checked["canonical_workspace"] != project["workspace"]:
            raise ValueError("readiness workspace mismatch")
        current_source = self.context.source_revision(handoff["project_id"])
        if checked["source_commit"] != current_source or checked["workspace_revision"] != current_source:
            raise ValueError("readiness source revision is stale")
        candidate = (checked["native_handle"].get("native_session_id") or
                     checked["native_handle"].get("thread_id") or
                     checked["native_handle"].get("run_id") or
                     checked["native_handle"].get("execution_id"))
        if not candidate:
            raise ValueError("readiness has no native candidate identity")
        with self.store.connect() as db:
            preparation = db.execute(
                "SELECT id,role,project_id,generation,session_id,allowed_actions_json "
                "FROM prism_principals WHERE id=?",
                (checked["candidate_principal"],),
            ).fetchone()
        actions = _decode_json(preparation["allowed_actions_json"], []) if preparation else []
        if (preparation is None or preparation["role"] != "worker"
                or preparation["project_id"] != handoff["project_id"]
                or preparation["generation"] != handoff["from_generation"]
                or preparation["session_id"] != f"prep-{handoff_id}"
                or not isinstance(actions, list)
                or not set(actions) <= {"project.read", "project.events"}):
            raise ValueError("readiness preparation principal is invalid")
        result = self.handoffs.record_candidate(handoff_id, candidate,
                                                checked["target_route_id"], handoff["packet_hash"])
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "INSERT INTO prism_context_sources "
                "(id,project_id,kind,location,native_handle_json,sha256,revision,availability,summary_json,observed_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(project_id,kind,location) DO UPDATE SET sha256=excluded.sha256,revision=excluded.revision,"
                "availability=excluded.availability,summary_json=excluded.summary_json,observed_at=excluded.observed_at",
                (str(uuid.uuid5(uuid.NAMESPACE_URL, f"handoff:{handoff_id}")), handoff["project_id"], "result",
                 f"handoff:{handoff_id}", json.dumps(checked["native_handle"], sort_keys=True, separators=(",", ":")),
                 checked["packet_hash"], checked["source_commit"], "available",
                 json.dumps(checked, sort_keys=True, separators=(",", ":")), checked["observed_at"]),
            )
        public_readiness = dict(checked)
        public_readiness["native_handle"] = _public_handle(checked["native_handle"])
        result["readiness"] = public_readiness
        return result

    def activate_successor(self, handoff_id: str, actor: str, expected_generation: int) -> dict[str, Any]:
        """Activate a previously verified successor through the fenced CAS path."""
        handoff_id = _safe_identifier(handoff_id, "handoff_id")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            handoff = db.execute("SELECT * FROM prism_handoffs WHERE id=?", (handoff_id,)).fetchone()
            if handoff is None:
                raise ValueError("handoff not found")
            transfer = self._activate_handoff_transaction(
                db, handoff["project_id"], handoff_id, actor, expected_generation,
            )
        self._link_handoff_successor(handoff['project_id'], handoff_id)
        return transfer["handoff"]

    def create_project(self, name: str, workspace: str | Path, goal: str = "", policy: Mapping[str, Any] | None = None,
                       *, owner_session_id: str | None = None, key: str | None = None,
                       streams: list[Mapping[str, Any]] | None = None) -> dict[str, Any]:
        """Trusted local setup helper used by service/bootstrap code."""
        name = validate_project_name(name)
        ws = canonical_workspace(workspace)
        goal = goal if type(goal) is str else ""
        if len(goal) > 65536 or "\0" in goal:
            raise ValueError("invalid project goal")
        key = key or project_key_for_workspace(ws)
        owner_session_id = owner_session_id or f"owner-{uuid.uuid4()}"
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT * FROM prism_projects WHERE key=? OR workspace=? LIMIT 1", (key, str(ws))).fetchone()
            if existing:
                return self._public_project(existing)
            project = self.handoffs.register(key, str(ws), owner_session_id, name=name, goal=goal, db=db)
            context = {"goal": goal, "plan": [], "decisions": [], "code_refs": [], "sources": [], "blockers": []}
            if isinstance(policy, Mapping) and isinstance(policy.get("context"), Mapping):
                context.update(policy["context"])
                context["goal"] = goal
            self.context.update(project["id"], context, db=db)
            stream_records = list(streams or [{"id": "main", "name": "main", "role": "owner", "paths": [], "dependencies": []}])
            for stream in stream_records:
                sid = _safe_identifier(stream.get("id") or stream.get("name"), "stream id")
                stream_name = stream.get("name") or sid
                role = stream.get("role") or stream.get("responsibility") or "owner"
                paths = stream.get("paths", [])
                dependencies = stream.get("dependencies", [])
                _validate_streams_and_paths([{"id": sid, "responsibility": str(role), "paths": paths}])
                db.execute("INSERT INTO prism_streams (id,project_id,parent_id,name,role,paths_json,dependencies_json,contracts_json,current_session_id) VALUES(?,?,NULL,?,?,?,?, '[]',NULL)",
                           (str(uuid.uuid5(uuid.NAMESPACE_URL, f"stream:{project['id']}:{sid}")), project["id"], stream_name, role,
                            json.dumps(paths), json.dumps(dependencies)))
            return self._public_project(db.execute("SELECT * FROM prism_projects WHERE id=?", (project["id"],)).fetchone())

    def attach_project(self, workspace: str | Path, sources=None, *, name: str | None = None,
                       project_id: str | None = None) -> dict[str, Any]:
        """Attach an existing source set or discover a project by workspace.

        ``attach_project(project_id, sources)`` is the continuation/import
        form.  ``attach_project(workspace, name=...)`` is the setup form.
        Both preserve the existing UUID and are idempotent per source.
        """
        if isinstance(workspace, str):
            try:
                candidate_id = _uuid(workspace)
            except ValueError:
                candidate_id = None
        else:
            candidate_id = None
        if candidate_id is not None and sources is not None:
            project = self._project(candidate_id)
            attached = []
            entries = sources if isinstance(sources, (list, tuple)) else [sources]
            for entry in entries:
                if isinstance(entry, Mapping):
                    path, kind = entry.get("path") or entry.get("location"), entry.get("kind", "document")
                else:
                    path, kind = entry, "document"
                attached.append(self.context.attach(candidate_id, path, kind))
            return {"project_id": candidate_id, "uri": prism_contract.project_uri(candidate_id),
                    "sources": attached, "project": project}

        ws = canonical_workspace(workspace)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM prism_projects WHERE workspace=?", (str(ws),)).fetchone()
            if project_id is not None:
                project_id = _uuid(project_id)
                row = db.execute("SELECT * FROM prism_projects WHERE id=?", (project_id,)).fetchone()
            if row is not None:
                if project_id is not None and row["workspace"] != str(ws):
                    raise ValueError("project identity is bound to another workspace")
                return self._public_project(row)
        return self.create_project(name or ws.name, ws, key=project_key_for_workspace(ws))


ProjectController = PrismController
PrismProjectController = PrismController

__all__ = ["PrismController", "ProjectController", "PrismProjectController"]
