ALTER TABLE workspace_tasks
    ADD COLUMN recurrence_rule TEXT
        CHECK (recurrence_rule IN ('daily', 'weekly', 'monthly') OR recurrence_rule IS NULL);
ALTER TABLE workspace_tasks
    ADD COLUMN recurrence_timezone TEXT;
ALTER TABLE workspace_tasks
    ADD COLUMN recurrence_parent_id TEXT
        REFERENCES workspace_tasks(id) ON DELETE SET NULL;
ALTER TABLE workspace_tasks
    ADD COLUMN recurrence_next_task_id TEXT
        REFERENCES workspace_tasks(id) ON DELETE SET NULL;
CREATE INDEX IF NOT EXISTS idx_workspace_tasks_recurrence_parent
    ON workspace_tasks (owner_id, recurrence_parent_id);

CREATE TABLE IF NOT EXISTS workspace_calendar_events (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    title TEXT NOT NULL CHECK (length(trim(title)) BETWEEN 1 AND 200),
    description TEXT NOT NULL DEFAULT '',
    starts_at TEXT NOT NULL,
    ends_at TEXT NOT NULL,
    timezone TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK (starts_at < ends_at),
    CHECK (length(trim(timezone)) BETWEEN 1 AND 64)
);
CREATE INDEX IF NOT EXISTS idx_workspace_calendar_events_owner_range
    ON workspace_calendar_events (owner_id, starts_at, ends_at);
