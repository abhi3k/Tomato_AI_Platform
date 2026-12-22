import json
from typing import Any


TRACE_STREAM = "tomato:traces"


async def publish_trace_event(redis: Any, event: dict[str, Any]) -> str:
    fields = {
        "request_id": str(event["request_id"]),
        "team_id": str(event.get("team_id") or ""),
        "route_policy": str(event.get("route_policy") or ""),
        "provider": str(event.get("provider") or ""),
        "model": str(event.get("model") or ""),
        "tokens": str(max(int(event.get("tokens") or 0), 0)),
        "cost_inr": str(event.get("cost_inr") or "0"),
        "latency_ms": str(max(int(event.get("latency_ms") or 0), 0)),
        "cache_hit": "true" if event.get("cache_hit") else "false",
        "fallback_used": "true" if event.get("fallback_used") else "false",
        "request": json.dumps(event.get("request") or {}, separators=(",", ":"), ensure_ascii=False),
        "response": json.dumps(event.get("response") or {}, separators=(",", ":"), ensure_ascii=False),
        "status": str(event.get("status") or "completed"),
    }
    return await redis.xadd(TRACE_STREAM, fields, maxlen=100_000, approximate=True)
