ALTER TABLE connected_accounts
    ADD COLUMN owner_id TEXT NOT NULL DEFAULT 'local';
ALTER TABLE connected_accounts
    ADD COLUMN display_name TEXT NOT NULL DEFAULT '';
CREATE INDEX IF NOT EXISTS idx_connected_accounts_owner_platform
    ON connected_accounts (owner_id, platform, account_identifier);

CREATE TABLE IF NOT EXISTS social_drafts (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    platform TEXT NOT NULL
        CHECK (platform IN (
            'linkedin', 'facebook', 'instagram', 'youtube',
            'tiktok', 'x', 'telegram', 'gmail'
        )),
    title TEXT NOT NULL CHECK (length(trim(title)) BETWEEN 1 AND 200),
    content TEXT NOT NULL CHECK (length(content) <= 20000),
    status TEXT NOT NULL DEFAULT 'draft'
        CHECK (status IN ('draft', 'pending_review', 'approved', 'rejected')),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_social_drafts_owner_status_updated
    ON social_drafts (owner_id, status, updated_at);

CREATE TABLE IF NOT EXISTS social_draft_approvals (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    draft_id TEXT NOT NULL,
    approval_id TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (draft_id) REFERENCES social_drafts(id) ON DELETE CASCADE,
    FOREIGN KEY (approval_id) REFERENCES approvals(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_social_draft_approvals_draft_sequence
    ON social_draft_approvals (draft_id, sequence);

UPDATE connected_accounts
SET connection_status = 'pending_configuration'
WHERE connection_status = 'connected';

ALTER TABLE audit_events
    ADD COLUMN owner_id TEXT NOT NULL DEFAULT 'local';
CREATE INDEX IF NOT EXISTS idx_audit_events_owner_created
    ON audit_events (owner_id, created_at);
