-- Phase Reliability & Storage Management:
-- Separate media lifecycle registry, conversation metadata, curated long-term memory,
-- and sanitized tool execution audit logs inside MARDA's existing SQLite database.

CREATE TABLE IF NOT EXISTS media_registry (
    media_id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    media_type TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'temporary_capture',
    source TEXT NOT NULL DEFAULT 'desktop',
    title TEXT NOT NULL DEFAULT '',
    file_path TEXT NOT NULL,
    mime_type TEXT NOT NULL DEFAULT 'image/png',
    file_size INTEGER NOT NULL DEFAULT 0,
    width INTEGER NOT NULL DEFAULT 0,
    height INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    expires_at TEXT DEFAULT NULL,
    retention_policy TEXT NOT NULL DEFAULT 'temporary_24h',
    is_pinned INTEGER NOT NULL DEFAULT 0,
    conversation_id TEXT NOT NULL DEFAULT '',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    deleted_at TEXT DEFAULT NULL
);

CREATE INDEX IF NOT EXISTS idx_media_owner_cat_del_created
    ON media_registry (owner_id, category, deleted_at, created_at DESC);

CREATE TABLE IF NOT EXISTS agent_conversations (
    conversation_id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT 'Voice Conversation',
    channel TEXT NOT NULL DEFAULT 'voice',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_agent_conversations_owner_updated
    ON agent_conversations (owner_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS long_term_memories (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    topic TEXT NOT NULL DEFAULT 'general',
    category TEXT NOT NULL DEFAULT 'preference',
    content TEXT NOT NULL,
    origin_type TEXT NOT NULL DEFAULT 'confirmed_user_fact',
    source_conversation_id TEXT NOT NULL DEFAULT '',
    source_excerpt TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_lt_memories_owner_topic_updated
    ON long_term_memories (owner_id, topic, updated_at DESC);

CREATE TABLE IF NOT EXISTS tool_execution_audit (
    execution_id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL DEFAULT '',
    user_request TEXT NOT NULL DEFAULT '',
    tool_name TEXT NOT NULL,
    arguments_json TEXT NOT NULL DEFAULT '{}',
    permission_decision TEXT NOT NULL DEFAULT 'allowed',
    status TEXT NOT NULL,
    success INTEGER NOT NULL DEFAULT 0,
    verified INTEGER NOT NULL DEFAULT 0,
    verification_method TEXT NOT NULL DEFAULT '',
    evidence_json TEXT NOT NULL DEFAULT '{}',
    error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tool_audit_owner_created
    ON tool_execution_audit (owner_id, created_at DESC);
