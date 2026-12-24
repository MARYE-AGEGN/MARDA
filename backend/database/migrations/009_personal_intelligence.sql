CREATE TABLE IF NOT EXISTS knowledge_items (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'note' CHECK (kind IN (
        'paper', 'article', 'social_discussion', 'reddit_post', 'telegram_message',
        'linkedin_discussion', 'link', 'document', 'note', 'media', 'idea',
        'explanation', 'opportunity', 'decision', 'lesson', 'email', 'other')),
    title TEXT NOT NULL CHECK (length(trim(title)) BETWEEN 1 AND 300),
    content TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    canonical_key TEXT NOT NULL DEFAULT '',
    content_hash TEXT NOT NULL DEFAULT '',
    origin TEXT NOT NULL DEFAULT 'manual',
    origin_ref TEXT NOT NULL DEFAULT '',
    topic TEXT NOT NULL DEFAULT '',
    project_id TEXT REFERENCES workspace_projects(id) ON DELETE SET NULL,
    user_notes TEXT NOT NULL DEFAULT '',
    source_date TEXT,
    retention_days INTEGER CHECK (retention_days IS NULL OR retention_days > 0),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_knowledge_items_owner_updated
    ON knowledge_items (owner_id, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_knowledge_items_owner_kind
    ON knowledge_items (owner_id, kind);
CREATE INDEX IF NOT EXISTS idx_knowledge_items_owner_origin
    ON knowledge_items (owner_id, origin);
CREATE INDEX IF NOT EXISTS idx_knowledge_items_project
    ON knowledge_items (owner_id, project_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_knowledge_items_canonical
    ON knowledge_items (owner_id, canonical_key) WHERE canonical_key != '';
CREATE TABLE IF NOT EXISTS knowledge_item_tags (
    item_id TEXT NOT NULL REFERENCES knowledge_items(id) ON DELETE CASCADE,
    tag TEXT NOT NULL CHECK (length(trim(tag)) BETWEEN 1 AND 40),
    PRIMARY KEY (item_id, tag)
);
CREATE INDEX IF NOT EXISTS idx_knowledge_item_tags_tag
    ON knowledge_item_tags (tag COLLATE NOCASE);
CREATE TABLE IF NOT EXISTS knowledge_collections (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    name TEXT NOT NULL CHECK (length(trim(name)) BETWEEN 1 AND 120),
    description TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_knowledge_collections_name
    ON knowledge_collections (owner_id, name COLLATE NOCASE);
CREATE TABLE IF NOT EXISTS knowledge_collection_items (
    collection_id TEXT NOT NULL REFERENCES knowledge_collections(id) ON DELETE CASCADE,
    item_id TEXT NOT NULL REFERENCES knowledge_items(id) ON DELETE CASCADE,
    added_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (collection_id, item_id)
);
ALTER TABLE workspace_projects ADD COLUMN goals TEXT NOT NULL DEFAULT '[]';
ALTER TABLE workspace_projects ADD COLUMN priority TEXT NOT NULL DEFAULT 'normal'
    CHECK (priority IN ('low', 'normal', 'high'));
ALTER TABLE workspace_projects ADD COLUMN deadline_at TEXT;
ALTER TABLE workspace_projects ADD COLUMN stage TEXT NOT NULL DEFAULT 'planning'
    CHECK (stage IN ('idea', 'planning', 'in_progress', 'on_hold', 'completed'));
CREATE TABLE IF NOT EXISTS project_milestones (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    project_id TEXT NOT NULL REFERENCES workspace_projects(id) ON DELETE CASCADE,
    title TEXT NOT NULL CHECK (length(trim(title)) BETWEEN 1 AND 200),
    description TEXT NOT NULL DEFAULT '',
    due_at TEXT,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'done')),
    position INTEGER NOT NULL DEFAULT 0,
    completed_at TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_project_milestones_project
    ON project_milestones (owner_id, project_id, position);
ALTER TABLE workspace_tasks ADD COLUMN milestone_id TEXT
    REFERENCES project_milestones(id) ON DELETE SET NULL;
CREATE TABLE IF NOT EXISTS project_decisions (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    project_id TEXT NOT NULL REFERENCES workspace_projects(id) ON DELETE CASCADE,
    title TEXT NOT NULL CHECK (length(trim(title)) BETWEEN 1 AND 200),
    rationale TEXT NOT NULL DEFAULT '',
    decided_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_project_decisions_project
    ON project_decisions (owner_id, project_id, decided_at DESC);
CREATE TABLE IF NOT EXISTS project_knowledge_links (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    project_id TEXT NOT NULL REFERENCES workspace_projects(id) ON DELETE CASCADE,
    knowledge_id TEXT NOT NULL REFERENCES knowledge_items(id) ON DELETE CASCADE,
    relevance_score REAL NOT NULL DEFAULT 0,
    reason TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'suggested'
        CHECK (status IN ('suggested', 'accepted', 'rejected')),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    decided_at TEXT,
    UNIQUE (project_id, knowledge_id)
);
CREATE INDEX IF NOT EXISTS idx_project_knowledge_links_status
    ON project_knowledge_links (owner_id, status);
CREATE TABLE IF NOT EXISTS project_history (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    owner_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    action TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_project_history_project
    ON project_history (owner_id, project_id, sequence);
ALTER TABLE workspace_calendar_events ADD COLUMN external_provider TEXT;
ALTER TABLE workspace_calendar_events ADD COLUMN external_id TEXT;
ALTER TABLE workspace_calendar_events ADD COLUMN sync_status TEXT NOT NULL DEFAULT 'local';
CREATE TABLE IF NOT EXISTS calendar_connections (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'not_connected'
        CHECK (status IN ('not_connected', 'connected', 'error')),
    account_label TEXT NOT NULL DEFAULT '',
    credential_ref TEXT,
    last_sync_at TEXT,
    last_error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (owner_id, provider)
);
CREATE TABLE IF NOT EXISTS calendar_sync_log (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    direction TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('succeeded', 'failed')),
    detail TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS planner_proposals (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    rationale TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(payload_json)),
    status TEXT NOT NULL DEFAULT 'proposed'
        CHECK (status IN ('proposed', 'approved', 'rejected', 'applied', 'failed')),
    source TEXT NOT NULL DEFAULT 'planner',
    result_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(result_json)),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    decided_at TEXT,
    applied_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_planner_proposals_owner_status
    ON planner_proposals (owner_id, status, created_at DESC);
CREATE TABLE IF NOT EXISTS routines (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('morning_briefing', 'daily_review', 'weekly_review', 'research_poll', 'retention_purge')),
    name TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    time_of_day TEXT NOT NULL DEFAULT '08:00',
    weekday INTEGER CHECK (weekday IS NULL OR weekday BETWEEN 0 AND 6),
    interval_minutes INTEGER CHECK (interval_minutes IS NULL OR interval_minutes >= 5),
    timezone TEXT NOT NULL DEFAULT 'UTC',
    next_run_at TEXT,
    last_run_at TEXT,
    last_status TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (owner_id, kind)
);
CREATE INDEX IF NOT EXISTS idx_routines_due ON routines (enabled, next_run_at);
CREATE TABLE IF NOT EXISTS routine_runs (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    routine_id TEXT NOT NULL REFERENCES routines(id) ON DELETE CASCADE,
    run_key TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('running', 'succeeded', 'failed')),
    output_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(output_json)),
    error TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    finished_at TEXT,
    UNIQUE (routine_id, run_key)
);
CREATE TABLE IF NOT EXISTS app_notifications (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    source TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'general',
    priority TEXT NOT NULL DEFAULT 'normal' CHECK (priority IN ('low', 'normal', 'high', 'urgent')),
    title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    reference_type TEXT NOT NULL DEFAULT '',
    reference_id TEXT NOT NULL DEFAULT '',
    recommendation TEXT NOT NULL DEFAULT '',
    event_key TEXT NOT NULL,
    is_read INTEGER NOT NULL DEFAULT 0 CHECK (is_read IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (owner_id, event_key)
);
CREATE INDEX IF NOT EXISTS idx_app_notifications_owner
    ON app_notifications (owner_id, is_read, created_at DESC);
CREATE TABLE IF NOT EXISTS permission_requests (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    action_type TEXT NOT NULL,
    summary TEXT NOT NULL,
    risk TEXT NOT NULL DEFAULT 'medium' CHECK (risk IN ('low', 'medium', 'high')),
    payload_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(payload_json)),
    requested_by TEXT NOT NULL DEFAULT 'agent',
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'approved', 'denied', 'executed', 'failed', 'expired', 'revoked')),
    result_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(result_json)),
    expires_at TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    decided_at TEXT,
    executed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_permission_requests_owner
    ON permission_requests (owner_id, status, created_at DESC);
CREATE TABLE IF NOT EXISTS permission_audit (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    owner_id TEXT NOT NULL,
    request_id TEXT,
    event TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS research_sources (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('rss', 'arxiv')),
    label TEXT NOT NULL,
    target TEXT NOT NULL,
    topic TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    last_fetch_at TEXT,
    last_status TEXT NOT NULL DEFAULT '',
    last_error TEXT NOT NULL DEFAULT '',
    items_total INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (owner_id, kind, target)
);
CREATE TABLE IF NOT EXISTS trend_reports (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    window_days INTEGER NOT NULL,
    payload_json TEXT NOT NULL CHECK (json_valid(payload_json)),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS scheduler_jobs (
    name TEXT PRIMARY KEY,
    last_started_at TEXT,
    last_finished_at TEXT,
    last_status TEXT NOT NULL DEFAULT 'idle',
    last_error TEXT NOT NULL DEFAULT '',
    run_count INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS system_settings (
    owner_id TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (owner_id, key)
)
