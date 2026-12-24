ALTER TABLE connected_accounts
    ADD COLUMN username TEXT NOT NULL DEFAULT '';
ALTER TABLE connected_accounts
    ADD COLUMN profile_image_url TEXT NOT NULL DEFAULT '';
ALTER TABLE connected_accounts
    ADD COLUMN profile_url TEXT NOT NULL DEFAULT '';
ALTER TABLE connected_accounts
    ADD COLUMN auth_status TEXT NOT NULL DEFAULT 'unauthenticated';
ALTER TABLE connected_accounts
    ADD COLUMN auth_method TEXT NOT NULL DEFAULT 'none';
ALTER TABLE connected_accounts
    ADD COLUMN credential_ref TEXT;
ALTER TABLE connected_accounts
    ADD COLUMN token_expires_at TEXT;
ALTER TABLE connected_accounts
    ADD COLUMN has_refresh_token INTEGER NOT NULL DEFAULT 0;
ALTER TABLE connected_accounts
    ADD COLUMN last_synced_at TEXT;
ALTER TABLE connected_accounts
    ADD COLUMN last_error TEXT NOT NULL DEFAULT '';
ALTER TABLE connected_accounts
    ADD COLUMN api_limitations TEXT NOT NULL DEFAULT '[]';
ALTER TABLE connected_accounts
    ADD COLUMN followers_count INTEGER;
ALTER TABLE connected_accounts
    ADD COLUMN metadata_json TEXT NOT NULL DEFAULT '{}';

ALTER TABLE social_drafts
    ADD COLUMN account_id TEXT;
ALTER TABLE social_drafts
    ADD COLUMN content_type TEXT NOT NULL DEFAULT 'text';
ALTER TABLE social_drafts
    ADD COLUMN media_json TEXT NOT NULL DEFAULT '[]';
ALTER TABLE social_drafts
    ADD COLUMN hashtags_json TEXT NOT NULL DEFAULT '[]';
ALTER TABLE social_drafts
    ADD COLUMN mentions_json TEXT NOT NULL DEFAULT '[]';
ALTER TABLE social_drafts
    ADD COLUMN link_url TEXT NOT NULL DEFAULT '';
ALTER TABLE social_drafts
    ADD COLUMN source_note_id TEXT;
ALTER TABLE social_drafts
    ADD COLUMN version INTEGER NOT NULL DEFAULT 1;
ALTER TABLE social_drafts
    ADD COLUMN content_hash TEXT NOT NULL DEFAULT '';

CREATE TABLE IF NOT EXISTS social_oauth_apps (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    platform TEXT NOT NULL,
    client_id TEXT NOT NULL,
    redirect_uri TEXT NOT NULL DEFAULT '',
    credential_ref TEXT NOT NULL,
    scopes_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(scopes_json)),
    configured INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (owner_id, platform)
);
CREATE INDEX IF NOT EXISTS idx_social_oauth_apps_owner_platform
    ON social_oauth_apps (owner_id, platform);

CREATE TABLE IF NOT EXISTS social_account_capabilities (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    capability TEXT NOT NULL,
    support_status TEXT NOT NULL
        CHECK (support_status IN (
            'supported_operational',
            'requires_additional_permissions',
            'requires_developer_approval',
            'unavailable_via_api',
            'requires_manual_action'
        )),
    required_scope TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    checked_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (account_id) REFERENCES connected_accounts(id) ON DELETE CASCADE,
    UNIQUE (account_id, capability)
);
CREATE INDEX IF NOT EXISTS idx_social_account_capabilities_account
    ON social_account_capabilities (account_id);

