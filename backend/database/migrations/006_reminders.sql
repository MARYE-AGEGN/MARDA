CREATE TABLE IF NOT EXISTS workspace_reminders (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    title TEXT NOT NULL CHECK (length(trim(title)) BETWEEN 1 AND 200),
    description TEXT NOT NULL DEFAULT '',
    task_id TEXT REFERENCES workspace_tasks(id) ON DELETE SET NULL,
    event_id TEXT REFERENCES workspace_calendar_events(id) ON DELETE SET NULL,
    scheduled_at TEXT NOT NULL,
    timezone TEXT NOT NULL,
    recurrence_rule TEXT
        CHECK (recurrence_rule IN ('daily', 'weekly', 'monthly') OR recurrence_rule IS NULL),
    snoozed_until TEXT,
    status TEXT NOT NULL DEFAULT 'scheduled'
        CHECK (status IN ('scheduled', 'completed', 'dismissed')),
    last_fired_at TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK (task_id IS NULL OR event_id IS NULL),
    CHECK (length(trim(timezone)) BETWEEN 1 AND 64)
);
CREATE INDEX IF NOT EXISTS idx_workspace_reminders_due
    ON workspace_reminders (owner_id, status, scheduled_at);

CREATE TABLE IF NOT EXISTS workspace_reminder_history (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    owner_id TEXT NOT NULL,
    reminder_id TEXT NOT NULL,
    action TEXT NOT NULL
        CHECK (action IN ('created', 'updated', 'snoozed', 'fired', 'dismissed', 'deleted')),
    changed_fields TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(changed_fields)),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_workspace_reminder_history_owner
    ON workspace_reminder_history (owner_id, reminder_id, sequence);
