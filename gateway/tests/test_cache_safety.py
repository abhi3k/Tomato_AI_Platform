import json
from typing import Any

import pytest

from gateway.cache import (
    EMBEDDING_DIMENSIONS,
    lookup_cached_response,
    store_cached_response,
)
from gateway.cache_safety import (
    extract_entity_identifiers,
    is_cacheable_request,
)


class CacheSession:
    def __init__(self) -> None:
        self.entry: Any = None
        self.lookup_count = 0
        self.commit_count = 0

    async def scalar(self, _statement: Any) -> str | None:
        self.lookup_count += 1
        if self.entry is None:
            return None
        return self.entry.response

    def add(self, entry: Any) -> None:
        self.entry = entry

    async def commit(self) -> None:
        self.commit_count += 1

    async def rollback(self) -> None:
        return None


def _payload(prompt: str) -> dict[str, Any]:
    return {
        "model": "auto",
        "messages": [{"role": "user", "content": prompt}],
    }


def _embedding() -> list[float]:
    return [1.0] + [0.0] * (EMBEDDING_DIMENSIONS - 1)


@pytest.mark.asyncio
async def test_order_ids_bypass_lookup_and_write_and_keep_answers_distinct() -> None:
    session = CacheSession()
    answers: list[str] = []
    for order_id in ("ORD-101", "ORD-102"):
        payload = _payload(f"What is the refund status of {order_id}?")
        cacheable, _reason = is_cacheable_request(payload, {})
        assert not cacheable

        cached = await lookup_cached_response(
            session,
            team_id="team",
            payload=payload,
            embedding=_embedding(),
        )
        if cached is None:
            answer = f"{order_id} is currently delivered."
            answers.append(answer)
            await store_cached_response(
                session,
                team_id="team",
                payload=payload,
                response={"answer": answer},
                embedding=_embedding(),
            )

    assert answers == [
        "ORD-101 is currently delivered.",
        "ORD-102 is currently delivered.",
    ]
    assert session.lookup_count == 0
    assert session.entry is None
    assert session.commit_count == 0


@pytest.mark.asyncio
async def test_repeated_order_state_prompt_always_misses() -> None:
    session = CacheSession()
    payload = _payload("What is the refund status of ORD-101?")

    first = await lookup_cached_response(
        session, team_id="team", payload=payload, embedding=_embedding()
    )
    await store_cached_response(
        session,
        team_id="team",
        payload=payload,
        response={"answer": "The order has not been refunded."},
        embedding=_embedding(),
    )
    second = await lookup_cached_response(
        session, team_id="team", payload=payload, embedding=_embedding()
    )
    await store_cached_response(
        session,
        team_id="team",
        payload=payload,
        response={"answer": "The order has been refunded."},
        embedding=_embedding(),
    )

    assert first is None
    assert second is None
    assert session.lookup_count == 0
    assert session.commit_count == 0
    assert session.entry is None


@pytest.mark.asyncio
async def test_general_refund_policy_queries_can_reuse_semantic_cache() -> None:
    session = CacheSession()
    prompts = (
        "What is Tomato's standard refund window?",
        "How many days do I have to request a refund at Tomato?",
    )
    cached_response = {"answer": "Refunds are available within 30 days."}

    first_payload = _payload(prompts[0])
    first = await lookup_cached_response(
        session, team_id="team", payload=first_payload, embedding=_embedding()
    )
    assert first is None
    await store_cached_response(
        session,
        team_id="team",
        payload=first_payload,
        response=cached_response,
        embedding=_embedding(),
    )

    second_payload = _payload(prompts[1])
    second = await lookup_cached_response(
        session, team_id="team", payload=second_payload, embedding=_embedding()
    )

    assert second == cached_response
    assert session.lookup_count == 2
    assert session.commit_count == 1
    assert session.entry.entity_ids == []
    assert json.loads(session.entry.response) == cached_response


def test_classifier_extracts_ids_and_honors_cache_controls() -> None:
    messages = [
        {"role": "user", "content": "Check order ord_101 and ticket #1234"}
    ]
    assert extract_entity_identifiers(messages) == {"ORD_101", "#1234"}

    payload = _payload("What is Tomato's standard refund window?")
    assert is_cacheable_request(payload, {})[0]
    assert not is_cacheable_request(payload, {"Cache-Control": "private, no-cache"})[0]
    assert not is_cacheable_request(payload, {"X-Tomato-No-Cache": "true"})[0]
    assert not is_cacheable_request({**payload, "temperature": 0.31}, {})[0]