CREATE TABLE IF NOT EXISTS social_sync_runs (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    account_id TEXT NOT NULL,
    sync_type TEXT NOT NULL DEFAULT 'full',
    status TEXT NOT NULL
        CHECK (status IN ('running', 'succeeded', 'failed', 'rate_limited', 'partial')),
    items_fetched INTEGER NOT NULL DEFAULT 0,
    items_new INTEGER NOT NULL DEFAULT 0,
    error_message TEXT NOT NULL DEFAULT '',
    rate_limit_reset_at TEXT,
    started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    completed_at TEXT,
    FOREIGN KEY (account_id) REFERENCES connected_accounts(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_social_sync_runs_owner_account_started
    ON social_sync_runs (owner_id, account_id, started_at);

CREATE TABLE IF NOT EXISTS social_draft_versions (
    id TEXT PRIMARY KEY,
    draft_id TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    platform TEXT NOT NULL,
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    media_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(media_json)),
    hashtags_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(hashtags_json)),
    mentions_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(mentions_json)),
    link_url TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (draft_id) REFERENCES social_drafts(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_social_draft_versions_draft_version
    ON social_draft_versions (draft_id, version);

CREATE TABLE IF NOT EXISTS social_posts (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    account_id TEXT NOT NULL,
    draft_id TEXT,
    external_post_id TEXT,
    platform TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL DEFAULT '',
    media_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(media_json)),
    hashtags_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(hashtags_json)),
    mentions_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(mentions_json)),
    link_url TEXT NOT NULL DEFAULT '',
    post_type TEXT NOT NULL DEFAULT 'text',
    status TEXT NOT NULL DEFAULT 'published'
        CHECK (status IN (
            'draft', 'awaiting_approval', 'scheduled',
            'publishing', 'published', 'failed', 'cancelled'
        )),
    idempotency_key TEXT UNIQUE,
    external_url TEXT NOT NULL DEFAULT '',
    published_at TEXT,
    error_message TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (account_id) REFERENCES connected_accounts(id) ON DELETE CASCADE,
    FOREIGN KEY (draft_id) REFERENCES social_drafts(id) ON DELETE SET NULL,
    UNIQUE (account_id, external_post_id)
);
CREATE INDEX IF NOT EXISTS idx_social_posts_owner_platform_published
    ON social_posts (owner_id, platform, published_at);

CREATE TABLE IF NOT EXISTS social_scheduled_posts (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    draft_id TEXT,
    account_id TEXT NOT NULL,
    platform TEXT NOT NULL,
    adapted_title TEXT NOT NULL DEFAULT '',
    adapted_content TEXT NOT NULL DEFAULT '',
    media_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(media_json)),
    hashtags_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(hashtags_json)),
    mentions_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(mentions_json)),
    link_url TEXT NOT NULL DEFAULT '',
    scheduled_at TEXT,
    timezone TEXT NOT NULL DEFAULT 'UTC',
    status TEXT NOT NULL DEFAULT 'awaiting_approval'
        CHECK (status IN (
            'draft', 'awaiting_approval', 'scheduled',
            'publishing', 'published', 'failed', 'cancelled'
        )),
    approval_id TEXT,
    idempotency_key TEXT NOT NULL UNIQUE,
    external_post_id TEXT,
    external_url TEXT NOT NULL DEFAULT '',
    manual_workflow_note TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    published_at TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (draft_id) REFERENCES social_drafts(id) ON DELETE SET NULL,
    FOREIGN KEY (account_id) REFERENCES connected_accounts(id) ON DELETE CASCADE,
    FOREIGN KEY (approval_id) REFERENCES approvals(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_social_scheduled_posts_due
    ON social_scheduled_posts (owner_id, status, scheduled_at);

CREATE TABLE IF NOT EXISTS social_conversations (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    account_id TEXT NOT NULL,
    platform TEXT NOT NULL,
    external_thread_id TEXT NOT NULL,
    conversation_type TEXT NOT NULL DEFAULT 'direct_message',
    participant_external_id TEXT NOT NULL DEFAULT '',
    participant_name TEXT NOT NULL DEFAULT '',
    participant_handle TEXT NOT NULL DEFAULT '',
    participant_profile_url TEXT NOT NULL DEFAULT '',
    related_post_id TEXT,
    subject TEXT NOT NULL DEFAULT '',
    last_message_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (account_id) REFERENCES connected_accounts(id) ON DELETE CASCADE,
    UNIQUE (account_id, external_thread_id)
);
CREATE INDEX IF NOT EXISTS idx_social_conversations_owner_last
    ON social_conversations (owner_id, platform, last_message_at);

CREATE TABLE IF NOT EXISTS social_inbox_items (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    account_id TEXT NOT NULL,
    conversation_id TEXT,
    platform TEXT NOT NULL,
    item_type TEXT NOT NULL
        CHECK (item_type IN (
            'comment', 'reply', 'direct_message',
            'mention', 'notification', 'email'
        )),
    external_id TEXT NOT NULL,
    parent_external_id TEXT NOT NULL DEFAULT '',
    related_post_id TEXT,
    related_post_excerpt TEXT NOT NULL DEFAULT '',
    sender_external_id TEXT NOT NULL DEFAULT '',
    sender_name TEXT NOT NULL DEFAULT '',
    sender_handle TEXT NOT NULL DEFAULT '',
    sender_profile_url TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL DEFAULT '',
    received_at TEXT NOT NULL,
    original_url TEXT NOT NULL DEFAULT '',
    is_read INTEGER NOT NULL DEFAULT 0,
    is_answered INTEGER NOT NULL DEFAULT 0,
    is_saved INTEGER NOT NULL DEFAULT 0,
    is_archived INTEGER NOT NULL DEFAULT 0,
    is_flagged INTEGER NOT NULL DEFAULT 0,
    is_liked INTEGER NOT NULL DEFAULT 0,
    priority TEXT NOT NULL DEFAULT 'normal'
        CHECK (priority IN ('low', 'normal', 'high', 'urgent')),
    sentiment TEXT NOT NULL DEFAULT 'neutral'
        CHECK (sentiment IN ('positive', 'neutral', 'negative', 'harmful')),
    intent TEXT NOT NULL DEFAULT 'general',
    topic TEXT NOT NULL DEFAULT '',
    requires_response INTEGER NOT NULL DEFAULT 0,
    is_question INTEGER NOT NULL DEFAULT 0,
    is_opportunity INTEGER NOT NULL DEFAULT 0,
    requires_technical INTEGER NOT NULL DEFAULT 0,
    is_spam INTEGER NOT NULL DEFAULT 0,
    risk_category TEXT NOT NULL DEFAULT '',
    analysis_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(analysis_json)),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (account_id) REFERENCES connected_accounts(id) ON DELETE CASCADE,
    FOREIGN KEY (conversation_id) REFERENCES social_conversations(id) ON DELETE SET NULL,
    UNIQUE (account_id, external_id)
);
CREATE INDEX IF NOT EXISTS idx_social_inbox_owner_filters
    ON social_inbox_items (owner_id, is_archived, is_read, is_answered, received_at);
