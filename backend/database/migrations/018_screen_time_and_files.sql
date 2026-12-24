-- 018: Screen time tracking and recently opened files for Command Notch
-- Stores real local per-app foreground screen time and files opened through MARDA.

CREATE TABLE IF NOT EXISTS screen_time_daily (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    day TEXT NOT NULL,
    app_name TEXT NOT NULL,
    display_name TEXT NOT NULL,
    seconds INTEGER NOT NULL DEFAULT 0,
    last_title TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_screen_time_owner_day_app
    ON screen_time_daily(owner_id, day, app_name);

CREATE INDEX IF NOT EXISTS idx_screen_time_owner_day
    ON screen_time_daily(owner_id, day DESC, seconds DESC);

CREATE TABLE IF NOT EXISTS recent_opened_files (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    file_path TEXT NOT NULL,
    file_name TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'marda',
    opened_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_recent_files_owner_path
    ON recent_opened_files(owner_id, file_path);
