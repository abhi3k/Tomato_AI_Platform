import asyncio
import json
import logging
import math
import time
import uuid
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from decimal import Decimal
from statistics import mean
from typing import Any

import httpx
from starlette.types import ASGIApp
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .cache import completion_cost_inr, completion_usage
from .db.models import EvalRun
from .guardrails import redact_pii, response_content
from .prompt_registry import render_prompt_template
from .providers import GeminiProvider, GroqProvider, OpenAICompatibleProvider

logger = logging.getLogger("tomato-eval-runner")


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
    dataset: list[dict[str, Any]],
    providers: Sequence[OpenAICompatibleProvider],
    app: ASGIApp | None = None,
    bearer_token: str | None = None,
) -> dict[str, Any]:
    provider_semaphores = {
        provider.name: asyncio.Semaphore(5) for provider in providers
    }

    async def evaluate_with_client(
        gateway_client: httpx.AsyncClient | None,
    ) -> list[tuple[str, dict[str, Any]]]:
        async def evaluate_sample(
            *,
            version: str,
            prompt: str,
            item: dict[str, Any],
            provider: OpenAICompatibleProvider,
        ) -> dict[str, Any]:
            raw_output = ""
            trace_id: str | None = None
            cost = Decimal("0")
            started = time.perf_counter()
            redacted_input = redact_pii(item["input"])
            redacted_expected = redact_pii(item["expected_output"])
            try:
                if not getattr(provider, "available", True):
                    raise RuntimeError(f"{provider.name} is not configured")
                render_vars = {"input": item["input"], **(item.get("variables") or {})}
                system_prompt = render_prompt_template(prompt, render_vars)
                async with provider_semaphores[provider.name]:
                    started = time.perf_counter()
                    if gateway_client is not None:
                        response = await gateway_client.post(
                            "/v1/chat/completions",
                            headers={
                                "Authorization": f"Bearer {bearer_token}",
                                "Cache-Control": "no-cache",
                            },
                            json={
                                "model": f"{provider.name}/{provider.default_model}",
                                "messages": [
                                    {
                                        "role": "system",
                                        "content": redact_pii(system_prompt),
                                    },
                                    {"role": "user", "content": redacted_input},
                                ],
                                "temperature": 0,
                            },
                        )
                        trace_id = response.headers.get("X-Request-ID")
                        response.raise_for_status()
                        data = response.json()
                        raw_output = redact_pii(response_content(data) or "")
                        input_tokens, output_tokens = completion_usage(data)
                    else:
                        direct_response = await provider.create_chat_completion(
                            {
                                "messages": [
                                    {
                                        "role": "system",
                                        "content": redact_pii(system_prompt),
                                    },
                                    {"role": "user", "content": redacted_input},
                                ],
                                "temperature": 0,
                            },
                            provider.default_model,
                        )
                        content = response_content(direct_response)
                        raw_output = (
                            redact_pii(content) if isinstance(content, str) else ""
                        )
                        input_tokens, output_tokens = completion_usage(direct_response)
                cost = completion_cost_inr(
                    provider.default_model, input_tokens, output_tokens
                )
                try:
                    json.loads(raw_output)
                    valid_json = True
                except json.JSONDecodeError:
                    valid_json = False
                exact_match = _normalized_output(raw_output) == _normalized_output(
                    redacted_expected
                )
                error = False
            except Exception:
                logger.exception(
                    "Provider %s failed evaluation sample for %s v%s",
                    provider.name,
                    slug,
                    version,
                )
                valid_json = False
                exact_match = False
                error = True
            return {
                "input": redacted_input,
                "expected_output": redacted_expected,
                "actual_output": raw_output,
                "latency_ms": int((time.perf_counter() - started) * 1000),
                "cost": cost,
                "cost_inr": str(cost.quantize(Decimal("0.00000001"))),
                "trace_id": trace_id,
                "valid_json": valid_json,
                "exact_match": exact_match,
                "error": error,
            }

        async def evaluate_provider(
            version: str,
            prompt: str,
            provider: OpenAICompatibleProvider,
        ) -> tuple[str, dict[str, Any]]:
            samples = await asyncio.gather(
                *(
                    evaluate_sample(
                        version=version,
                        prompt=prompt,
                        item=item,
                        provider=provider,
                    )
                    for item in dataset
                )
            )
            sample_count = len(samples)
            latencies = [sample["latency_ms"] for sample in samples]
            costs = [sample["cost"] for sample in samples]
            provider_result = {
                "model": provider.default_model,
                "json_validity": round(
                    sum(sample["valid_json"] for sample in samples) / sample_count, 4
                ),
                "exact_match_accuracy": round(
                    sum(sample["exact_match"] for sample in samples) / sample_count, 4
                ),
                "p50_latency_ms": _percentile(latencies, 0.5),
                "p95_latency_ms": _percentile(latencies, 0.95),
                "avg_latency_ms": round(mean(latencies), 2) if latencies else 0,
                "cost_inr": str(
                    sum(costs, Decimal("0")).quantize(Decimal("0.00000001"))
                ),
                "errors": sum(sample["error"] for sample in samples),
                "samples": sample_count,
                "sample_results": [
                    {key: value for key, value in sample.items() if key != "cost"}
                    for sample in samples
                ],
            }
            return version, {provider.name: provider_result}

        return list(
            await asyncio.gather(
                *(
                    evaluate_provider(version, prompt, provider)
                    for version, prompt in versions.items()
                    for provider in providers
                )
            )
        )

    if app is not None and bearer_token:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://tomato-gateway",
        ) as gateway_client:
            grouped_results = await evaluate_with_client(gateway_client)
    else:
        grouped_results = await evaluate_with_client(None)
    results_by_version: dict[str, dict[str, Any]] = {}
    for version, provider_result in grouped_results:
        results_by_version.setdefault(version, {}).update(provider_result)

    comparisons = {
        f"v{version}": {
            "version": int(version),
            "providers": results_by_version[version],
        }
        for version in versions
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
    *,
    app: ASGIApp | None = None,
    bearer_token: str | None = None,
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
            else [GroqProvider(), GeminiProvider()]
        )
        try:
            results = await evaluate_comparison(
                slug=config["slug"],
                versions=config["versions"],
                dataset=config["dataset"],
                providers=providers,
                app=app,
                bearer_token=bearer_token,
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
