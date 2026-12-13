ALTER TABLE prism_projects ADD COLUMN name TEXT NOT NULL DEFAULT '';
ALTER TABLE prism_projects ADD COLUMN goal TEXT NOT NULL DEFAULT '';
ALTER TABLE prism_projects ADD COLUMN revision INTEGER NOT NULL DEFAULT 1 CHECK(revision > 0);
ALTER TABLE prism_projects ADD COLUMN policy_json TEXT NOT NULL DEFAULT '{}';
ALTER TABLE prism_projects ADD COLUMN queue_paused INTEGER NOT NULL DEFAULT 0 CHECK(queue_paused IN (0,1));
ALTER TABLE prism_projects ADD COLUMN product_version TEXT NOT NULL DEFAULT '0.0.1';

CREATE TABLE prism_repositories (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES prism_projects(id),
    workspace TEXT NOT NULL,
    remote_identity TEXT,
    branch TEXT,
    commit_id TEXT,
    state TEXT NOT NULL DEFAULT 'local',
    UNIQUE(project_id,workspace)
);
CREATE TABLE prism_streams (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES prism_projects(id),
    parent_id TEXT REFERENCES prism_streams(id),
    name TEXT NOT NULL,
    role TEXT NOT NULL,
    paths_json TEXT NOT NULL DEFAULT '[]',
    dependencies_json TEXT NOT NULL DEFAULT '[]',
    contracts_json TEXT NOT NULL DEFAULT '[]',
    current_session_id TEXT,
    UNIQUE(project_id,name)
);
CREATE TABLE prism_tasks (
    job_id TEXT PRIMARY KEY REFERENCES jobs(id),
    project_id TEXT NOT NULL REFERENCES prism_projects(id),
    stream_id TEXT REFERENCES prism_streams(id),
    title TEXT NOT NULL,
    criteria_json TEXT NOT NULL DEFAULT '[]',
    paths_json TEXT NOT NULL DEFAULT '[]',
    dependencies_json TEXT NOT NULL DEFAULT '[]',
    acceptance_hash TEXT NOT NULL,
    repository_id TEXT REFERENCES prism_repositories(id),
    created_generation INTEGER NOT NULL CHECK(created_generation > 0)
);
CREATE TABLE prism_principals (
    id TEXT PRIMARY KEY,
    token_hash TEXT UNIQUE NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('operator','owner','worker','reviewer','host')),
    project_id TEXT REFERENCES prism_projects(id),
    generation INTEGER,
    session_id TEXT,
    allowed_actions_json TEXT NOT NULL,
    expires_at REAL NOT NULL,
    revoked INTEGER NOT NULL DEFAULT 0 CHECK(revoked IN (0,1))
);
CREATE TABLE external_commands (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES prism_projects(id),
    request_key TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    action TEXT NOT NULL,
    principal_id TEXT NOT NULL,
    generation INTEGER NOT NULL CHECK(generation > 0),
    expected_revision INTEGER NOT NULL,
    target_id TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('admitted','submitted','observed','unknown','reconciled','rejected')),
    handle_json TEXT,
    result_json TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(project_id,request_key)
);
CREATE TABLE native_sessions (
    id TEXT PRIMARY KEY,
    runtime TEXT NOT NULL,
    profile TEXT NOT NULL,
    native_session_id TEXT NOT NULL,
    account_pool_id TEXT,
    model TEXT,
    effort TEXT,
    workspace TEXT NOT NULL,
    handle_json TEXT NOT NULL,
    active_attempt_id TEXT UNIQUE,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(runtime,profile,native_session_id)
);
ALTER TABLE attempts ADD COLUMN session_ref TEXT REFERENCES native_sessions(id);
ALTER TABLE attempts ADD COLUMN native_handle_json TEXT;
ALTER TABLE attempts ADD COLUMN command_id TEXT REFERENCES external_commands(id);
ALTER TABLE attempts ADD COLUMN principal_id TEXT REFERENCES prism_principals(id);
ALTER TABLE attempts ADD COLUMN generation INTEGER;
DROP INDEX idx_attempts_runtime_native;
CREATE UNIQUE INDEX idx_attempts_runtime_native ON attempts(runtime,native_id)
    WHERE native_id IS NOT NULL AND session_ref IS NULL AND state IN ('dispatching','running','waiting_on_approval','needs_reconcile');
CREATE UNIQUE INDEX idx_attempts_session_active ON attempts(session_ref)
    WHERE session_ref IS NOT NULL AND state IN ('dispatching','running','waiting_on_approval','needs_reconcile');
ALTER TABLE native_runs RENAME TO native_runs_v1;
CREATE TABLE native_runs (
    job_id TEXT PRIMARY KEY,
    runtime TEXT NOT NULL,
    native_id TEXT NOT NULL
);
INSERT INTO native_runs SELECT job_id,runtime,native_id FROM native_runs_v1;
DROP TABLE native_runs_v1;

CREATE TABLE prism_project_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id TEXT NOT NULL REFERENCES prism_projects(id),
    object_type TEXT NOT NULL,
    object_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    principal_id TEXT NOT NULL,
    generation INTEGER NOT NULL,
    revision INTEGER NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    at REAL NOT NULL
);
CREATE INDEX idx_prism_events_project ON prism_project_events(project_id,seq);
CREATE TABLE prism_context_sources (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES prism_projects(id),
    kind TEXT NOT NULL,
    location TEXT NOT NULL,
    native_handle_json TEXT,
    sha256 TEXT,
    revision TEXT,
    availability TEXT NOT NULL CHECK(availability IN ('available','missing','stale','denied')),
    summary_json TEXT NOT NULL DEFAULT '{}',
    observed_at REAL NOT NULL,
    UNIQUE(project_id,kind,location)
);
CREATE TABLE prism_artifacts (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES prism_projects(id),
    job_id TEXT REFERENCES jobs(id),
    path TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    retention TEXT NOT NULL CHECK(retention IN ('source','result','evidence','disposable')),
    state TEXT NOT NULL DEFAULT 'retained',
    created_at REAL NOT NULL,
    UNIQUE(project_id,path)
);
CREATE TABLE prism_usage_snapshots (
    id TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    account_pool_id TEXT,
    profile_id TEXT NOT NULL,
    window_id TEXT NOT NULL,
    snapshot_json TEXT NOT NULL,
    checked_at REAL NOT NULL
);
CREATE INDEX idx_prism_usage_pool ON prism_usage_snapshots(provider,account_pool_id,window_id,checked_at);
CREATE TABLE prism_worker_evidence (
    id TEXT PRIMARY KEY,
    project_id TEXT REFERENCES prism_projects(id),
    job_id TEXT REFERENCES jobs(id),
    source_url TEXT NOT NULL,
    source_hash TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    observed_at REAL NOT NULL,
    UNIQUE(source_hash,id)
);
CREATE TABLE prism_github_bindings (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES prism_projects(id),
    repository_id TEXT NOT NULL REFERENCES prism_repositories(id),
    job_id TEXT REFERENCES jobs(id),
    binding_json TEXT NOT NULL,
    observed_at REAL NOT NULL,
    UNIQUE(repository_id,job_id)
);
