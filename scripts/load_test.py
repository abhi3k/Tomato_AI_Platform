"""Measure chat-completion streaming latency and in-process gateway overhead."""

from __future__ import annotations

import argparse
import asyncio
import math
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

CHUNK_DELAYS_SECONDS = (0.015, 0.020)
OVERHEAD_LIMIT_MS = 50.0


@dataclass(frozen=True)
class RequestMeasurement:
    total_ms: float
    provider_ms: float | None
    succeeded: bool


class _MockRedis:
    async def eval(self, script: str, _key_count: int, *args: Any) -> list[Any]:
        if "local count = redis.call('INCR'" in script:
            return [1, 60]
        if "local postgres_spent" in script:
            return [1, "", "0", "0"]
        if "HINCRBYFLOAT" in script:
            return ["0", "0"]
        if "local reservation_id = ARGV[3]" in script:
            return [0, 0]
        raise AssertionError("Unexpected Redis script in in-process benchmark")

    async def exists(self, _key: str) -> int:
        return 0

    async def delete(self, *_keys: str) -> int:
        return 1

    async def xadd(
        self, _stream: str, _fields: dict[str, str], **_kwargs: Any
    ) -> str:
        return "1-0"


class _MockSession:
    async def __aenter__(self) -> _MockSession:
        return self

    async def __aexit__(self, *_args: Any) -> None:
        return None

    async def execute(self, _statement: Any) -> None:
        return None

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None


class _MockSessionFactory:
    def __call__(self) -> _MockSession:
        return _MockSession()


class _MockProvider:
    name = "gemini"
    default_model = "mock-stream-model"
    available = True

    def __init__(self) -> None:
        self.provider_ms: dict[str, float] = {}
        self.active_streams = 0
        self.max_concurrent_streams = 0

    def supports(self, _model: str) -> bool:
        return False

    async def create_chat_completion(
        self, payload: dict[str, Any], _model: str
    ) -> Any:
        request_id = next(
            str(message["content"])
            for message in payload["messages"]
            if message.get("role") == "user"
        )

        async def chunks():
            self.active_streams += 1
            self.max_concurrent_streams = max(
                self.max_concurrent_streams, self.active_streams
            )
            started = time.perf_counter()
            try:
                for index, delay in enumerate(CHUNK_DELAYS_SECONDS):
                    await asyncio.sleep(delay)
                    yield {
                        "id": request_id,
                        "object": "chat.completion.chunk",
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "role": "assistant"
                                    if index == 0
                                    else None,
                                    "content": "ok" if index == 0 else ".",
                                },
                                "finish_reason": None,
                            }
                        ],
                    }
                yield {
                    "id": request_id,
                    "object": "chat.completion.chunk",
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                }
                yield {
                    "id": request_id,
                    "object": "chat.completion.chunk",
                    "choices": [],
                    "usage": {
                        "prompt_tokens": 10,
                        "completion_tokens": 2,
                        "total_tokens": 12,
                    },
                }
            finally:
                self.provider_ms[request_id] = (
                    time.perf_counter() - started
                ) * 1000
                self.active_streams -= 1

        return chunks()

    async def close(self) -> None:
        return None


def _percentile(values: list[float], percentile: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, math.ceil(percentile * len(ordered)) - 1)
    return ordered[index]


def _endpoint(url: str) -> str:
    normalized = url.rstrip("/")
    if normalized.endswith("/v1/chat/completions"):
        return normalized
    if normalized.endswith("/v1"):
        return f"{normalized}/chat/completions"
    return f"{normalized}/v1/chat/completions"


