CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    request_key TEXT UNIQUE NOT NULL,
    fingerprint TEXT NOT NULL,
    task TEXT NOT NULL,
    workspace TEXT NOT NULL,
    state TEXT NOT NULL,
    owner TEXT,
    token TEXT,
    version INTEGER NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    state TEXT NOT NULL,
    at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS native_runs (
    job_id TEXT PRIMARY KEY,
    runtime TEXT NOT NULL,
    native_id TEXT NOT NULL,
    UNIQUE(runtime, native_id)
);

CREATE TABLE IF NOT EXISTS attempts (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL,
    request_key TEXT UNIQUE NOT NULL,
    request_hash TEXT NOT NULL,
    runtime TEXT NOT NULL,
    route_id TEXT NOT NULL,
    owner_token TEXT NOT NULL,
    native_id TEXT,
    state TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_attempts_runtime_native
    ON attempts(runtime, native_id) WHERE native_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS reviews (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL,
    job_version INTEGER NOT NULL,
    fingerprint TEXT NOT NULL,
    manifest TEXT NOT NULL,
    checks TEXT NOT NULL,
    decision TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_reviews_job_id
    ON reviews(job_id, created_at DESC);
