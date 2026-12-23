import hashlib
import json
import logging
import math
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import httpx
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from .db.models import SemanticCache

logger = logging.getLogger(__name__)
EMBEDDING_DIMENSIONS = 768
GEMINI_EMBEDDING_URL = (
    "https://generativelanguage.googleapis.com/v1beta/models/"
    "gemini-embedding-2:embedContent"
)
DEFAULT_MODEL_PRICING: dict[str, tuple[Decimal, Decimal]] = {
    "llama-3.3-70b-versatile": (Decimal("50.15"), Decimal("67.15")),
    "llama-3.1-8b-instant": (Decimal("4.25"), Decimal("6.80")),
}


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
    messages = payload.get("messages")
    return (
        not payload.get("stream")
        and not payload.get("tools")
        and not payload.get("tool_choice")
        and not payload.get("response_format")
        and bool(messages)
        and all(
            isinstance(message, dict)
            and isinstance(message.get("content"), str)
            and not message.get("tool_calls")
            and message.get("role") in {"system", "user", "assistant"}
            for message in messages
        )
    )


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
) -> dict[str, Any] | None:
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
) -> None:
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


def completion_cost_inr(
    model: str, input_tokens: int, output_tokens: int
) -> Decimal:
    configured = os.getenv("MODEL_PRICING_INR_PER_1M")
    if configured:
        try:
            prices = json.loads(configured)
            model_prices = prices.get(model, {})
            input_rate = Decimal(str(model_prices.get("input", 0)))
            output_rate = Decimal(str(model_prices.get("output", 0)))
        except (json.JSONDecodeError, AttributeError, TypeError, ValueError) as error:
            raise ValueError("MODEL_PRICING_INR_PER_1M must be a model-to-rate JSON object") from error
    else:
        input_rate, output_rate = DEFAULT_MODEL_PRICING.get(
            model, (Decimal("0"), Decimal("0"))
        )
    total = (
        Decimal(input_tokens) * input_rate
        + Decimal(output_tokens) * output_rate
    ) / Decimal(1_000_000)
    return total.quantize(Decimal("0.00000001"))


def cache_hit_key(team_id: Any) -> str:
    return f"tomato:cache_hits:{team_id}"
