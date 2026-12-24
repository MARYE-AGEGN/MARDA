CREATE TABLE IF NOT EXISTS voice_command_logs (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    session_id TEXT NOT NULL DEFAULT 'default',
    transcript TEXT NOT NULL,
    intent TEXT NOT NULL DEFAULT '',
    tool TEXT NOT NULL DEFAULT '',
    parameters_json TEXT NOT NULL DEFAULT '{}',
    execution_result_json TEXT NOT NULL DEFAULT '{}',
    verified INTEGER NOT NULL DEFAULT 0,
    spoken_response TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    input_mode TEXT NOT NULL DEFAULT 'voice',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_voice_logs_owner_created
    ON voice_command_logs(owner_id, created_at DESC);

CREATE TABLE IF NOT EXISTS voice_acceptance_runs (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    step_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    transcript TEXT NOT NULL DEFAULT '',
    tool TEXT NOT NULL DEFAULT '',
    verified INTEGER NOT NULL DEFAULT 0,
    spoken_response TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    evidence_url TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(owner_id, step_key)
);
