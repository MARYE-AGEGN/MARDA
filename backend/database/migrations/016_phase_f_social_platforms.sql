-- pragma:foreign_keys=off
CREATE TABLE IF NOT EXISTS social_drafts_new (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    platform TEXT NOT NULL
        CHECK (platform IN (
            'linkedin', 'facebook', 'instagram', 'youtube',
            'tiktok', 'x', 'telegram', 'gmail',
            'whatsapp', 'threads', 'reddit'
        )),
    title TEXT NOT NULL CHECK (length(trim(title)) BETWEEN 1 AND 200),
    content TEXT NOT NULL CHECK (length(content) <= 20000),
    status TEXT NOT NULL DEFAULT 'draft'
        CHECK (status IN ('draft', 'pending_review', 'approved', 'rejected')),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    account_id TEXT,
    content_type TEXT NOT NULL DEFAULT 'text',
    media_json TEXT NOT NULL DEFAULT '[]',
    hashtags_json TEXT NOT NULL DEFAULT '[]',
    mentions_json TEXT NOT NULL DEFAULT '[]',
    link_url TEXT NOT NULL DEFAULT '',
    source_note_id TEXT,
    version INTEGER NOT NULL DEFAULT 1,
    content_hash TEXT NOT NULL DEFAULT ''
);

INSERT INTO social_drafts_new (
    id, owner_id, platform, title, content, status, created_at, updated_at,
    account_id, content_type, media_json, hashtags_json, mentions_json,
    link_url, source_note_id, version, content_hash
)
SELECT
    id, owner_id, platform, title, content, status, created_at, updated_at,
    account_id, content_type, media_json, hashtags_json, mentions_json,
    link_url, source_note_id, version, content_hash
FROM social_drafts;

DROP TABLE social_drafts;
ALTER TABLE social_drafts_new RENAME TO social_drafts;

CREATE INDEX IF NOT EXISTS idx_social_drafts_owner_status_updated
    ON social_drafts (owner_id, status, updated_at);
