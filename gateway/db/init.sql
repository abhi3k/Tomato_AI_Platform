CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS teams (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name VARCHAR(120) NOT NULL UNIQUE,
    default_policy VARCHAR(20) NOT NULL DEFAULT 'cheapest',
    rpm INTEGER DEFAULT 60,
    budget_inr NUMERIC(18, 6),
    token_budget INTEGER,
    spent_inr NUMERIC(18, 6) NOT NULL DEFAULT 0,
    spent_tokens INTEGER NOT NULL DEFAULT 0,
    blocked_topics JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE teams ADD COLUMN IF NOT EXISTS default_policy VARCHAR(20) NOT NULL DEFAULT 'cheapest';
ALTER TABLE teams ADD COLUMN IF NOT EXISTS rpm INTEGER DEFAULT 60;
ALTER TABLE teams ALTER COLUMN rpm SET DEFAULT 60;
ALTER TABLE teams ALTER COLUMN rpm DROP NOT NULL;
ALTER TABLE teams ADD COLUMN IF NOT EXISTS budget_inr NUMERIC(18, 6);
ALTER TABLE teams ALTER COLUMN budget_inr DROP NOT NULL;
ALTER TABLE teams ADD COLUMN IF NOT EXISTS token_budget INTEGER;
ALTER TABLE teams ADD COLUMN IF NOT EXISTS spent_inr NUMERIC(18, 6) NOT NULL DEFAULT 0;
ALTER TABLE teams ADD COLUMN IF NOT EXISTS spent_tokens INTEGER NOT NULL DEFAULT 0;
ALTER TABLE teams ADD COLUMN IF NOT EXISTS blocked_topics JSONB NOT NULL DEFAULT '[]'::jsonb;
ALTER TABLE teams ALTER COLUMN budget_inr TYPE NUMERIC(18, 6)
    USING budget_inr::NUMERIC(18, 6);
UPDATE teams SET spent_inr = 0 WHERE spent_inr IS NULL;
ALTER TABLE teams ALTER COLUMN spent_inr SET DEFAULT 0;
ALTER TABLE teams ALTER COLUMN spent_inr SET NOT NULL;
UPDATE teams SET blocked_topics = '[]'::jsonb WHERE blocked_topics IS NULL;
ALTER TABLE teams ALTER COLUMN blocked_topics SET DEFAULT '[]'::jsonb;
ALTER TABLE teams ALTER COLUMN blocked_topics SET NOT NULL;

CREATE TABLE IF NOT EXISTS api_keys (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    team_id UUID NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    name VARCHAR(120) NOT NULL,
    key_hash VARCHAR(128) NOT NULL UNIQUE,
    rpm INTEGER,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS ix_api_keys_team_id ON api_keys(team_id);
ALTER TABLE api_keys ADD COLUMN IF NOT EXISTS rpm INTEGER;

CREATE TABLE IF NOT EXISTS prompts (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    team_id UUID NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    name VARCHAR(200) NOT NULL,
    content TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    active BOOLEAN NOT NULL DEFAULT false,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_prompts_team_name ON prompts(team_id, name);
ALTER TABLE prompts ADD COLUMN IF NOT EXISTS active BOOLEAN NOT NULL DEFAULT false;
CREATE UNIQUE INDEX IF NOT EXISTS uq_prompts_team_name_version
    ON prompts(team_id, name, version);
CREATE UNIQUE INDEX IF NOT EXISTS uq_prompts_active
    ON prompts(team_id, name) WHERE active;
UPDATE prompts AS prompt
SET active = true
WHERE NOT EXISTS (
    SELECT 1 FROM prompts AS active_prompt
    WHERE active_prompt.team_id = prompt.team_id
      AND active_prompt.name = prompt.name
      AND active_prompt.active
)
AND prompt.version = (
    SELECT MAX(latest.version)
    FROM prompts AS latest
    WHERE latest.team_id = prompt.team_id AND latest.name = prompt.name
);

CREATE TABLE IF NOT EXISTS semantic_cache (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    team_id UUID NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    cache_key VARCHAR(512) NOT NULL,
    query TEXT NOT NULL,
    entity_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
    response TEXT NOT NULL,
    embedding vector(768) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ
);
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_attribute AS attribute
        JOIN pg_class AS relation ON relation.oid = attribute.attrelid
        JOIN pg_namespace AS namespace ON namespace.oid = relation.relnamespace
        WHERE namespace.nspname = current_schema()
          AND relation.relname = 'semantic_cache'
          AND attribute.attname = 'entity_ids'
          AND NOT attribute.attisdropped
    ) THEN
        ALTER TABLE semantic_cache
            ADD COLUMN entity_ids JSONB NOT NULL DEFAULT '[]'::jsonb;
        DELETE FROM semantic_cache;
    END IF;
END
$$;
CREATE INDEX IF NOT EXISTS ix_semantic_cache_team_id ON semantic_cache(team_id);
CREATE INDEX IF NOT EXISTS ix_semantic_cache_embedding
    ON semantic_cache USING hnsw (embedding vector_cosine_ops);

CREATE TABLE IF NOT EXISTS traces (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    request_id UUID NOT NULL DEFAULT gen_random_uuid(),
    team_id UUID REFERENCES teams(id) ON DELETE CASCADE,
    route_policy VARCHAR(20),
    provider VARCHAR(50),
    request JSONB NOT NULL,
    response JSONB,
    model VARCHAR(200),
    tokens INTEGER NOT NULL DEFAULT 0,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    cost_inr NUMERIC(12, 8) NOT NULL DEFAULT 0,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    cache_hit BOOLEAN NOT NULL DEFAULT false,
    fallback_used BOOLEAN NOT NULL DEFAULT false,
    status VARCHAR(32) NOT NULL DEFAULT 'completed',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE traces ADD COLUMN IF NOT EXISTS request_id UUID NOT NULL DEFAULT gen_random_uuid();
ALTER TABLE traces ADD COLUMN IF NOT EXISTS route_policy VARCHAR(20);
ALTER TABLE traces ADD COLUMN IF NOT EXISTS provider VARCHAR(50);
ALTER TABLE traces ADD COLUMN IF NOT EXISTS tokens INTEGER NOT NULL DEFAULT 0;
ALTER TABLE traces ADD COLUMN IF NOT EXISTS prompt_tokens INTEGER NOT NULL DEFAULT 0;
ALTER TABLE traces ADD COLUMN IF NOT EXISTS completion_tokens INTEGER NOT NULL DEFAULT 0;
ALTER TABLE traces ADD COLUMN IF NOT EXISTS total_tokens INTEGER NOT NULL DEFAULT 0;
UPDATE traces SET total_tokens = tokens
WHERE total_tokens = 0 AND tokens > 0;
ALTER TABLE traces ADD COLUMN IF NOT EXISTS cost_inr NUMERIC(12, 8) NOT NULL DEFAULT 0;
ALTER TABLE traces ADD COLUMN IF NOT EXISTS latency_ms INTEGER NOT NULL DEFAULT 0;
ALTER TABLE traces ADD COLUMN IF NOT EXISTS cache_hit BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE traces ADD COLUMN IF NOT EXISTS fallback_used BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE traces ALTER COLUMN team_id DROP NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS ix_traces_request_id ON traces(request_id);
CREATE INDEX IF NOT EXISTS ix_traces_team_created_at ON traces(team_id, created_at);
UPDATE teams AS team
SET spent_inr = COALESCE((
        SELECT SUM(trace.cost_inr) FROM traces AS trace
        WHERE trace.team_id = team.id
    ), 0),
    spent_tokens = COALESCE((
        SELECT SUM(trace.total_tokens) FROM traces AS trace
        WHERE trace.team_id = team.id
    ), 0)
WHERE team.spent_inr = 0 AND team.spent_tokens = 0;

CREATE TABLE IF NOT EXISTS eval_runs (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    team_id UUID NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    name VARCHAR(200) NOT NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'pending',
    config JSONB,
    results JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at TIMESTAMPTZ
);
ALTER TABLE eval_runs ADD COLUMN IF NOT EXISTS config JSONB;
CREATE INDEX IF NOT EXISTS ix_eval_runs_team_created_at ON eval_runs(team_id, created_at);

CREATE TABLE IF NOT EXISTS orders (
    order_id VARCHAR(32) PRIMARY KEY,
    customer_name VARCHAR(120) NOT NULL,
    phone VARCHAR(32) NOT NULL,
    aadhaar VARCHAR(20) NOT NULL,
    product VARCHAR(200) NOT NULL,
    amount_inr INTEGER NOT NULL,
    status VARCHAR(20) NOT NULL CHECK (
        status IN ('pending', 'shipped', 'delivered', 'refunded', 'cancelled')
    ),
    order_date DATE NOT NULL,
    delivery_date DATE,
    refund_id VARCHAR(36),
    refunded_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS ix_orders_status ON orders(status);
