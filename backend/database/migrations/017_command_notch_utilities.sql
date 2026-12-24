-- 017: Command Notch & Desktop Utility Suite tables
-- Stores local clipboard history, scratchpad notes, drop-shelf items, and focus timer sessions.

CREATE TABLE IF NOT EXISTS clipboard_history (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    content TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'text',
    pinned INTEGER NOT NULL DEFAULT 0,
    source_hint TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_clipboard_owner_hash
    ON clipboard_history(owner_id, content_hash);

CREATE INDEX IF NOT EXISTS idx_clipboard_owner_order
    ON clipboard_history(owner_id, pinned DESC, updated_at DESC);

CREATE TABLE IF NOT EXISTS quick_scratchpad (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT 'Quick Scratchpad',
    content TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_scratchpad_owner
    ON quick_scratchpad(owner_id);

CREATE TABLE IF NOT EXISTS utility_shelf_items (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    item_type TEXT NOT NULL,
    label TEXT NOT NULL,
    file_path TEXT NOT NULL DEFAULT '',
    mime_type TEXT NOT NULL DEFAULT '',
    size_bytes INTEGER NOT NULL DEFAULT 0,
    text_content TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_shelf_owner_created
    ON utility_shelf_items(owner_id, created_at DESC);

CREATE TABLE IF NOT EXISTS utility_focus_sessions (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'focus',
    label TEXT NOT NULL DEFAULT '',
    project_id TEXT NOT NULL DEFAULT '',
    planned_minutes INTEGER NOT NULL DEFAULT 25,
    actual_seconds INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'completed',
    started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    completed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_focus_owner_completed
    ON utility_focus_sessions(owner_id, completed_at DESC);
