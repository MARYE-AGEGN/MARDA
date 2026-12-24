-- Migration 019: Chatwoot-inspired Multi-Company Omnichannel Customer Desk,
-- Website Widget Intake, Customer Reviews, Canned Responses & Website Health Monitor

CREATE TABLE IF NOT EXISTS companies (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    name TEXT NOT NULL,
    slug TEXT NOT NULL,
    website_url TEXT NOT NULL DEFAULT '',
    industry TEXT NOT NULL DEFAULT '',
    brand_color TEXT NOT NULL DEFAULT '#4f46e5',
    description TEXT NOT NULL DEFAULT '',
    widget_token TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'paused', 'archived')),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_companies_owner_status
    ON companies (owner_id, status, updated_at);

CREATE TABLE IF NOT EXISTS company_channel_links (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    company_id TEXT NOT NULL,
    social_account_id TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (company_id, social_account_id),
    FOREIGN KEY (company_id) REFERENCES companies (id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_company_channel_links_company
    ON company_channel_links (owner_id, company_id);

CREATE TABLE IF NOT EXISTS customer_contacts (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    company_id TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    email TEXT NOT NULL DEFAULT '',
    phone TEXT NOT NULL DEFAULT '',
    handle TEXT NOT NULL DEFAULT '',
    channel_source TEXT NOT NULL DEFAULT 'website_chat',
    tags_json TEXT NOT NULL DEFAULT '[]',
    notes TEXT NOT NULL DEFAULT '',
    first_seen_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_seen_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (company_id) REFERENCES companies (id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_customer_contacts_company
    ON customer_contacts (owner_id, company_id, last_seen_at);

CREATE TABLE IF NOT EXISTS customer_conversations (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    company_id TEXT NOT NULL,
    contact_id TEXT NOT NULL,
    channel TEXT NOT NULL CHECK (channel IN ('website_chat', 'website_review', 'website_form', 'email', 'social')),
    subject TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'pending', 'snoozed', 'resolved')),
    priority TEXT NOT NULL DEFAULT 'normal' CHECK (priority IN ('low', 'normal', 'high', 'urgent')),
    labels_json TEXT NOT NULL DEFAULT '[]',
    rating INTEGER CHECK (rating IS NULL OR (rating >= 1 AND rating <= 5)),
    sentiment TEXT NOT NULL DEFAULT 'neutral' CHECK (sentiment IN ('positive', 'neutral', 'negative')),
    page_url TEXT NOT NULL DEFAULT '',
    csat_score INTEGER CHECK (csat_score IS NULL OR (csat_score >= 1 AND csat_score <= 5)),
    first_response_at TEXT,
    resolved_at TEXT,
    unread_count INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (company_id) REFERENCES companies (id) ON DELETE CASCADE,
    FOREIGN KEY (contact_id) REFERENCES customer_contacts (id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_customer_conversations_lookup
    ON customer_conversations (owner_id, company_id, status, updated_at);

CREATE TABLE IF NOT EXISTS customer_messages (
    id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    sender_type TEXT NOT NULL CHECK (sender_type IN ('customer', 'agent', 'private_note', 'system')),
    sender_name TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL,
    is_private INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (conversation_id) REFERENCES customer_conversations (id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_customer_messages_conv
    ON customer_messages (conversation_id, created_at);

CREATE TABLE IF NOT EXISTS canned_responses (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    company_id TEXT,
    short_code TEXT NOT NULL,
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_canned_responses_owner
    ON canned_responses (owner_id, short_code);

CREATE TABLE IF NOT EXISTS company_website_checks (
    id TEXT PRIMARY KEY,
    company_id TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    checked_url TEXT NOT NULL,
    http_status INTEGER,
    response_ms INTEGER,
    page_title TEXT NOT NULL DEFAULT '',
    meta_description TEXT NOT NULL DEFAULT '',
    ssl_ok INTEGER NOT NULL DEFAULT 0,
    content_excerpt TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    checked_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (company_id) REFERENCES companies (id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_company_website_checks_company
    ON company_website_checks (company_id, checked_at);
