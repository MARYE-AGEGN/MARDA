CREATE TABLE IF NOT EXISTS ai_usage_ledger (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL DEFAULT 'local',
    request_id TEXT NOT NULL DEFAULT '',
    conversation_id TEXT NOT NULL DEFAULT '',
    task_id TEXT NOT NULL DEFAULT '',
    provider TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    tier TEXT NOT NULL DEFAULT '',
    feature TEXT NOT NULL DEFAULT 'chat',
    status TEXT NOT NULL DEFAULT 'completed',
    input_tokens INTEGER NOT NULL DEFAULT 0 CHECK (input_tokens >= 0),
    output_tokens INTEGER NOT NULL DEFAULT 0 CHECK (output_tokens >= 0),
    cached_input_tokens INTEGER NOT NULL DEFAULT 0 CHECK (cached_input_tokens >= 0),
    token_source TEXT NOT NULL DEFAULT 'measured'
        CHECK (token_source IN ('measured', 'estimated', 'none')),
    estimated_cost_usd REAL NOT NULL DEFAULT 0.0,
    latency_ms REAL NOT NULL DEFAULT 0.0,
    is_local INTEGER NOT NULL DEFAULT 0 CHECK (is_local IN (0, 1)),
    error_code TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_ai_usage_owner_created
    ON ai_usage_ledger (owner_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_ai_usage_provider_model
    ON ai_usage_ledger (provider, model, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_ai_usage_feature
    ON ai_usage_ledger (feature, created_at DESC);

CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_items_fts USING fts5(
    item_id UNINDEXED,
    owner_id UNINDEXED,
    kind UNINDEXED,
    origin UNINDEXED,
    title,
    topic,
    summary,
    content,
    user_notes,
    tokenize = 'porter unicode61'
);

INSERT INTO knowledge_items_fts (item_id, owner_id, kind, origin, title, topic, summary, content, user_notes)
SELECT id, owner_id, kind, origin, title, topic, summary, content, user_notes
FROM knowledge_items;

CREATE TRIGGER IF NOT EXISTS trg_knowledge_items_fts_insert
AFTER INSERT ON knowledge_items
BEGIN
    INSERT INTO knowledge_items_fts (item_id, owner_id, kind, origin, title, topic, summary, content, user_notes)
    VALUES (new.id, new.owner_id, new.kind, new.origin, new.title, new.topic, new.summary, new.content, new.user_notes);
END;

CREATE TRIGGER IF NOT EXISTS trg_knowledge_items_fts_update
AFTER UPDATE ON knowledge_items
BEGIN
    DELETE FROM knowledge_items_fts WHERE item_id = old.id;
    INSERT INTO knowledge_items_fts (item_id, owner_id, kind, origin, title, topic, summary, content, user_notes)
    VALUES (new.id, new.owner_id, new.kind, new.origin, new.title, new.topic, new.summary, new.content, new.user_notes);
END;

CREATE TRIGGER IF NOT EXISTS trg_knowledge_items_fts_delete
AFTER DELETE ON knowledge_items
BEGIN
    DELETE FROM knowledge_items_fts WHERE item_id = old.id;
END;

CREATE VIRTUAL TABLE IF NOT EXISTS social_inbox_fts USING fts5(
    item_id UNINDEXED,
    owner_id UNINDEXED,
    platform UNINDEXED,
    item_type UNINDEXED,
    sender_name,
    sender_handle,
    related_post_excerpt,
    body,
    tokenize = 'porter unicode61'
);

INSERT INTO social_inbox_fts (item_id, owner_id, platform, item_type, sender_name, sender_handle, related_post_excerpt, body)
SELECT id, owner_id, platform, item_type, sender_name, sender_handle, related_post_excerpt, body
FROM social_inbox_items;

CREATE TRIGGER IF NOT EXISTS trg_social_inbox_fts_insert
AFTER INSERT ON social_inbox_items
BEGIN
    INSERT INTO social_inbox_fts (item_id, owner_id, platform, item_type, sender_name, sender_handle, related_post_excerpt, body)
    VALUES (new.id, new.owner_id, new.platform, new.item_type, new.sender_name, new.sender_handle, new.related_post_excerpt, new.body);
END;

CREATE TRIGGER IF NOT EXISTS trg_social_inbox_fts_update
AFTER UPDATE ON social_inbox_items
BEGIN
    DELETE FROM social_inbox_fts WHERE item_id = old.id;
    INSERT INTO social_inbox_fts (item_id, owner_id, platform, item_type, sender_name, sender_handle, related_post_excerpt, body)
    VALUES (new.id, new.owner_id, new.platform, new.item_type, new.sender_name, new.sender_handle, new.related_post_excerpt, new.body);
END;

CREATE TRIGGER IF NOT EXISTS trg_social_inbox_fts_delete
AFTER DELETE ON social_inbox_items
BEGIN
    DELETE FROM social_inbox_fts WHERE item_id = old.id;
END;

CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    message_id UNINDEXED,
    conversation_id UNINDEXED,
    role UNINDEXED,
    content,
    tokenize = 'porter unicode61'
);

INSERT INTO messages_fts (message_id, conversation_id, role, content)
SELECT CAST(id AS TEXT), conversation_id, role, content
FROM messages;

CREATE TRIGGER IF NOT EXISTS trg_messages_fts_insert
AFTER INSERT ON messages
BEGIN
    INSERT INTO messages_fts (message_id, conversation_id, role, content)
    VALUES (CAST(new.id AS TEXT), new.conversation_id, new.role, new.content);
END;

CREATE TRIGGER IF NOT EXISTS trg_messages_fts_update
AFTER UPDATE ON messages
BEGIN
    DELETE FROM messages_fts WHERE message_id = CAST(old.id AS TEXT);
    INSERT INTO messages_fts (message_id, conversation_id, role, content)
    VALUES (CAST(new.id AS TEXT), new.conversation_id, new.role, new.content);
END;

CREATE TRIGGER IF NOT EXISTS trg_messages_fts_delete
AFTER DELETE ON messages
BEGIN
    DELETE FROM messages_fts WHERE message_id = CAST(old.id AS TEXT);
END;
