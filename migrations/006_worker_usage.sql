CREATE TABLE prism_native_usage (
    project_id TEXT NOT NULL REFERENCES prism_projects(id),
    native_source_id TEXT NOT NULL REFERENCES prism_context_sources(id),
    native_session_id TEXT NOT NULL CHECK(length(native_session_id) BETWEEN 1 AND 256),
    scope_key TEXT NOT NULL CHECK(length(scope_key) BETWEEN 1 AND 300),
    provider TEXT NOT NULL CHECK(provider IN ('codex','claude')),
    source_offset INTEGER NOT NULL CHECK(source_offset >= 0),
    input_tokens INTEGER NOT NULL CHECK(input_tokens BETWEEN 0 AND 9007199254740991),
    output_tokens INTEGER NOT NULL CHECK(output_tokens BETWEEN 0 AND 9007199254740991),
    cached_input_tokens INTEGER NOT NULL CHECK(cached_input_tokens BETWEEN 0 AND 9007199254740991),
    cache_write_input_tokens INTEGER NOT NULL CHECK(cache_write_input_tokens BETWEEN 0 AND 9007199254740991),
    observed_at REAL NOT NULL CHECK(observed_at > 0),
    PRIMARY KEY(project_id,native_source_id,native_session_id,scope_key)
);
CREATE INDEX idx_prism_native_usage_session
    ON prism_native_usage(project_id,native_session_id);
