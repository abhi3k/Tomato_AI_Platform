from typing import Any

import pytest
import httpx
from sqlalchemy.dialects import postgresql

from gateway.cache import (
    EMBEDDING_DIMENSIONS,
    GEMINI_EMBEDDING_URL,
    GeminiEmbedder,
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
    assert "semantic_cache.entity_ids" in sql
    assert "semantic_cache.expires_at > now()" in sql
    assert "semantic_cache.embedding <=>" in sql
    distance_limit = session.statement.compile(
        dialect=postgresql.dialect()
    ).params["param_1"]
    assert distance_limit == pytest.approx(0.08)


@pytest.mark.asyncio
async def test_gemini_embedder_requests_768_dimensions_from_supported_endpoint() -> None:
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={"embedding": {"values": [0.25] * EMBEDDING_DIMENSIONS}},
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    embedder = GeminiEmbedder(api_key="test-key", client=client)
    try:
        vector = await embedder.embed("redacted prompt")
    finally:
        await client.aclose()

    assert len(vector) == EMBEDDING_DIMENSIONS
    assert str(requests[0].url) == GEMINI_EMBEDDING_URL
    assert requests[0].headers["x-goog-api-key"] == "test-key"
    assert requests[0].read().decode().find('"output_dimensionality":768') != -1
    assert b"redacted prompt" in requests[0].content


@pytest.mark.asyncio
async def test_gemini_embedder_rejects_wrong_dimensions_and_upstream_errors() -> None:
    invalid_client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(200, json={"embedding": {"values": [0.1]}})
        )
    )
    invalid_embedder = GeminiEmbedder(api_key="test-key", client=invalid_client)
    with pytest.raises(RuntimeError, match="768 finite numbers"):
        await invalid_embedder.embed("prompt")
    await invalid_client.aclose()

    failed_client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: httpx.Response(429))
    )
    failed_embedder = GeminiEmbedder(api_key="test-key", client=failed_client)
    with pytest.raises(RuntimeError, match="HTTP 429"):
        await failed_embedder.embed("prompt")
    await failed_client.aclose()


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
