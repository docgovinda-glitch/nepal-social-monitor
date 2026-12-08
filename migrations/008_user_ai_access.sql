-- 008_user_ai_access.sql
-- Per-user AI feature gating, shared response caching, and usage metering for Local Vulkan LLM

CREATE TABLE IF NOT EXISTS user_ai_configs (
    user_id INTEGER PRIMARY KEY REFERENCES app_users(id) ON DELETE CASCADE,
    ai_enabled BOOLEAN NOT NULL DEFAULT FALSE,
    daily_request_limit INTEGER NOT NULL DEFAULT 100,
    allow_briefs BOOLEAN NOT NULL DEFAULT TRUE,
    allow_qa BOOLEAN NOT NULL DEFAULT TRUE,
    allow_digest BOOLEAN NOT NULL DEFAULT TRUE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by INTEGER
);

CREATE TABLE IF NOT EXISTS ai_response_cache (
    cache_key TEXT PRIMARY KEY,
    feature TEXT NOT NULL,
    item_id TEXT NOT NULL DEFAULT '',
    model_name TEXT NOT NULL DEFAULT '',
    response_json JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_ai_response_cache_feature_created
    ON ai_response_cache (feature, created_at DESC);

CREATE TABLE IF NOT EXISTS ai_usage_log (
    id BIGSERIAL PRIMARY KEY,
    user_id INTEGER,
    username TEXT NOT NULL DEFAULT '',
    feature TEXT NOT NULL,
    model_name TEXT NOT NULL DEFAULT '',
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    cached_hit BOOLEAN NOT NULL DEFAULT FALSE,
    fallback_used BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_ai_usage_log_user_created
    ON ai_usage_log (user_id, created_at DESC);

-- Enable AI by default for existing admin accounts while keeping standard users opt-in
INSERT INTO user_ai_configs (user_id, ai_enabled, daily_request_limit, allow_briefs, allow_qa, allow_digest)
SELECT id, TRUE, 0, TRUE, TRUE, TRUE
FROM app_users
WHERE role = 'admin'
ON CONFLICT (user_id) DO NOTHING;