async def _execute_requests(
    client: httpx.AsyncClient,
    *,
    endpoint: str,
    requests: int,
    concurrency: int,
    api_key: str,
    provider_ms: dict[str, float] | None,
) -> tuple[list[RequestMeasurement], int]:
    semaphore = asyncio.Semaphore(concurrency)
    active_requests = 0
    max_concurrent_requests = 0

    async def execute(index: int) -> RequestMeasurement:
        nonlocal active_requests, max_concurrent_requests
        request_id = f"load-test-{index}"
        async with semaphore:
            active_requests += 1
            max_concurrent_requests = max(max_concurrent_requests, active_requests)
            started = time.perf_counter()
            try:
                response = await client.post(
                    endpoint,
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Cache-Control": "no-cache",
                    },
                    json={
                        "model": "auto",
                        "messages": [{"role": "user", "content": request_id}],
                        "stream": True,
                        "temperature": 0,
                    },
                )
                body = response.content
                succeeded = response.status_code == 200 and b"data: [DONE]" in body
            except httpx.HTTPError:
                succeeded = False
            total_ms = (time.perf_counter() - started) * 1000
            measured_provider_ms = (
                provider_ms.get(request_id) if provider_ms is not None else None
            )
            active_requests -= 1
            return RequestMeasurement(
                total_ms=total_ms,
                provider_ms=measured_provider_ms,
                succeeded=succeeded,
            )

    measurements = list(
        await asyncio.gather(*(execute(index) for index in range(requests)))
    )
    return measurements, max_concurrent_requests


def _summarize(
    measurements: list[RequestMeasurement],
    *,
    observed_concurrency: int,
    in_process: bool,
) -> dict[str, float | int | str]:
    total_times = [measurement.total_ms for measurement in measurements]
    successful = sum(measurement.succeeded for measurement in measurements)
    summary: dict[str, float | int | str] = {
        "concurrency": observed_concurrency,
        "observed_concurrency": observed_concurrency,
        "total_requests": len(measurements),
        "success_rate": successful / len(measurements) if measurements else 0.0,
        "total_p50_ms": _percentile(total_times, 0.50),
        "total_p95_ms": _percentile(total_times, 0.95),
        "gateway_overhead_p50_ms": "N/A",
        "gateway_overhead_p95_ms": "N/A",
    }
    if in_process:
        successful_without_provider_time = [
            measurement
            for measurement in measurements
            if measurement.succeeded and measurement.provider_ms is None
        ]
        if successful_without_provider_time:
            raise RuntimeError(
                "Provider duration was not recorded for every successful request"
            )
        overheads = [
            measurement.total_ms - measurement.provider_ms
            for measurement in measurements
            if measurement.succeeded and measurement.provider_ms is not None
        ]
        if overheads:
            summary["gateway_overhead_p50_ms"] = _percentile(overheads, 0.50)
            summary["gateway_overhead_p95_ms"] = _percentile(overheads, 0.95)
    return summary


def _print_summary(summary: dict[str, float | int | str]) -> None:
    columns = (
        ("concurrency", "Concurrency"),
        ("total_requests", "Total requests"),
        ("success_rate", "Success rate"),
        ("total_p50_ms", "Total p50 (ms)"),
        ("total_p95_ms", "Total p95 (ms)"),
        ("gateway_overhead_p50_ms", "Gateway overhead p50 (ms)"),
        ("gateway_overhead_p95_ms", "Gateway overhead p95 (ms)"),
    )
    values = []
    for key, _label in columns:
        value = summary[key]
        if key == "success_rate":
            values.append(f"{float(value) * 100:.1f}%")
        elif isinstance(value, float):
            values.append(f"{value:.2f}")
        else:
            values.append(str(value))
    widths = [max(len(label), len(value)) for (_, label), value in zip(columns, values)]
    header = " | ".join(label.ljust(width) for (_, label), width in zip(columns, widths))
    separator = "-+-".join("-" * width for width in widths)
    row = " | ".join(value.ljust(width) for value, width in zip(values, widths))
    print(header)
    print(separator)
    print(row)


