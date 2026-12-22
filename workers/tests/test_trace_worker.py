import json
import uuid

import pytest

from workers.trace_worker import _process_batch, _trace_record


def _event_fields() -> dict[str, str]:
    return {
        "request_id": str(uuid.uuid4()),
        "team_id": str(uuid.uuid4()),
        "route_policy": "fastest",
        "provider": "groq",
        "model": "llama-model",
        "tokens": "12",
        "cost_inr": "0.0012",
        "latency_ms": "45",
        "cache_hit": "false",
        "fallback_used": "true",
        "request": '{"messages":[]}',
        "response": '{"choices":[]}',
        "status": "completed",
    }


def test_trace_fields_are_converted_for_postgres() -> None:
    fields = _event_fields()

    record = _trace_record(fields)

    assert record[0] == fields["request_id"]
    assert record[1] == fields["team_id"]
    assert record[5] == 12
    assert str(record[6]) == "0.0012"
    assert record[9] is True
    assert json.loads(record[10]) == {"messages": []}
    assert json.loads(record[11]) == {"choices": []}


class FakeRedis:
    def __init__(self) -> None:
        self.acked: list[tuple[str, str, str]] = []
        self.read_count = 0
        self.fields = _event_fields()
        self.claimed: list[tuple[str, dict[str, str]]] = []

    async def xreadgroup(
        self, group: str, consumer: str, streams: dict[str, str], **kwargs: int
    ) -> list[tuple[str, list[tuple[str, dict[str, str]]]]]:
        self.read_count += 1
        if streams["tomato:traces"] == "0":
            return []
        return [("tomato:traces", [("1-0", self.fields)])]

    async def xautoclaim(
        self,
        stream: str,
        group: str,
        consumer: str,
        *,
        min_idle_time: int,
        start_id: str,
        count: int,
    ) -> tuple[str, list[tuple[str, dict[str, str]]], list[str]]:
        return "0-0", self.claimed[:count], []

    async def xack(self, stream: str, group: str, message_id: str) -> int:
        self.acked.append((stream, group, message_id))
        return 1


class FakeConnection:
    def __init__(self) -> None:
        self.query: str | None = None
        self.records: list[tuple[object, ...]] = []

    async def executemany(self, query: str, records: list[tuple[object, ...]]) -> None:
        self.query = query
        self.records = records


class FakePool:
    def __init__(self) -> None:
        self.connection = FakeConnection()

    async def __aenter__(self) -> FakeConnection:
        return self.connection

    async def __aexit__(self, *args: object) -> None:
        return None

    def acquire(self) -> "FakePool":
        return self


@pytest.mark.asyncio
async def test_trace_batch_is_inserted_before_acknowledgement() -> None:
    redis = FakeRedis()
    pool = FakePool()

    inserted = await _process_batch(redis, pool, "worker", 10)

    assert inserted == 1
    assert pool.connection.records[0][0] == redis.fields["request_id"]
    assert redis.acked == [("tomato:traces", "trace-workers", "1-0")]


@pytest.mark.asyncio
async def test_trace_worker_reclaims_abandoned_pending_messages() -> None:
    redis = FakeRedis()
    redis.claimed = [("2-0", redis.fields)]
    pool = FakePool()

    inserted = await _process_batch(redis, pool, "replacement-worker", 10)

    assert inserted == 1
    assert redis.acked == [("tomato:traces", "trace-workers", "2-0")]
