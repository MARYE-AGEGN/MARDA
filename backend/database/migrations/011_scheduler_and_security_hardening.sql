ALTER TABLE routines ADD COLUMN cron_expr TEXT NOT NULL DEFAULT '';
ALTER TABLE routines ADD COLUMN misfire_grace_seconds INTEGER NOT NULL DEFAULT 1800
    CHECK (misfire_grace_seconds >= 0);
ALTER TABLE routines ADD COLUMN misfire_policy TEXT NOT NULL DEFAULT 'skip'
    CHECK (misfire_policy IN ('skip', 'run_once'));

ALTER TABLE scheduler_jobs ADD COLUMN locked_until TEXT;
ALTER TABLE scheduler_jobs ADD COLUMN lock_owner TEXT NOT NULL DEFAULT '';
ALTER TABLE scheduler_jobs ADD COLUMN consecutive_failures INTEGER NOT NULL DEFAULT 0;
ALTER TABLE scheduler_jobs ADD COLUMN retry_after TEXT;
ALTER TABLE scheduler_jobs ADD COLUMN misfire_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE scheduler_jobs ADD COLUMN last_duration_ms REAL NOT NULL DEFAULT 0.0;

CREATE TABLE IF NOT EXISTS scheduler_job_history (
    id TEXT PRIMARY KEY,
    job_name TEXT NOT NULL,
    job_type TEXT NOT NULL,
    owner_id TEXT NOT NULL DEFAULT 'local',
    run_key TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL
        CHECK (status IN ('running', 'succeeded', 'failed', 'misfired', 'skipped', 'cancelled', 'retrying')),
    scheduled_for TEXT,
    started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    finished_at TEXT,
    duration_ms REAL NOT NULL DEFAULT 0.0,
    attempt INTEGER NOT NULL DEFAULT 1,
    processed_count INTEGER NOT NULL DEFAULT 0,
    detail TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_scheduler_job_history_job_started
    ON scheduler_job_history (job_name, started_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_scheduler_job_history_idempotency
    ON scheduler_job_history (job_name, run_key)
    WHERE run_key != '' AND status IN ('running', 'succeeded', 'misfired', 'skipped');

ALTER TABLE permission_requests ADD COLUMN caller_risk TEXT NOT NULL DEFAULT 'medium';
ALTER TABLE permission_requests ADD COLUMN risk_reasons_json TEXT NOT NULL DEFAULT '[]'
    CHECK (json_valid(risk_reasons_json));
ALTER TABLE permission_requests ADD COLUMN hard_limit_triggered INTEGER NOT NULL DEFAULT 0
    CHECK (hard_limit_triggered IN (0, 1));
ALTER TABLE permission_requests ADD COLUMN hard_limit_rule TEXT NOT NULL DEFAULT '';
ALTER TABLE permission_requests ADD COLUMN preview_json TEXT NOT NULL DEFAULT '{}'
    CHECK (json_valid(preview_json));
ALTER TABLE permission_requests ADD COLUMN content_hash TEXT NOT NULL DEFAULT '';

ALTER TABLE permission_audit ADD COLUMN action_type TEXT NOT NULL DEFAULT '';
ALTER TABLE permission_audit ADD COLUMN requested_by TEXT NOT NULL DEFAULT '';
ALTER TABLE permission_audit ADD COLUMN risk TEXT NOT NULL DEFAULT '';
ALTER TABLE permission_audit ADD COLUMN operation_id TEXT NOT NULL DEFAULT '';
