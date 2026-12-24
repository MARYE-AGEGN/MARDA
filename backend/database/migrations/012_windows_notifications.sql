ALTER TABLE app_notifications ADD COLUMN source_app TEXT NOT NULL DEFAULT '';
ALTER TABLE app_notifications ADD COLUMN source_app_id TEXT NOT NULL DEFAULT '';
ALTER TABLE app_notifications ADD COLUMN native_notification_id TEXT NOT NULL DEFAULT '';
ALTER TABLE app_notifications ADD COLUMN received_at TEXT;
ALTER TABLE app_notifications ADD COLUMN acquired_at TEXT;
ALTER TABLE app_notifications ADD COLUMN severity TEXT NOT NULL DEFAULT 'normal'
    CHECK (severity IN ('low', 'normal', 'high', 'critical'));
ALTER TABLE app_notifications ADD COLUMN is_archived INTEGER NOT NULL DEFAULT 0
    CHECK (is_archived IN (0, 1));
ALTER TABLE app_notifications ADD COLUMN is_dismissed INTEGER NOT NULL DEFAULT 0
    CHECK (is_dismissed IN (0, 1));
ALTER TABLE app_notifications ADD COLUMN duplicate_fingerprint TEXT NOT NULL DEFAULT '';
ALTER TABLE app_notifications ADD COLUMN metadata_json TEXT NOT NULL DEFAULT '{}'
    CHECK (json_valid(metadata_json));
ALTER TABLE app_notifications ADD COLUMN ai_summary TEXT NOT NULL DEFAULT '';
ALTER TABLE app_notifications ADD COLUMN suggested_actions_json TEXT NOT NULL DEFAULT '[]'
    CHECK (json_valid(suggested_actions_json));
ALTER TABLE app_notifications ADD COLUMN requires_response INTEGER NOT NULL DEFAULT 0
    CHECK (requires_response IN (0, 1));
ALTER TABLE app_notifications ADD COLUMN processing_status TEXT NOT NULL DEFAULT 'processed'
    CHECK (processing_status IN ('pending', 'processed', 'failed'));

CREATE INDEX IF NOT EXISTS idx_app_notifications_fingerprint
    ON app_notifications (owner_id, duplicate_fingerprint)
    WHERE duplicate_fingerprint != '';
CREATE INDEX IF NOT EXISTS idx_app_notifications_app_cat
    ON app_notifications (owner_id, source_app, category, is_archived, created_at DESC);

CREATE TABLE IF NOT EXISTS notification_app_rules (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    app_pattern TEXT NOT NULL,
    default_category TEXT NOT NULL DEFAULT '',
    priority_override TEXT NOT NULL DEFAULT '',
    muted INTEGER NOT NULL DEFAULT 0 CHECK (muted IN (0, 1)),
    auto_archive INTEGER NOT NULL DEFAULT 0 CHECK (auto_archive IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (owner_id, app_pattern COLLATE NOCASE)
);

CREATE TABLE IF NOT EXISTS notification_listener_state (
    owner_id TEXT PRIMARY KEY,
    enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    access_status TEXT NOT NULL DEFAULT 'unknown',
    os_supported INTEGER NOT NULL DEFAULT 1,
    last_poll_at TEXT,
    last_success_at TEXT,
    last_error TEXT NOT NULL DEFAULT '',
    consecutive_errors INTEGER NOT NULL DEFAULT 0,
    retry_after TEXT,
    acquired_total INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
