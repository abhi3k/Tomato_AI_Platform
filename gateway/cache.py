import hashlib
import json
import logging
import math
import os
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import httpx
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from .cache_safety import extract_entity_identifiers, is_cacheable_request
from .db.models import SemanticCache
from .pricing import calculate_cost_inr

logger = logging.getLogger(__name__)
EMBEDDING_DIMENSIONS = 768
GEMINI_EMBEDDING_URL = (
    "https://generativelanguage.googleapis.com/v1beta/models/"
    "gemini-embedding-2:embedContent"
)
class GeminiEmbedder:
    def __init__(
        self,
        api_key: str | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.api_key = api_key if api_key is not None else os.getenv("GEMINI_API_KEY", "")
        self._client = client or httpx.AsyncClient(timeout=20.0)
        self._owns_client = client is None

    async def embed(self, text: str) -> list[float]:
        if not self.api_key:
            raise RuntimeError("GEMINI_API_KEY is required for semantic cache embeddings")
        try:
            response = await self._client.post(
                GEMINI_EMBEDDING_URL,
                headers={"x-goog-api-key": self.api_key},
                json={
                    "content": {
                        "parts": [
                            {"text": f"task: sentence similarity | query: {text}"}
                        ]
                    },
                    "output_dimensionality": EMBEDDING_DIMENSIONS,
                },
            )
            response.raise_for_status()
        except httpx.HTTPStatusError as error:
            raise RuntimeError(
                f"Gemini embedding request failed with HTTP "
                f"{error.response.status_code}"
            ) from error
        except httpx.HTTPError as error:
            raise RuntimeError("Gemini embedding request failed") from error
        try:
            values = response.json()["embedding"]["values"]
        except (KeyError, TypeError, ValueError) as error:
            raise RuntimeError("Gemini returned an invalid embedding response") from error
        if (
            not isinstance(values, list)
            or len(values) != EMBEDDING_DIMENSIONS
            or any(
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                for value in values
            )
        ):
            raise RuntimeError(
                f"Gemini embedding must contain {EMBEDDING_DIMENSIONS} finite numbers"
            )
        return [float(value) for value in values]

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()


def cacheable_request(payload: dict[str, Any]) -> bool:
    return is_cacheable_request(payload, {})[0]


def _message_text(messages: list[dict[str, Any]]) -> str:
    return json.dumps(messages, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _cache_key(payload: dict[str, Any]) -> str:
    options = {key: value for key, value in payload.items() if key != "messages"}
    encoded = json.dumps(options, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def cache_similarity_threshold() -> float:
    threshold = float(os.getenv("CACHE_SIMILARITY_THRESHOLD", "0.92"))
    if not 0 <= threshold <= 1:
        raise ValueError("CACHE_SIMILARITY_THRESHOLD must be between 0 and 1")
    return threshold


async def lookup_cached_response(
    session: AsyncSession,
    *,
    team_id: Any,
    payload: dict[str, Any],
    embedding: list[float],
    headers: Mapping[str, str] | None = None,
) -> dict[str, Any] | None:
    cacheable, _reason = is_cacheable_request(payload, headers)
    if not cacheable:
        return None
    if len(embedding) != EMBEDDING_DIMENSIONS:
        raise RuntimeError(
            f"Embedding has {len(embedding)} dimensions; "
            f"expected {EMBEDDING_DIMENSIONS}"
        )
    threshold = cache_similarity_threshold()
    distance = SemanticCache.embedding.cosine_distance(embedding)
    statement = (
        select(SemanticCache.response)
        .where(SemanticCache.team_id == team_id)
        .where(SemanticCache.cache_key == _cache_key(payload))
        .where(
            SemanticCache.entity_ids
            == sorted(extract_entity_identifiers(payload["messages"]))
        )
        .where(SemanticCache.expires_at > func.now())
        .where(distance < (1.0 - threshold))
        .order_by(distance)
        .limit(1)
    )
    try:
        cached = await session.scalar(statement)
    except SQLAlchemyError as error:
        logger.exception("Semantic cache lookup failed")
        raise RuntimeError("Semantic cache is unavailable") from error
    if cached is None:
        return None
    try:
        return json.loads(cached)
    except (TypeError, json.JSONDecodeError) as error:
        raise RuntimeError("Semantic cache contains an invalid response") from error


async def store_cached_response(
    session: AsyncSession,
    *,
    team_id: Any,
    payload: dict[str, Any],
    response: dict[str, Any],
    embedding: list[float],
    headers: Mapping[str, str] | None = None,
) -> None:
    cacheable, _reason = is_cacheable_request(payload, headers)
    if not cacheable:
        return
    if len(embedding) != EMBEDDING_DIMENSIONS:
        raise RuntimeError(
            f"Embedding has {len(embedding)} dimensions; "
            f"expected {EMBEDDING_DIMENSIONS}"
        )
    lifetime = int(os.getenv("SEMANTIC_CACHE_TTL_SECONDS", "86400"))
    if lifetime <= 0:
        raise ValueError("SEMANTIC_CACHE_TTL_SECONDS must be greater than zero")
    entry = SemanticCache(
        team_id=team_id,
        cache_key=_cache_key(payload),
        query=_message_text(payload["messages"]),
        entity_ids=sorted(extract_entity_identifiers(payload["messages"])),
        response=json.dumps(response, separators=(",", ":"), ensure_ascii=False),
        embedding=embedding,
        expires_at=datetime.now(timezone.utc) + timedelta(seconds=lifetime),
    )
    try:
        session.add(entry)
        await session.commit()
    except SQLAlchemyError as error:
        await session.rollback()
        logger.exception("Could not store semantic cache response")
        raise RuntimeError("Semantic cache is unavailable") from error


def completion_usage(response: Any) -> tuple[int, int]:
    if isinstance(response, dict):
        usage = response.get("usage") or {}
    else:
        usage = getattr(response, "usage", None)
        if usage is not None and hasattr(usage, "model_dump"):
            usage = usage.model_dump()
    if not isinstance(usage, dict):
        return 0, 0
    return (
        max(int(usage.get("prompt_tokens") or 0), 0),
        max(int(usage.get("completion_tokens") or 0), 0),
    )


def has_completion_usage(response: Any) -> bool:
    usage = response.get("usage") if isinstance(response, dict) else getattr(
        response, "usage", None
    )
    return usage is not None


def completion_cost_inr(
    model: str, input_tokens: int, output_tokens: int
) -> Decimal:
    return Decimal(str(calculate_cost_inr(model, input_tokens, output_tokens)))


def cache_hit_key(team_id: Any) -> str:
    return f"tomato:cache_hits:{team_id}"
