CREATE TABLE IF NOT EXISTS knowledge_notes (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    title TEXT NOT NULL CHECK (length(trim(title)) BETWEEN 1 AND 200),
    body TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_knowledge_notes_owner_updated
    ON knowledge_notes (owner_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS knowledge_note_tags (
    note_id TEXT NOT NULL,
    tag TEXT NOT NULL CHECK (length(trim(tag)) BETWEEN 1 AND 40),
    PRIMARY KEY (note_id, tag),
    FOREIGN KEY (note_id) REFERENCES knowledge_notes(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_knowledge_note_tags_tag
    ON knowledge_note_tags (tag COLLATE NOCASE);
