import asyncio
import json
import logging
import os
import socket
import uuid
from decimal import Decimal
from typing import Any

import asyncpg
from redis.asyncio import Redis
from redis.exceptions import RedisError, ResponseError

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("tomato-trace-worker")

TRACE_STREAM = os.getenv("TRACE_STREAM", "tomato:traces")
CONSUMER_GROUP = os.getenv("TRACE_CONSUMER_GROUP", "trace-workers")
CLAIM_IDLE_MS = 60_000
INSERT_TRACE = """
INSERT INTO traces (
    request_id,
    team_id,
    route_policy,
    provider,
    model,
    tokens,
    cost_inr,
    latency_ms,
    cache_hit,
    fallback_used,
    request,
    response,
    status
) VALUES (
    $1::uuid,
    NULLIF($2, '')::uuid,
    NULLIF($3, ''),
    NULLIF($4, ''),
    NULLIF($5, ''),
    $6,
    $7,
    $8,
    $9,
    $10,
    $11::jsonb,
    $12::jsonb,
    $13
)
ON CONFLICT (request_id) DO NOTHING
"""


def _trace_record(fields: dict[str, str]) -> tuple[Any, ...]:
    request_id = str(uuid.UUID(fields["request_id"]))
    team_id = str(fields.get("team_id") or "")
    if team_id:
        team_id = str(uuid.UUID(team_id))
    return (
        request_id,
        team_id,
        fields.get("route_policy") or "",
        fields.get("provider") or "",
        fields.get("model") or "",
        max(int(fields.get("tokens") or 0), 0),
        Decimal(fields.get("cost_inr") or "0"),
        max(int(fields.get("latency_ms") or 0), 0),
        fields.get("cache_hit", "false").lower() == "true",
        fields.get("fallback_used", "false").lower() == "true",
        json.dumps(json.loads(fields.get("request") or "{}"), separators=(",", ":")),
        json.dumps(json.loads(fields.get("response") or "{}"), separators=(",", ":")),
        fields.get("status") or "completed",
    )


async def _ensure_group(redis: Redis) -> None:
    try:
        await redis.xgroup_create(TRACE_STREAM, CONSUMER_GROUP, id="0", mkstream=True)
    except ResponseError as error:
        if "BUSYGROUP" not in str(error):
            raise


async def _process_batch(
    redis: Redis, pool: asyncpg.Pool, consumer_name: str, batch_size: int
) -> int:
    entries = await redis.xreadgroup(
        CONSUMER_GROUP,
        consumer_name,
        {TRACE_STREAM: "0"},
        count=batch_size,
    )
    if not entries or not entries[0][1]:
        _next_id, claimed_messages, _deleted_ids = await redis.xautoclaim(
            TRACE_STREAM,
            CONSUMER_GROUP,
            consumer_name,
            min_idle_time=CLAIM_IDLE_MS,
            start_id="0-0",
            count=batch_size,
        )
        if claimed_messages:
            entries = [(TRACE_STREAM, claimed_messages)]
        else:
            entries = await redis.xreadgroup(
                CONSUMER_GROUP,
                consumer_name,
                {TRACE_STREAM: ">"},
                count=batch_size,
                block=5000,
            )
    messages = [
        (stream, message_id, fields)
        for stream, stream_messages in entries
        for message_id, fields in stream_messages
    ]
    if not messages:
        return 0

    records = [_trace_record(fields) for _stream, _message_id, fields in messages]
    async with pool.acquire() as connection:
        await connection.executemany(INSERT_TRACE, records)
    for stream, message_id, _fields in messages:
        await redis.xack(stream, CONSUMER_GROUP, message_id)
    return len(messages)


async def run() -> None:
    redis = Redis.from_url(
        os.getenv("REDIS_URL", "redis://localhost:6379/0"),
        decode_responses=True,
    )
    database_url = os.getenv(
        "DATABASE_URL", "postgresql://tomato:tomato@localhost:5432/tomato_ai"
    )
    pool = await asyncpg.create_pool(database_url, min_size=1, max_size=5)
    consumer_name = socket.gethostname()
    batch_size = max(int(os.getenv("TRACE_BATCH_SIZE", "100")), 1)
    try:
        await _ensure_group(redis)
        logger.info(
            "Consuming Redis trace stream %s as %s in group %s",
            TRACE_STREAM,
            consumer_name,
            CONSUMER_GROUP,
        )
        while True:
            try:
                count = await _process_batch(redis, pool, consumer_name, batch_size)
                if count:
                    logger.info("Inserted and acknowledged %d traces", count)
            except (RedisError, asyncpg.PostgresError, ValueError, KeyError):
                logger.exception("Could not process trace batch; messages remain pending")
                await asyncio.sleep(1)
    finally:
        await redis.aclose()
        await pool.close()


if __name__ == "__main__":
    asyncio.run(run())
