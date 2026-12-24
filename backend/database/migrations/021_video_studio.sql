CREATE TABLE IF NOT EXISTS video_studio_projects (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL DEFAULT 'local',
    title TEXT NOT NULL,
    topic TEXT NOT NULL,
    domain TEXT NOT NULL DEFAULT 'medical_tech',
    aspect_ratio TEXT NOT NULL DEFAULT '16:9',
    visual_style TEXT NOT NULL DEFAULT 'realistic_3d_medical',
    voice_name TEXT NOT NULL DEFAULT 'en-GB-SoniaNeural',
    company_id TEXT NOT NULL DEFAULT '',
    brand_name TEXT NOT NULL DEFAULT '',
    brand_website TEXT NOT NULL DEFAULT '',
    brand_color TEXT NOT NULL DEFAULT '#0ea5e9',
    cta_text TEXT NOT NULL DEFAULT '',
    show_marda_badge INTEGER NOT NULL DEFAULT 1,
    utm_campaign TEXT NOT NULL DEFAULT '',
    scene_count INTEGER NOT NULL DEFAULT 5,
    status TEXT NOT NULL DEFAULT 'ready',
    storyboard_json TEXT NOT NULL DEFAULT '[]',
    srt_content TEXT NOT NULL DEFAULT '',
    social_caption TEXT NOT NULL DEFAULT '',
    hashtags_json TEXT NOT NULL DEFAULT '[]',
    published_links_json TEXT NOT NULL DEFAULT '[]',
    rendered_video_filename TEXT NOT NULL DEFAULT '',
    total_duration_sec REAL NOT NULL DEFAULT 0.0,
    error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_video_studio_owner_created
    ON video_studio_projects(owner_id, created_at DESC);
