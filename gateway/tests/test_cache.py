from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from gateway.cache import (
    EMBEDDING_DIMENSIONS,
    cacheable_request,
    lookup_cached_response,
)


class FakeSession:
    def __init__(self, response: str | None) -> None:
        self.response = response
        self.statement: Any = None

    async def scalar(self, statement: Any) -> str | None:
        self.statement = statement
        return self.response


@pytest.mark.asyncio
async def test_semantic_lookup_scopes_team_expiry_and_similarity(monkeypatch: Any) -> None:
    monkeypatch.setenv("CACHE_SIMILARITY_THRESHOLD", "0.92")
    session = FakeSession('{"id":"cached"}')
    payload = {
        "model": "auto",
        "messages": [{"role": "user", "content": "question"}],
        "stream": False,
    }

    cached = await lookup_cached_response(
        session,
        team_id="team-123",
        payload=payload,
        embedding=[1.0] + [0.0] * (EMBEDDING_DIMENSIONS - 1),
    )

    sql = str(session.statement.compile(dialect=postgresql.dialect()))
    assert cached == {"id": "cached"}
    assert "semantic_cache.team_id" in sql
    assert "semantic_cache.expires_at > now()" in sql
    assert "semantic_cache.embedding <=>" in sql
    distance_limit = session.statement.compile(
        dialect=postgresql.dialect()
    ).params["param_1"]
    assert distance_limit == pytest.approx(0.08)


def test_semantic_cache_bypasses_streaming_and_tool_requests() -> None:
    base = {"messages": [{"role": "user", "content": "hello"}]}
    assert cacheable_request(base)
    assert not cacheable_request({**base, "stream": True})
    assert not cacheable_request({**base, "tools": [{"type": "function"}]})
    assert not cacheable_request(
        {"messages": [{"role": "user", "content": [{"type": "image_url"}]}]}
    )
    assert not cacheable_request(
        {"messages": [{"role": "tool", "content": "tool output"}]}
    )
