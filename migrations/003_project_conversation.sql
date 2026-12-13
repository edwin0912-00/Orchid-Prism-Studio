CREATE TABLE prism_messages (
    cursor INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    project_id TEXT NOT NULL REFERENCES prism_projects(id),
    kind TEXT NOT NULL CHECK(kind IN ('user','assistant','tool','status','approval','system')),
    author_kind TEXT NOT NULL CHECK(author_kind IN ('user','owner','worker','system')),
    author_display TEXT NOT NULL,
    text TEXT NOT NULL CHECK(length(text) <= 65536),
    parent_message_id TEXT,
    parent_native_item_id TEXT,
    native_child_id TEXT,
    stream_id TEXT REFERENCES prism_streams(id),
    native_source_id TEXT REFERENCES prism_context_sources(id),
    native_item_id TEXT,
    native_session_id TEXT,
    native_turn_id TEXT,
    command_id TEXT REFERENCES external_commands(id),
    native_text_sha256 TEXT,
    sent_prompt_sha256 TEXT,
    visibility TEXT NOT NULL CHECK(visibility IN ('public','private')),
    observed_state TEXT NOT NULL CHECK(observed_state IN ('accepted','submitted','completed','unknown','rejected','blocked','running','waiting_on_approval','failed','unverified')),
    created_at REAL NOT NULL,
    UNIQUE(project_id,id),
    UNIQUE(project_id,command_id),
    FOREIGN KEY(project_id,parent_message_id) REFERENCES prism_messages(project_id,id),
    UNIQUE(native_source_id,native_item_id)
);
CREATE INDEX idx_prism_messages_project_cursor ON prism_messages(project_id,cursor);

CREATE TABLE prism_session_bindings (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES prism_projects(id),
    runtime TEXT NOT NULL CHECK(runtime IN ('codex','claude','antigravity')),
    route_id TEXT NOT NULL,
    profile_scope TEXT NOT NULL,
    native_session_id TEXT NOT NULL,
    workspace TEXT NOT NULL,
    stream_id TEXT REFERENCES prism_streams(id),
    source_id TEXT NOT NULL REFERENCES prism_context_sources(id),
    owner_generation INTEGER NOT NULL CHECK(owner_generation > 0),
    state TEXT NOT NULL CHECK(state IN ('attached','active','idle','stale','unknown')),
    created_at REAL NOT NULL,
    UNIQUE(runtime,profile_scope,native_session_id),
    UNIQUE(project_id,source_id)
);
CREATE INDEX idx_prism_bindings_project ON prism_session_bindings(project_id,created_at);

CREATE UNIQUE INDEX idx_prism_one_active_send ON external_commands(project_id)
    WHERE action='conversation.send' AND state IN ('submitted','unknown');
CREATE UNIQUE INDEX idx_prism_one_admitted_send ON external_commands(project_id)
    WHERE action='conversation.send' AND state='admitted';

CREATE TABLE prism_native_cursors (
    source_id TEXT PRIMARY KEY REFERENCES prism_context_sources(id),
    project_id TEXT NOT NULL REFERENCES prism_projects(id),
    source_device INTEGER NOT NULL,
    source_inode INTEGER NOT NULL,
    committed_byte_offset INTEGER NOT NULL CHECK(committed_byte_offset >= 0),
    committed_prefix_sha256 TEXT NOT NULL,
    last_item_id TEXT,
    observed_at REAL NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('current','stale','unknown'))
);
