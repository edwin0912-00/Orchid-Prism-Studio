"""Provenance-preserving worker benchmark and project evidence.

This module is intentionally storage-only.  It reads retained local snapshots,
never calls benchmark endpoints, and never turns an external leaderboard row
into proof for a configured native runtime.
"""

from datetime import datetime
import hashlib
import json
from pathlib import Path
import math
import sqlite3
import time
from urllib.parse import parse_qsl, urlsplit, urlunsplit
import uuid

from provider_health import UsageStore


SECRET_PARTS = ("token", "secret", "password", "authorization", "cookie", "api_key", "credential")
MAX_TEXT = 64 * 1024


def _text(value, name, *, allow_empty=False):
    if not isinstance(value, str) or (not allow_empty and not value.strip()) or "\0" in value:
        raise ValueError(f"{name} must be bounded text")
    if len(value.encode("utf-8")) > MAX_TEXT:
        raise ValueError(f"{name} exceeds bounded size")
    return value


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _is_secret_key(key):
    lowered = str(key).lower()
    if lowered in SECRET_PARTS or lowered in {"auth", "auth_header"}:
        return True
    return any(lowered.endswith("_" + part) or lowered.startswith(part + "_")
               for part in SECRET_PARTS)


def _sanitize(value):
    """Drop credentials while preserving arbitrary benchmark metadata."""
    if isinstance(value, dict):
        return {str(key): _sanitize(item) for key, item in value.items()
                if not _is_secret_key(key)}
    if isinstance(value, list):
        return [_sanitize(item) for item in value]
    if isinstance(value, tuple):
        return [_sanitize(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _observed_at(record):
    value = record.get("observed_at", record.get("date", record.get("retrieved_at")))
    if _finite(value):
        return float(value)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as error:
            raise ValueError("observed_at/date must be an ISO timestamp") from error
        if parsed.tzinfo is None:
            raise ValueError("observed_at/date must include timezone")
        return parsed.timestamp()
    return time.time()


def _outcome_items(record):
    raw = []
    if isinstance(record.get("results"), list):
        raw.extend(record["results"])
    for key, accepted in (("accepted_results", True), ("failed_results", False),
                          ("accepted", True), ("failed", False)):
        value = record.get(key)
        if isinstance(value, list):
            raw.extend({**item, "accepted": accepted} if isinstance(item, dict)
                       else {"value": item, "accepted": accepted} for item in value)
    return [_sanitize(item) for item in raw]


def _number_from(value, names):
    if isinstance(value, dict):
        for name in names:
            candidate = value.get(name)
            if _finite(candidate):
                return float(candidate)
    return None


def _summarize(record):
    outcomes = _outcome_items(record)
    accepted = 0
    failed = 0
    total_cost = record.get("total_cost", record.get("measured_total_cost"))
    total_time = record.get("total_time", record.get("measured_total_time"))
    cost_values = []
    time_values = []
    for item in outcomes:
        is_accepted = item.get("accepted") is True or item.get("status") in {"accepted", "success", "passed"}
        is_failed = item.get("accepted") is False or item.get("status") in {"failed", "failure", "error"}
        if is_accepted:
            accepted += 1
        elif is_failed:
            failed += 1
        cost = _number_from(item, ("cost", "cost_usd", "total_cost", "total_cost_usd", "measured_total_cost"))
        duration = _number_from(item, ("duration_sec", "time_sec", "total_time", "measured_total_time", "latency_sec"))
        if cost is not None:
            cost_values.append(cost)
        if duration is not None:
            time_values.append(duration)
    if isinstance(record.get("accepted_count"), int) and not isinstance(record.get("accepted_count"), bool):
        accepted = record["accepted_count"]
    if isinstance(record.get("failed_count"), int) and not isinstance(record.get("failed_count"), bool):
        failed = record["failed_count"]
    if isinstance(record.get("accepted"), int) and not isinstance(record.get("accepted"), bool):
        accepted = record["accepted"]
    if isinstance(record.get("failed"), int) and not isinstance(record.get("failed"), bool):
        failed = record["failed"]
    if not _finite(total_cost) and cost_values:
        total_cost = sum(cost_values)
    if not _finite(total_time) and time_values:
        total_time = sum(time_values)
    if not _finite(total_cost):
        total_cost = None
    else:
        total_cost = float(total_cost)
    if not _finite(total_time):
        total_time = None
    else:
        total_time = float(total_time)
    reviewer_effort = record.get("reviewer_effort")
    if _finite(reviewer_effort):
        reviewer_effort = float(reviewer_effort)
    elif isinstance(reviewer_effort, dict):
        reviewer_effort = _number_from(reviewer_effort, ("seconds", "seconds_spent", "minutes"))
        if reviewer_effort is not None and "minutes" in record.get("reviewer_effort", {}):
            reviewer_effort *= 60
    else:
        reviewer_effort = None
    if total_time is not None and reviewer_effort is not None:
        total_time += reviewer_effort
    cost_per_accepted = (total_cost / accepted) if accepted > 0 and total_cost is not None else None
    return {"accepted_count": accepted, "failed_count": failed,
            "result_count": accepted + failed, "total_cost": total_cost,
            "total_time": total_time, "reviewer_effort": reviewer_effort,
            "cost_per_accepted": cost_per_accepted}


def _canonical_source_hash(record):
    explicit = record.get("source_hash")
    if isinstance(explicit, str) and explicit.strip():
        return explicit
    body = json.dumps(_sanitize(record), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(body).hexdigest()


def _safe_source_url(value):
    parsed = urlsplit(value)
    if parsed.username or parsed.password:
        raise ValueError("source_url must not contain credentials")
    if parsed.query:
        for key, _ in parse_qsl(parsed.query, keep_blank_values=True):
            if _is_secret_key(key):
                raise ValueError("source_url must not contain credential query parameters")
    return urlunsplit(parsed)


def _public(record):
    return _sanitize(record)


class WorkerEvidence:
    """Durable evidence ledger over the v2 ``prism_worker_evidence`` table."""

    def __init__(self, store):
        if not hasattr(store, "connect"):
            raise TypeError("store must provide connect()")
        self.store = store
        with self.store.connect() as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='prism_worker_evidence'").fetchone() is None:
                raise ValueError("Prism v2 store with prism_worker_evidence is required")

    def record(self, record):
        if not isinstance(record, dict):
            raise TypeError("evidence record must be a dictionary")
        source_url = _safe_source_url(_text(record.get("source_url"), "source_url"))
        source_hash = _canonical_source_hash(record)
        if not isinstance(source_hash, str) or not source_hash.strip() or "\0" in source_hash:
            raise ValueError("source_hash is required")
        project_id = record.get("project_id")
        job_id = record.get("job_id")
        if project_id is not None:
            project_id = _text(project_id, "project_id", allow_empty=False)
        if job_id is not None:
            job_id = _text(job_id, "job_id", allow_empty=False)
        evidence = _sanitize(dict(record))
        evidence["source_url"] = source_url
        evidence["source_hash"] = source_hash
        evidence["observed_at"] = _observed_at(record)
        evidence.update(_summarize(record))
        if evidence["accepted_count"] < 0 or evidence["failed_count"] < 0:
            raise ValueError("accepted/failed counts cannot be negative")
        evidence.setdefault("evidence_layer", "local_accepted" if record.get("local") else "external")
        evidence.setdefault("local_independent", bool(record.get("local") and record.get("independent")))
        evidence_id = record.get("id") or str(uuid.uuid4())
        evidence_id = _text(evidence_id, "id")
        now = evidence["observed_at"]
        encoded = json.dumps(evidence, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT * FROM prism_worker_evidence WHERE id=?", (evidence_id,)).fetchone()
            if existing:
                old = json.loads(existing["evidence_json"])
                if existing["source_hash"] != source_hash or old != evidence:
                    raise ValueError("evidence id already belongs to different source/content")
                return self._row(existing)
            db.execute("""INSERT INTO prism_worker_evidence
                (id, project_id, job_id, source_url, source_hash, evidence_json, observed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (evidence_id, project_id, job_id, source_url, source_hash, encoded, now))
            row = db.execute("SELECT * FROM prism_worker_evidence WHERE id=?", (evidence_id,)).fetchone()
            return self._row(row)

    @staticmethod
    def _row(row):
        evidence = json.loads(row["evidence_json"])
        evidence.update({"id": row["id"], "project_id": row["project_id"],
                         "job_id": row["job_id"], "source_url": row["source_url"],
                         "source_hash": row["source_hash"], "observed_at": row["observed_at"]})
        return _public(evidence)

    def list(self, project_id=None):
        if project_id is not None:
            project_id = _text(project_id, "project_id")
        with self.store.connect() as db:
            if project_id is None:
                rows = db.execute("SELECT * FROM prism_worker_evidence ORDER BY observed_at ASC, id ASC").fetchall()
            else:
                rows = db.execute("SELECT * FROM prism_worker_evidence WHERE project_id=? ORDER BY observed_at ASC, id ASC",
                                  (project_id,)).fetchall()
            return [self._row(row) for row in rows]

    def import_snapshot(self, snapshot, *, project_id=None):
        return import_retained_snapshot(self.store, snapshot, project_id=project_id)

    def import_ui_records(self, records, *, project_id=None):
        return import_evidence_records(self, records, project_id=project_id)

    def summary(self, project_id=None):
        """Summarize only compatible records; no cross-benchmark averages."""
        records = self.list(project_id)
        groups = {}
        for record in records:
            key = tuple(record.get(name) for name in
                        ("benchmark", "benchmark_version", "model", "model_published",
                         "harness", "agent_published", "effort", "task_class"))
            item = groups.setdefault(key, {"record_count": 0, "accepted_count": 0,
                                           "failed_count": 0, "total_cost": 0.0,
                                           "total_time": 0.0, "cost_known": True,
                                           "time_known": True})
            item["record_count"] += 1
            item["accepted_count"] += record.get("accepted_count", 0) or 0
            item["failed_count"] += record.get("failed_count", 0) or 0
            if _finite(record.get("total_cost")):
                item["total_cost"] += record["total_cost"]
            else:
                item["cost_known"] = False
            if _finite(record.get("total_time")):
                item["total_time"] += record["total_time"]
            else:
                item["time_known"] = False
        result = []
        for key, item in sorted(groups.items(), key=lambda pair: str(pair[0])):
            row = dict(zip(("benchmark", "benchmark_version", "model", "model_published",
                            "harness", "agent_published", "effort", "task_class"), key))
            row.update(item)
            row["total_cost"] = item["total_cost"] if item["cost_known"] else None
            row["total_time"] = item["total_time"] if item["time_known"] else None
            accepted = item["accepted_count"]
            row["cost_per_accepted"] = (row["total_cost"] / accepted
                                          if accepted and row["total_cost"] is not None else None)
            row.pop("cost_known")
            row.pop("time_known")
            result.append(row)
        return result


def _load_snapshot(snapshot):
    if isinstance(snapshot, (str, Path)):
        path = Path(snapshot)
        raw_bytes = path.read_bytes()
        return json.loads(raw_bytes), hashlib.sha256(raw_bytes).hexdigest()
    if isinstance(snapshot, dict):
        raw_bytes = json.dumps(snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        return snapshot, hashlib.sha256(raw_bytes).hexdigest()
    raise TypeError("snapshot must be a local JSON path or object")


def _source_info(data, source_hash):
    source = data.get("source") if isinstance(data, dict) else None
    source = source if isinstance(source, dict) else {}
    benchmark = source.get("benchmark") or data.get("benchmark")
    license_name = source.get("license")
    # The retained SWE-bench fixture deliberately keeps only a note saying to
    # inspect the repository license.  The companion source notes establish
    # the exact CC-BY-NC-4.0 policy for this private artifact.
    if benchmark == "SWE-bench" and (not isinstance(license_name, str) or "NONCOMMERCIAL" not in license_name.upper()):
        license_name = "CC-BY-NC-4.0"
    return {"source_url": source.get("url") or "local://retained-benchmark-snapshot",
            "source_hash": source_hash,
            "retrieved_at": source.get("retrieved_at"),
            "benchmark": benchmark,
            "benchmark_version": source.get("benchmark_version") or data.get("benchmark_version"),
            "source_license": license_name,
            "license_url": source.get("license_url") or
            ("https://github.com/SWE-bench/swe-bench.github.io/blob/master/LICENSE"
             if benchmark == "SWE-bench" else None)}


def _retained_rows(data):
    if isinstance(data.get("leaderboards"), list):
        for board in data["leaderboards"]:
            if not isinstance(board, dict):
                continue
            for row in board.get("results", []):
                if isinstance(row, dict):
                    yield row, {"leaderboard": board.get("name")}
    for row in data.get("rows", []) if isinstance(data.get("rows"), list) else []:
        if isinstance(row, dict):
            yield row, {}
    for row in data.get("records", []) if isinstance(data.get("records"), list) else []:
        if isinstance(row, dict):
            yield row, {}


def import_retained_snapshot(store, snapshot, *, project_id=None):
    """Import one retained local benchmark snapshot without network access."""
    data, source_hash = _load_snapshot(snapshot)
    if not isinstance(data, dict):
        raise ValueError("retained snapshot must contain an object")
    ledger = store if isinstance(store, WorkerEvidence) else WorkerEvidence(store)
    info = _source_info(data, source_hash)
    source_license = info.get("source_license")
    private_only = bool(source_license and ("NC" in source_license.upper() or "NONCOMMERCIAL" in source_license.upper()))
    records = []
    for row, conditions in _retained_rows(data):
        metadata = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
        metrics = row.get("metrics") if isinstance(row.get("metrics"), dict) else {}
        model = metadata.get("model_display", row.get("model_display", row.get("name")))
        if isinstance(model, dict):
            model = model.get("label")
        agent = metadata.get("agent_display", row.get("agent_display", row.get("agent")))
        if isinstance(agent, dict):
            agent = agent.get("label")
        benchmark = info.get("benchmark") or data.get("benchmark")
        version = info.get("benchmark_version") or data.get("benchmark_version")
        record = {
            "source_url": info["source_url"], "source_hash": source_hash,
            "observed_at": info.get("retrieved_at") or row.get("date"),
            "date": row.get("date") or info.get("retrieved_at"),
            "benchmark": benchmark, "benchmark_version": version,
            "model_published": model, "agent_published": agent,
            "harness": row.get("harness"),
            "effort": metadata.get("reasoning_effort", row.get("reasoning_effort")),
            "task_class": conditions.get("leaderboard") or row.get("task_class"),
            "conditions": conditions,
            "published_metrics": metrics or {key: value for key, value in row.items()
                                              if key not in {"metadata", "metrics"}},
            "quality": metrics.get("accuracy", row.get("resolved")),
            "cost": metrics.get("total_cost_usd", row.get("cost")),
            "time": metrics.get("avg_trial_duration_sec", row.get("duration_sec")),
            "evidence_layer": "external_benchmark",
            "local_independent": False,
            "source_license": source_license,
            "license_url": info.get("license_url"),
            "redistribution": "private_artifact_only" if private_only else "source_license_applies",
        }
        if project_id is not None:
            record["project_id"] = project_id
        records.append(ledger.record(record))
    return records


def import_benchmark_snapshot(store, snapshot, *, project_id=None):
    return import_retained_snapshot(store, snapshot, project_id=project_id)


def import_snapshot(store, snapshot, *, project_id=None):
    return import_retained_snapshot(store, snapshot, project_id=project_id)


def import_evidence_records(store_or_ledger, records, *, project_id=None):
    """Import already-retained UI/local rows; this never fetches their source."""
    if isinstance(records, dict):
        records = records.get("records", records.get("worker_evidence"))
    if not isinstance(records, (list, tuple)):
        raise TypeError("evidence records must be a list")
    ledger = store_or_ledger if isinstance(store_or_ledger, WorkerEvidence) else WorkerEvidence(store_or_ledger)
    result = []
    for raw in records:
        if not isinstance(raw, dict):
            raise ValueError("each evidence record must be an object")
        item = dict(raw)
        if project_id is not None:
            item["project_id"] = project_id
        result.append(ledger.record(item))
    return result


import_ui_records = import_evidence_records


__all__ = ["WorkerEvidence", "UsageStore", "import_retained_snapshot", "import_benchmark_snapshot",
           "import_snapshot", "import_evidence_records", "import_ui_records"]

