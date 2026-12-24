from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine


async def apply_gateway_migrations(engine: AsyncEngine) -> None:
    statements = (
        "ALTER TABLE teams ADD COLUMN IF NOT EXISTS default_policy "
        "VARCHAR(20) NOT NULL DEFAULT 'cheapest'",
        "ALTER TABLE teams ADD COLUMN IF NOT EXISTS rpm INTEGER",
        "ALTER TABLE teams ADD COLUMN IF NOT EXISTS budget_inr NUMERIC(12, 2)",
        "ALTER TABLE teams ADD COLUMN IF NOT EXISTS token_budget INTEGER",
        "ALTER TABLE teams ADD COLUMN IF NOT EXISTS spent_inr "
        "NUMERIC(18, 6) NOT NULL DEFAULT 0",
        "ALTER TABLE teams ADD COLUMN IF NOT EXISTS spent_tokens "
        "INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE teams ADD COLUMN IF NOT EXISTS blocked_topics "
        "JSONB NOT NULL DEFAULT '[]'::jsonb",
        "ALTER TABLE api_keys ADD COLUMN IF NOT EXISTS rpm INTEGER",
        "ALTER TABLE prompts ADD COLUMN IF NOT EXISTS active "
        "BOOLEAN NOT NULL DEFAULT false",
        "UPDATE prompts AS prompt SET active = true "
        "WHERE NOT EXISTS (SELECT 1 FROM prompts AS active_prompt "
        "WHERE active_prompt.team_id = prompt.team_id "
        "AND active_prompt.name = prompt.name AND active_prompt.active) "
        "AND prompt.version = (SELECT MAX(latest.version) FROM prompts AS latest "
        "WHERE latest.team_id = prompt.team_id AND latest.name = prompt.name)",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_prompts_team_name_version "
        "ON prompts(team_id, name, version)",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_prompts_active "
        "ON prompts(team_id, name) WHERE active",
        "ALTER TABLE eval_runs ADD COLUMN IF NOT EXISTS config JSONB",
        "ALTER TABLE traces ADD COLUMN IF NOT EXISTS request_id UUID "
        "NOT NULL DEFAULT gen_random_uuid()",
        "ALTER TABLE traces ADD COLUMN IF NOT EXISTS route_policy VARCHAR(20)",
        "ALTER TABLE traces ADD COLUMN IF NOT EXISTS provider VARCHAR(50)",
        "ALTER TABLE traces ADD COLUMN IF NOT EXISTS tokens INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE traces ADD COLUMN IF NOT EXISTS prompt_tokens "
        "INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE traces ADD COLUMN IF NOT EXISTS completion_tokens "
        "INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE traces ADD COLUMN IF NOT EXISTS total_tokens "
        "INTEGER NOT NULL DEFAULT 0",
        "UPDATE traces SET total_tokens = tokens "
        "WHERE total_tokens = 0 AND tokens > 0",
        "ALTER TABLE traces ADD COLUMN IF NOT EXISTS cost_inr "
        "NUMERIC(12, 8) NOT NULL DEFAULT 0",
        "ALTER TABLE traces ADD COLUMN IF NOT EXISTS latency_ms "
        "INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE traces ADD COLUMN IF NOT EXISTS cache_hit "
        "BOOLEAN NOT NULL DEFAULT false",
        "ALTER TABLE traces ADD COLUMN IF NOT EXISTS fallback_used "
        "BOOLEAN NOT NULL DEFAULT false",
        "ALTER TABLE traces ALTER COLUMN team_id DROP NOT NULL",
        "CREATE UNIQUE INDEX IF NOT EXISTS ix_traces_request_id ON traces(request_id)",
        "UPDATE teams AS team SET "
        "spent_inr = COALESCE((SELECT SUM(trace.cost_inr) FROM traces AS trace "
        "WHERE trace.team_id = team.id), 0), "
        "spent_tokens = COALESCE((SELECT SUM(trace.total_tokens) FROM traces AS trace "
        "WHERE trace.team_id = team.id), 0) "
        "WHERE team.spent_inr = 0 AND team.spent_tokens = 0",
    )
    async with engine.begin() as connection:
        entity_ids_exists = await connection.scalar(
            text(
                "SELECT EXISTS (SELECT 1 FROM pg_attribute AS attribute "
                "JOIN pg_class AS relation ON relation.oid = attribute.attrelid "
                "JOIN pg_namespace AS namespace ON namespace.oid = relation.relnamespace "
                "WHERE namespace.nspname = current_schema() "
                "AND relation.relname = 'semantic_cache' "
                "AND attribute.attname = 'entity_ids' "
                "AND NOT attribute.attisdropped)"
            )
        )
        if not entity_ids_exists:
            await connection.execute(
                text(
                    "ALTER TABLE semantic_cache ADD COLUMN entity_ids "
                    "JSONB NOT NULL DEFAULT '[]'::jsonb"
                )
            )
            await connection.execute(text("DELETE FROM semantic_cache"))
        for statement in statements:
            await connection.execute(text(statement))
        dimension = await connection.scalar(
            text(
                "SELECT format_type(attribute.atttypid, attribute.atttypmod) "
                "FROM pg_attribute AS attribute "
                "JOIN pg_class AS relation ON relation.oid = attribute.attrelid "
                "JOIN pg_namespace AS namespace ON namespace.oid = relation.relnamespace "
                "WHERE namespace.nspname = current_schema() "
                "AND relation.relname = 'semantic_cache' "
                "AND attribute.attname = 'embedding' "
                "AND NOT attribute.attisdropped"
            )
        )
        if dimension != "vector(768)":
            await connection.execute(text("DELETE FROM semantic_cache"))
            await connection.execute(
                text(
                    "ALTER TABLE semantic_cache ALTER COLUMN embedding "
                    "TYPE vector(768) USING "
                    "(array_fill(0::real, ARRAY[768])::vector(768))"
                )
            )
