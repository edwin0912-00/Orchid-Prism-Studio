CREATE TABLE prism_peer_rounds (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES prism_projects(id),
    request_key TEXT NOT NULL,
    question TEXT NOT NULL,
    owner_generation INTEGER NOT NULL,
    owner_session_id TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('collecting','revealed','decided')),
    choice TEXT,
    rationale TEXT,
    decision_sources_json TEXT,
    created_at REAL NOT NULL,
    UNIQUE(project_id, request_key)
);
CREATE TABLE prism_peer_entries (
    id TEXT PRIMARY KEY,
    round_id TEXT NOT NULL REFERENCES prism_peer_rounds(id),
    request_key TEXT NOT NULL,
    actor TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('proposal','challenge','revised_proposal')),
    text TEXT NOT NULL,
    source_refs_json TEXT NOT NULL,
    route_receipt_json TEXT NOT NULL,
    created_at REAL NOT NULL,
    UNIQUE(round_id, request_key)
);
CREATE INDEX idx_prism_peer_entries_round
    ON prism_peer_entries(round_id, created_at, id);
