import json
import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .db.models import Trace

TRACE_STREAM = "tomato:traces"


async def publish_trace_event(redis: Any, event: dict[str, Any]) -> str:
    fields = {
        "request_id": str(event["request_id"]),
        "team_id": str(event.get("team_id") or ""),
        "route_policy": str(event.get("route_policy") or ""),
        "provider": str(event.get("provider") or ""),
        "model": str(event.get("model") or ""),
        "tokens": str(max(int(event.get("tokens") or 0), 0)),
        "prompt_tokens": str(max(int(event.get("prompt_tokens") or 0), 0)),
        "completion_tokens": str(
            max(int(event.get("completion_tokens") or 0), 0)
        ),
        "total_tokens": str(
            max(int(event.get("total_tokens", event.get("tokens")) or 0), 0)
        ),
        "cost_inr": str(event.get("cost_inr") or "0"),
        "latency_ms": str(max(int(event.get("latency_ms") or 0), 0)),
        "cache_hit": "true" if event.get("cache_hit") else "false",
        "fallback_used": "true" if event.get("fallback_used") else "false",
        "request": json.dumps(event.get("request") or {}, separators=(",", ":"), ensure_ascii=False),
        "response": json.dumps(event.get("response") or {}, separators=(",", ":"), ensure_ascii=False),
        "status": str(event.get("status") or "completed"),
    }
    return await redis.xadd(TRACE_STREAM, fields, maxlen=100_000, approximate=True)


async def persist_trace_event(
    session_factory: async_sessionmaker[AsyncSession],
    event: dict[str, Any],
) -> None:
    team_id = str(event.get("team_id") or "")
    statement = (
        insert(Trace)
        .values(
            request_id=uuid.UUID(str(event["request_id"])),
            team_id=uuid.UUID(team_id) if team_id else None,
            route_policy=event.get("route_policy") or None,
            provider=event.get("provider") or None,
            request=event.get("request") or {},
            response=event.get("response") or {},
            model=event.get("model") or None,
            tokens=max(int(event.get("tokens") or 0), 0),
            prompt_tokens=max(int(event.get("prompt_tokens") or 0), 0),
            completion_tokens=max(int(event.get("completion_tokens") or 0), 0),
            total_tokens=max(
                int(event.get("total_tokens", event.get("tokens")) or 0), 0
            ),
            cost_inr=Decimal(str(event.get("cost_inr") or "0")),
            latency_ms=max(int(event.get("latency_ms") or 0), 0),
            cache_hit=bool(event.get("cache_hit")),
            fallback_used=bool(event.get("fallback_used")),
            status=event.get("status") or "completed",
        )
        .on_conflict_do_nothing(index_elements=[Trace.request_id])
    )
    async with session_factory() as session:
        await session.execute(statement)
        await session.commit()
