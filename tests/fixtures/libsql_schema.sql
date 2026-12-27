-- The schema of the last version that stored in libSQL (main at 9d5f4dd), as its server
-- holds it. Frozen: tests/test_migrate_to_postgres_cli.py builds its sources from it.

CREATE TABLE audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    user_id TEXT NOT NULL,
    device TEXT,
    prompt_hash TEXT NOT NULL,
    prompt_preview TEXT,
    response_hash TEXT,
    response_preview TEXT,
    model_used TEXT,
    tokens_used INTEGER,
    was_duplicate_blocked INTEGER NOT NULL DEFAULT 0,
    suspicious_pattern TEXT,
    success INTEGER NOT NULL DEFAULT 1,
    error_message TEXT,
    pii_detected_input INTEGER NOT NULL DEFAULT 0,
    pii_detected_output INTEGER NOT NULL DEFAULT 0,
    pii_entities TEXT,
    role TEXT,
    denied_permission TEXT,
    session_id TEXT,
    dedup_key TEXT,
    pattern_role TEXT,
    pattern_action TEXT,
    profile TEXT,
    ingress TEXT,
    message_count INTEGER,
    input_tokens INTEGER,
    output_tokens INTEGER,
    streamed INTEGER NOT NULL DEFAULT 0,
    has_tool_calls INTEGER NOT NULL DEFAULT 0,
    conversation_key TEXT,
    limit_exceeded TEXT,
    ignored_params TEXT,
    write_id TEXT,
    provider TEXT,
    upstream_model TEXT,
    provider_trust TEXT,
    pii_input_relaxed INTEGER NOT NULL DEFAULT 0,
    usage_estimated INTEGER NOT NULL DEFAULT 0,
    streamed_realtime INTEGER NOT NULL DEFAULT 0,
    reasoning_shown INTEGER NOT NULL DEFAULT 0,
    stream_redaction_divergence INTEGER NOT NULL DEFAULT 0,
    completion_id TEXT,
    request_id TEXT,
    attempt INTEGER,
    route_model TEXT,
    fallback_reason TEXT,
    skipped_providers TEXT,
    cache_read_tokens INTEGER,
    cache_write_tokens INTEGER,
    semantic_outcome TEXT,
    semantic_match_id INTEGER,
    semantic_similarity REAL
);

CREATE TABLE users (
    user_id TEXT PRIMARY KEY NOT NULL,
    role TEXT NOT NULL,
    token_hash TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    token_budget_daily INTEGER,
    requests_per_minute INTEGER
);

CREATE TABLE chat_sessions (
    session_id TEXT PRIMARY KEY NOT NULL,
    user_id TEXT NOT NULL,
    title TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE chat_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL,
    prompt TEXT,
    model_used TEXT,
    tokens_used INTEGER,
    audit_id INTEGER,
    pii_redacted INTEGER NOT NULL DEFAULT 0,
    pii_entities TEXT,
    pattern TEXT,
    required_permission TEXT,
    first_query_at TEXT,
    detail TEXT,
    history_trimmed INTEGER
);

CREATE TABLE usage_daily (
    user_id TEXT NOT NULL,
    day TEXT NOT NULL,                       -- 'YYYY-MM-DD', UTC, from the database clock
    requests INTEGER NOT NULL DEFAULT 0,     -- authorized attempts today
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    unsplit_tokens INTEGER NOT NULL DEFAULT 0,   -- total_tokens of calls with no split reported
    window_start INTEGER NOT NULL,           -- unix minute of the current rate window
    window_requests INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, day)
);

CREATE TABLE action_decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    audit_id INTEGER,                 -- audit_logs.id of the request; NULL for direct calls
    session_id TEXT,
    user_id TEXT NOT NULL,
    role TEXT NOT NULL,
    tool_call_id TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    operation_kind TEXT,              -- NULL for tool.unknown / tool.malformed
    target_preview TEXT,              -- first 500 chars of the target the rule judged
    arguments_hash TEXT NOT NULL,     -- hash_prompt over the raw arguments string
    arguments_preview TEXT,           -- first 500 chars of the raw arguments string
    decision TEXT NOT NULL,           -- allow | flag | deny
    rule TEXT NOT NULL,
    reason TEXT NOT NULL,             -- the fixed-template reason (orchestrator decision)
    granted_by TEXT,                  -- the action permission, when one lifted the rule
    classifications TEXT NOT NULL,    -- JSON array: [{rule, kind, detail}], every one
    policy_digest TEXT NOT NULL,
    write_id TEXT,                    -- "<batch hex>:<index>"; NULL for an unkeyed direct call
    -- PRD-023 STORY-008 (D21, Section 6.9): the gateway columns, in mapping order.
    surface TEXT NOT NULL DEFAULT 'v1',
    mcp_server TEXT,
    skills TEXT,
    arguments_canonical_hash TEXT,
    linked_decision_id INTEGER,
    outcome TEXT,
    duration_ms INTEGER,
    result_bytes INTEGER,
    result_hash TEXT,
    result_flags TEXT,
    mcp_config_digest TEXT
);

CREATE TABLE dedup_embeddings (
    audit_id INTEGER PRIMARY KEY,
    user_id TEXT NOT NULL,
    context_hash TEXT NOT NULL,
    model_version TEXT NOT NULL,
    embedding BLOB NOT NULL,
    veto_hash TEXT NOT NULL,
    timestamp TEXT NOT NULL
);

CREATE INDEX idx_action_decisions_audit ON action_decisions(audit_id);

CREATE INDEX idx_action_decisions_link ON action_decisions(user_id, arguments_canonical_hash);

CREATE INDEX idx_action_decisions_user_ts ON action_decisions(user_id, timestamp);

CREATE UNIQUE INDEX idx_action_decisions_write_id ON action_decisions(write_id);

CREATE INDEX idx_audit_logs_dedup ON audit_logs(user_id, dedup_key, timestamp);

CREATE UNIQUE INDEX idx_audit_logs_write_id ON audit_logs(write_id);

CREATE INDEX idx_chat_messages_session_id ON chat_messages(session_id, id);

CREATE INDEX idx_chat_sessions_user_updated ON chat_sessions(user_id, updated_at DESC);

CREATE INDEX idx_dedup_embeddings_scope ON dedup_embeddings(user_id, context_hash, timestamp);

CREATE INDEX idx_dedup_embeddings_ts ON dedup_embeddings(timestamp);

CREATE UNIQUE INDEX idx_users_token_hash ON users(token_hash);
