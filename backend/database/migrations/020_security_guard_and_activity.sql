CREATE TABLE IF NOT EXISTS laptop_activity_events (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL DEFAULT 'local',
    event_type TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'app',
    actor TEXT NOT NULL DEFAULT '',
    app_name TEXT NOT NULL DEFAULT '',
    display_name TEXT NOT NULL DEFAULT '',
    window_title TEXT NOT NULL DEFAULT '',
    social_platform TEXT NOT NULL DEFAULT '',
    suspicious INTEGER NOT NULL DEFAULT 0,
    risk_reason TEXT NOT NULL DEFAULT '',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_laptop_activity_owner_created
    ON laptop_activity_events(owner_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_laptop_activity_owner_category
    ON laptop_activity_events(owner_id, category, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_laptop_activity_owner_suspicious
    ON laptop_activity_events(owner_id, suspicious, created_at DESC);

CREATE TABLE IF NOT EXISTS security_alerts (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL DEFAULT 'local',
    severity TEXT NOT NULL DEFAULT 'high',
    rule_code TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    app_name TEXT NOT NULL DEFAULT '',
    window_title TEXT NOT NULL DEFAULT '',
    social_platform TEXT NOT NULL DEFAULT '',
    screenshot_path TEXT NOT NULL DEFAULT '',
    evidence_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'open',
    created_at TEXT NOT NULL,
    resolved_at TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_security_alerts_owner_status
    ON security_alerts(owner_id, status, created_at DESC);

CREATE TABLE IF NOT EXISTS security_integrity_baselines (
    owner_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    item_key TEXT NOT NULL,
    item_hash TEXT NOT NULL,
    item_value TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (owner_id, kind, item_key)
);

CREATE TABLE IF NOT EXISTS security_guard_settings (
    owner_id TEXT PRIMARY KEY,
    enabled INTEGER NOT NULL DEFAULT 1,
    away_mode INTEGER NOT NULL DEFAULT 0,
    screenshot_on_suspicious INTEGER NOT NULL DEFAULT 1,
    alert_sound INTEGER NOT NULL DEFAULT 1,
    off_hours_enabled INTEGER NOT NULL DEFAULT 0,
    off_hours_start TEXT NOT NULL DEFAULT '00:00',
    off_hours_end TEXT NOT NULL DEFAULT '06:00',
    watch_social_media INTEGER NOT NULL DEFAULT 1,
    watch_remote_tools INTEGER NOT NULL DEFAULT 1,
    watch_malware_indicators INTEGER NOT NULL DEFAULT 1,
    watch_startup_persistence INTEGER NOT NULL DEFAULT 1,
    watch_file_integrity INTEGER NOT NULL DEFAULT 1,
    prompt_injection_guard INTEGER NOT NULL DEFAULT 1,
    dlp_secret_redaction INTEGER NOT NULL DEFAULT 1,
    retention_days INTEGER NOT NULL DEFAULT 14,
    trusted_apps_json TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL
);