async def _run_in_process(
    *, requests: int, concurrency: int, api_key: str
) -> tuple[list[RequestMeasurement], _MockProvider]:
    from gateway.api_dependencies import get_team
    from gateway.limits import AuthenticatedTeam
    from gateway.main import app, get_embedder, get_redis, get_router
    from gateway.routing import ProviderRouter

    redis = _MockRedis()
    provider = _MockProvider()
    session_factory = _MockSessionFactory()
    team = type(
        "LoadTestTeam",
        (),
        {
            "id": uuid.uuid4(),
            "default_policy": "cheapest",
            "rpm": None,
            "budget_inr": None,
            "token_budget": None,
            "spent_inr": 0,
            "spent_tokens": 0,
            "blocked_topics": [],
        },
    )()
    key = type("LoadTestApiKey", (), {"id": uuid.uuid4(), "rpm": None})()
    authenticated = AuthenticatedTeam(team=team, api_key=key)
    router = ProviderRouter(redis, [provider], retry_attempts=1)
    original_overrides = app.dependency_overrides.copy()
    missing = object()
    original_state = {
        name: getattr(app.state, name, missing)
        for name in ("redis", "session_factory", "router", "embedder")
    }
    app.state.redis = redis
    app.state.session_factory = session_factory
    app.state.router = router
    app.state.embedder = object()
    async def mock_team() -> AuthenticatedTeam:
        return authenticated

    async def mock_redis() -> _MockRedis:
        return redis

    async def mock_router() -> ProviderRouter:
        return router

    async def mock_embedder() -> object:
        return app.state.embedder

    app.dependency_overrides[get_team] = mock_team
    app.dependency_overrides[get_redis] = mock_redis
    app.dependency_overrides[get_router] = mock_router
    app.dependency_overrides[get_embedder] = mock_embedder
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://tomato-gateway",
        ) as client:
            measurements, observed_concurrency = await _execute_requests(
                client,
                endpoint="/v1/chat/completions",
                requests=requests,
                concurrency=concurrency,
                api_key=api_key,
                provider_ms=provider.provider_ms,
            )
        provider.max_concurrent_streams = max(
            provider.max_concurrent_streams, observed_concurrency
        )
        return measurements, provider
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(original_overrides)
        for name, value in original_state.items():
            if value is missing:
                if hasattr(app.state, name):
                    delattr(app.state, name)
            else:
                setattr(app.state, name, value)
        await router.close()


async def run_load_benchmark(
    *,
    url: str | None = None,
    api_key: str | None = None,
    concurrency: int = 50,
    requests: int = 100,
    in_process: bool | None = None,
) -> dict[str, float | int | str]:
    if concurrency < 1 or requests < 1:
        raise ValueError("concurrency and requests must be positive integers")
    if in_process is None:
        in_process = url is None
    if in_process and url:
        raise ValueError("--url and --in-process cannot be used together")

    if in_process:
        measurements, provider = await _run_in_process(
            requests=requests,
            concurrency=concurrency,
            api_key=api_key or "tomato-in-process-load-test",
        )
        return _summarize(
            measurements,
            observed_concurrency=provider.max_concurrent_streams,
            in_process=True,
        )

    if not url or not api_key:
        raise ValueError("--url and --api-key are required for live mode")
    timeout = httpx.Timeout(120.0)
    endpoint = _endpoint(url)
    async with httpx.AsyncClient(timeout=timeout) as client:
        measurements, observed_concurrency = await _execute_requests(
            client,
            endpoint=endpoint,
            requests=requests,
            concurrency=concurrency,
            api_key=api_key,
            provider_ms=None,
        )
    return _summarize(
        measurements,
        observed_concurrency=observed_concurrency,
        in_process=False,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", help="Gateway origin, /v1 URL, or full completions URL")
    parser.add_argument("--api-key", help="Team Bearer API key (required in live mode)")
    parser.add_argument("--concurrency", type=int, default=50)
    parser.add_argument("--requests", type=int, default=100)
    parser.add_argument(
        "--in-process",
        action="store_true",
        help="Benchmark the local ASGI app with deterministic mock providers",
    )
    args = parser.parse_args()

    in_process = args.in_process or args.url is None
    if args.url is not None and args.in_process:
        parser.error("--url and --in-process cannot be used together")
    if not in_process and not args.api_key:
        parser.error("--api-key is required when --url is provided")

    if args.url is not None:
        args.url = _endpoint(args.url)
    summary = asyncio.run(
        run_load_benchmark(
            url=args.url,
            api_key=args.api_key,
            concurrency=args.concurrency,
            requests=args.requests,
            in_process=in_process,
        )
    )
    _print_summary(summary)
    if in_process:
        overhead_p95 = float(summary["gateway_overhead_p95_ms"])
        if overhead_p95 >= OVERHEAD_LIMIT_MS:
            raise SystemExit(
                f"Gateway overhead p95 {overhead_p95:.2f} ms "
                f"is not below {OVERHEAD_LIMIT_MS:.0f} ms"
            )
    if float(summary["success_rate"]) < 1.0:
        raise SystemExit("One or more load-test requests failed")


if __name__ == "__main__":
    main()