CREATE INDEX IF NOT EXISTS idx_social_inbox_conversation
    ON social_inbox_items (conversation_id, received_at);

CREATE TABLE IF NOT EXISTS social_response_drafts (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    inbox_item_id TEXT NOT NULL,
    account_id TEXT NOT NULL,
    platform TEXT NOT NULL,
    reply_mode TEXT NOT NULL DEFAULT 'public'
        CHECK (reply_mode IN ('public', 'private')),
    style TEXT NOT NULL DEFAULT 'professional',
    suggested_content TEXT NOT NULL DEFAULT '',
    edited_content TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'draft'
        CHECK (status IN (
            'draft', 'pending_approval', 'approved',
            'sent', 'rejected', 'failed'
        )),
    approval_id TEXT,
    idempotency_key TEXT UNIQUE,
    external_reply_id TEXT,
    error_message TEXT NOT NULL DEFAULT '',
    context_summary TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (inbox_item_id) REFERENCES social_inbox_items(id) ON DELETE CASCADE,
    FOREIGN KEY (account_id) REFERENCES connected_accounts(id) ON DELETE CASCADE,
    FOREIGN KEY (approval_id) REFERENCES approvals(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_social_response_drafts_inbox
    ON social_response_drafts (owner_id, inbox_item_id, updated_at);

CREATE TABLE IF NOT EXISTS social_post_metrics (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    account_id TEXT NOT NULL,
    post_id TEXT NOT NULL,
    platform TEXT NOT NULL,
    impressions INTEGER,
    reach INTEGER,
    likes INTEGER,
    comments_count INTEGER,
    shares INTEGER,
    views INTEGER,
    watch_time_seconds INTEGER,
    clicks INTEGER,
    engagement_rate REAL,
    measured_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (account_id) REFERENCES connected_accounts(id) ON DELETE CASCADE,
    FOREIGN KEY (post_id) REFERENCES social_posts(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_social_post_metrics_post_measured
    ON social_post_metrics (owner_id, post_id, measured_at);

CREATE TABLE IF NOT EXISTS social_analytics_snapshots (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    account_id TEXT NOT NULL,
    platform TEXT NOT NULL,
    snapshot_date TEXT NOT NULL,
    followers_count INTEGER,
    followers_delta INTEGER,
    impressions INTEGER,
    reach INTEGER,
    likes INTEGER,
    comments_count INTEGER,
    shares INTEGER,
    views INTEGER,
    watch_time_seconds INTEGER,
    clicks INTEGER,
    engagement_rate REAL,
    unavailable_metrics_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(unavailable_metrics_json)),
    captured_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (account_id) REFERENCES connected_accounts(id) ON DELETE CASCADE,
    UNIQUE (account_id, snapshot_date)
);
CREATE INDEX IF NOT EXISTS idx_social_analytics_snapshots_owner_date
    ON social_analytics_snapshots (owner_id, platform, snapshot_date);

CREATE TABLE IF NOT EXISTS social_notifications (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    account_id TEXT,
    platform TEXT NOT NULL DEFAULT 'system',
    category TEXT NOT NULL,
    priority TEXT NOT NULL DEFAULT 'normal'
        CHECK (priority IN ('low', 'normal', 'high', 'urgent')),
    title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    event_key TEXT NOT NULL UNIQUE,
    reference_type TEXT NOT NULL DEFAULT '',
    reference_id TEXT NOT NULL DEFAULT '',
    is_read INTEGER NOT NULL DEFAULT 0,
    follow_up_reminder_id TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (account_id) REFERENCES connected_accounts(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_social_notifications_owner_read
    ON social_notifications (owner_id, is_read, created_at);

CREATE TABLE IF NOT EXISTS social_notification_preferences (
    owner_id TEXT PRIMARY KEY,
    enabled_categories_json TEXT NOT NULL DEFAULT '["new_comment","new_message","mention","important_reply","collaboration_request","publish_status","unanswered_enquiry","engagement_anomaly","publish_reminder"]' CHECK (json_valid(enabled_categories_json)),
    min_priority TEXT NOT NULL DEFAULT 'low'
        CHECK (min_priority IN ('low', 'normal', 'high', 'urgent')),
    desktop_notifications INTEGER NOT NULL DEFAULT 1,
    sound_enabled INTEGER NOT NULL DEFAULT 0,
    quiet_hours_start TEXT NOT NULL DEFAULT '',
    quiet_hours_end TEXT NOT NULL DEFAULT '',
    frequency TEXT NOT NULL DEFAULT 'realtime'
        CHECK (frequency IN ('realtime', 'hourly_digest', 'daily_digest')),
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS social_audience_insights (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    platform TEXT NOT NULL DEFAULT 'all',
    insight_type TEXT NOT NULL,
    title TEXT NOT NULL,
    summary TEXT NOT NULL,
    recommended_action TEXT NOT NULL DEFAULT '',
    source_item_ids_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(source_item_ids_json)),
    evidence_count INTEGER NOT NULL DEFAULT 0,
    period_start TEXT NOT NULL DEFAULT '',
    period_end TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_social_audience_insights_owner
    ON social_audience_insights (owner_id, created_at);

CREATE TABLE IF NOT EXISTS social_automation_policies (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    account_id TEXT NOT NULL DEFAULT '*',
    platform TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 0,
    permitted_categories_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(permitted_categories_json)),
    blocked_categories_json TEXT NOT NULL DEFAULT '["legal_threat","medical_advice","sensitive_pii","financial_commitment","serious_complaint","security_incident","ambiguous_high_risk"]' CHECK (json_valid(blocked_categories_json)),
    require_owner_review INTEGER NOT NULL DEFAULT 1,
    max_replies_per_hour INTEGER NOT NULL DEFAULT 5,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (owner_id, platform, account_id)
);

CREATE TABLE IF NOT EXISTS social_reports (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    period_type TEXT NOT NULL CHECK (period_type IN ('daily', 'weekly', 'monthly')),
    date_from TEXT NOT NULL,
    date_to TEXT NOT NULL,
    data_sources_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(data_sources_json)),
    unavailable_metrics_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(unavailable_metrics_json)),
    report_json TEXT NOT NULL CHECK (json_valid(report_json)),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_social_reports_owner_created
    ON social_reports (owner_id, created_at);

CREATE TABLE IF NOT EXISTS social_owner_profile (
    owner_id TEXT PRIMARY KEY,
    professional_bio TEXT NOT NULL DEFAULT '',
    expertise_topics_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(expertise_topics_json)),
    default_tone TEXT NOT NULL DEFAULT 'professional',
    platform_tones_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(platform_tones_json)),
    signature_notes TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
