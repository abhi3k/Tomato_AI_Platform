from collections.abc import Mapping
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine


def _default_matches(column: Mapping[str, Any], expected: str) -> bool:
    default = str(column.get("column_default") or "")
    for cast in ("::integer", "::int4", "::numeric", "::jsonb"):
        default = default.replace(cast, "")
    return default.strip(" ()") == expected


async def ensure_team_constraint_schema(engine: AsyncEngine) -> bool:
    schema_changed = False
    async with engine.begin() as connection:
        result = await connection.execute(
            text(
                "SELECT column_name, data_type, numeric_scale, is_nullable, "
                "column_default FROM information_schema.columns "
                "WHERE table_schema = current_schema() "
                "AND table_name = 'teams'"
            )
        )
        columns = {row["column_name"]: row for row in result.mappings()}
        if not columns:
            raise RuntimeError(
                "The teams table is missing; initialize the database before startup"
            )

        if "rpm" not in columns:
            await connection.execute(
                text(
                    "ALTER TABLE teams ADD COLUMN rpm INTEGER "
                    "DEFAULT 60"
                )
            )
            schema_changed = True
        else:
            if not _default_matches(columns["rpm"], "60"):
                await connection.execute(
                    text("ALTER TABLE teams ALTER COLUMN rpm SET DEFAULT 60")
                )
                schema_changed = True
            if columns["rpm"]["is_nullable"] != "YES":
                await connection.execute(
                    text("ALTER TABLE teams ALTER COLUMN rpm DROP NOT NULL")
                )
                schema_changed = True

        if "budget_inr" not in columns:
            await connection.execute(
                text("ALTER TABLE teams ADD COLUMN budget_inr NUMERIC(18, 6)")
            )
            schema_changed = True
        elif columns["budget_inr"]["is_nullable"] != "YES":
            await connection.execute(
                text("ALTER TABLE teams ALTER COLUMN budget_inr DROP NOT NULL")
            )
            schema_changed = True

        if "blocked_topics" not in columns:
            await connection.execute(
                text(
                    "ALTER TABLE teams ADD COLUMN blocked_topics "
                    "JSONB NOT NULL DEFAULT '[]'::jsonb"
                )
            )
            schema_changed = True
        else:
            if not _default_matches(columns["blocked_topics"], "'[]'"):
                await connection.execute(
                    text(
                        "ALTER TABLE teams ALTER COLUMN blocked_topics "
                        "SET DEFAULT '[]'::jsonb"
                    )
                )
                schema_changed = True
            if columns["blocked_topics"]["is_nullable"] == "YES":
                await connection.execute(
                    text(
                        "UPDATE teams SET blocked_topics = '[]'::jsonb "
                        "WHERE blocked_topics IS NULL"
                    )
                )
                await connection.execute(
                    text(
                        "ALTER TABLE teams ALTER COLUMN blocked_topics SET NOT NULL"
                    )
                )
                schema_changed = True

        if "spent_inr" not in columns:
            await connection.execute(
                text(
                    "ALTER TABLE teams ADD COLUMN spent_inr "
                    "NUMERIC(18, 6) NOT NULL DEFAULT 0"
                )
            )
            schema_changed = True
        else:
            if not _default_matches(columns["spent_inr"], "0"):
                await connection.execute(
                    text("ALTER TABLE teams ALTER COLUMN spent_inr SET DEFAULT 0")
                )
                schema_changed = True
            if columns["spent_inr"]["is_nullable"] == "YES":
                await connection.execute(
                    text("UPDATE teams SET spent_inr = 0 WHERE spent_inr IS NULL")
                )
                await connection.execute(
                    text("ALTER TABLE teams ALTER COLUMN spent_inr SET NOT NULL")
                )
                schema_changed = True

        for column_name in ("budget_inr", "spent_inr"):
            column = columns.get(column_name)
            if column is not None and (
                column["data_type"] != "numeric" or column["numeric_scale"] != 6
            ):
                await connection.execute(
                    text(
                        f"ALTER TABLE teams ALTER COLUMN {column_name} "
                        "TYPE NUMERIC(18, 6) "
                        f"USING {column_name}::NUMERIC(18, 6)"
                    )
                )
                schema_changed = True

    if schema_changed:
        await engine.dispose()
    return schema_changed


async def apply_gateway_migrations(engine: AsyncEngine) -> None:
    statements = (
        "ALTER TABLE teams ADD COLUMN IF NOT EXISTS default_policy "
        "VARCHAR(20) NOT NULL DEFAULT 'cheapest'",
        "ALTER TABLE teams ADD COLUMN IF NOT EXISTS token_budget INTEGER",
        "ALTER TABLE teams ADD COLUMN IF NOT EXISTS spent_tokens "
        "INTEGER NOT NULL DEFAULT 0",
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
