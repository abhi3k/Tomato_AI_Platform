import asyncio
import json
import logging
import math
import os
import time
import uuid
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from decimal import Decimal
from statistics import mean
from typing import Any

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from .cache import completion_cost_inr, completion_usage
from .db.models import EvalRun
from .guardrails import redact_pii, response_content
from .providers import GroqProvider, OllamaProvider, OpenAICompatibleProvider

logger = logging.getLogger("tomato-eval-worker")
EVAL_QUEUE = os.getenv("EVAL_QUEUE", "tomato:evals")


def _percentile(values: Sequence[int], percentile: float) -> float:
    if not values:
        return 0
    ordered = sorted(values)
    position = (len(ordered) - 1) * percentile
    lower = math.floor(position)
    upper = math.ceil(position)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


def _normalized_output(value: str) -> str:
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        return " ".join(value.split())
    return json.dumps(parsed, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


async def evaluate_comparison(
    *,
    slug: str,
    versions: dict[str, str],
    dataset: list[dict[str, str]],
    providers: Sequence[OpenAICompatibleProvider],
) -> dict[str, Any]:
    comparisons: dict[str, Any] = {}
    for version, prompt in versions.items():
        provider_results: dict[str, Any] = {}
        for provider in providers:
            latencies: list[int] = []
            costs: list[Decimal] = []
            valid_json = 0
            exact_matches = 0
            errors = 0
            for item in dataset:
                started = time.perf_counter()
                raw_output = ""
                cost = Decimal("0")
                try:
                    if not getattr(provider, "available", True):
                        raise RuntimeError(f"{provider.name} is not configured")
                    response = await provider.create_chat_completion(
                        {
                            "messages": [
                                {
                                    "role": "system",
                                    "content": redact_pii(prompt),
                                },
                                {
                                    "role": "user",
                                    "content": redact_pii(item["input"]),
                                },
                            ],
                            "temperature": 0,
                        },
                        provider.default_model,
                    )
                    content = response_content(response)
                    raw_output = redact_pii(content) if isinstance(content, str) else ""
                    input_tokens, output_tokens = completion_usage(response)
                    cost = completion_cost_inr(
                        provider.default_model, input_tokens, output_tokens
                    )
                    try:
                        json.loads(raw_output)
                        valid_json += 1
                    except json.JSONDecodeError:
                        pass
                    expected = redact_pii(item["expected_output"])
                    if _normalized_output(raw_output) == _normalized_output(expected):
                        exact_matches += 1
                except Exception:
                    logger.exception(
                        "Provider %s failed evaluation sample for %s v%s",
                        provider.name,
                        slug,
                        version,
                    )
                    errors += 1
                latencies.append(int((time.perf_counter() - started) * 1000))
                costs.append(cost)

            sample_count = len(dataset)
            provider_results[provider.name] = {
                "model": provider.default_model,
                "json_validity": round(valid_json / sample_count, 4),
                "exact_match_accuracy": round(exact_matches / sample_count, 4),
                "p50_latency_ms": _percentile(latencies, 0.5),
                "p95_latency_ms": _percentile(latencies, 0.95),
                "avg_latency_ms": round(mean(latencies), 2) if latencies else 0,
                "cost_inr": str(sum(costs, Decimal("0")).quantize(Decimal("0.00000001"))),
                "errors": errors,
                "samples": sample_count,
            }
        comparisons[f"v{version}"] = {
            "version": int(version),
            "providers": provider_results,
        }
    return {
        "slug": slug,
        "dataset_size": len(dataset),
        "comparisons": comparisons,
    }


async def process_eval_run(
    run_id: uuid.UUID,
    session_factory: async_sessionmaker[AsyncSession],
    providers_factory: Callable[[], Sequence[OpenAICompatibleProvider]] | None = None,
) -> None:
    async with session_factory() as session:
        async with session.begin():
            run = await session.scalar(
                select(EvalRun).where(EvalRun.id == run_id).with_for_update()
            )
            if run is None or run.status != "pending":
                return
            config = run.config or {}
            run.status = "running"
    try:
        providers = (
            providers_factory()
            if providers_factory is not None
            else [GroqProvider(), OllamaProvider()]
        )
        try:
            results = await evaluate_comparison(
                slug=config["slug"],
                versions=config["versions"],
                dataset=config["dataset"],
                providers=providers,
            )
        finally:
            await asyncio.gather(*(provider.close() for provider in providers))
        status_value = "completed"
    except Exception as error:
        logger.exception("Evaluation run %s failed", run_id)
        results = {"error": str(error)}
        status_value = "failed"

    async with session_factory() as session:
        run = await session.scalar(select(EvalRun).where(EvalRun.id == run_id))
        if run is None:
            logger.error("Evaluation run %s disappeared before completion", run_id)
            return
        run.status = status_value
        run.results = results
        run.completed_at = datetime.now(timezone.utc)
        await session.commit()


async def pending_eval_run_ids(
    session_factory: async_sessionmaker[AsyncSession], limit: int = 10
) -> list[uuid.UUID]:
    async with session_factory() as session:
        run_ids = await session.scalars(
            select(EvalRun.id)
            .where(EvalRun.status == "pending")
            .order_by(EvalRun.created_at)
            .limit(limit)
        )
        return list(run_ids)


async def run() -> None:
    database_url = os.getenv(
        "DATABASE_URL",
        "postgresql+asyncpg://tomato:tomato@localhost:5432/tomato_ai",
    )
    engine = create_async_engine(database_url, pool_pre_ping=True)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    redis = Redis.from_url(
        os.getenv("REDIS_URL", "redis://localhost:6379/0"),
        decode_responses=True,
    )
    try:
        logger.info("Waiting for evaluation jobs on Redis queue %s", EVAL_QUEUE)
        while True:
            try:
                pending = await pending_eval_run_ids(session_factory)
                if pending:
                    for run_id in pending:
                        await process_eval_run(run_id, session_factory)
                    continue
                item = await redis.blpop(EVAL_QUEUE, timeout=5)
                if item is not None:
                    try:
                        payload = json.loads(item[1])
                        await process_eval_run(
                            uuid.UUID(payload["run_id"]), session_factory
                        )
                    except (json.JSONDecodeError, KeyError, ValueError):
                        logger.exception("Discarding malformed evaluation queue item")
            except (RedisError, SQLAlchemyError):
                logger.exception("Evaluation worker could not access its job stores")
                await asyncio.sleep(2)
    finally:
        await redis.aclose()
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(run())
