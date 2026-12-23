from typing import Any

import httpx
import pytest
from openai import APIStatusError

from gateway.routing import ProviderRouter


class MemoryRedis:
    def __init__(self) -> None:
        self.values: dict[str, int | str] = {}

    async def exists(self, key: str) -> bool:
        return key in self.values

    async def incr(self, key: str) -> int:
        self.values[key] = int(self.values.get(key, 0)) + 1
        return int(self.values[key])

    async def expire(self, key: str, seconds: int) -> None:
        return None

    async def set(self, key: str, value: str, ex: int) -> None:
        self.values[key] = value

    async def delete(self, *keys: str) -> None:
        for key in keys:
            self.values.pop(key, None)


class FakeProvider:
    def __init__(
        self,
        name: str,
        *,
        default_model: str,
        supported_models: set[str] | None = None,
        failure: Exception | None = None,
        failures: list[Exception] | None = None,
        fastest_model: str | None = None,
        best_quality_model: str | None = None,
    ) -> None:
        self.name = name
        self.default_model = default_model
        self.supported_models = supported_models or set()
        self.failure = failure
        self.failures = list(failures or [])
        self.fastest_model = fastest_model
        self.best_quality_model = best_quality_model
        self.available = True
        self.calls: list[str] = []

    def supports(self, model: str) -> bool:
        return model in self.supported_models

    async def create_chat_completion(
        self, payload: dict[str, Any], model: str
    ) -> dict[str, str]:
        self.calls.append(model)
        if self.failures:
            raise self.failures.pop(0)
        if self.failure is not None:
            raise self.failure
        return {"provider": self.name, "model": model}


def provider_error(status_code: int) -> APIStatusError:
    response = httpx.Response(
        status_code,
        request=httpx.Request("POST", "https://provider.test/v1/chat/completions"),
    )
    return APIStatusError("provider error", response=response, body=None)


@pytest.mark.asyncio
async def test_unknown_model_uses_policy_default_model() -> None:
    groq = FakeProvider(
        "groq",
        default_model="groq-quality",
        fastest_model="groq-fast",
        best_quality_model="groq-quality",
    )
    gemini = FakeProvider("gemini", default_model="gemini-3.5-flash-lite")
    router = ProviderRouter(
        MemoryRedis(), [groq, gemini], retry_attempts=1, backoff_seconds=0
    )

    result = await router.complete(
        {"model": "unregistered-model", "messages": []}, policy="fastest"
    )

    assert result.provider == "groq"
    assert result.model == "groq-fast"
    assert groq.calls == ["groq-fast"]


@pytest.mark.asyncio
async def test_quality_policy_uses_quality_model() -> None:
    groq = FakeProvider(
        "groq",
        default_model="groq-quality",
        fastest_model="groq-fast",
        best_quality_model="groq-quality",
    )
    gemini = FakeProvider("gemini", default_model="gemini-3.5-flash-lite")
    router = ProviderRouter(
        MemoryRedis(), [groq, gemini], retry_attempts=1, backoff_seconds=0
    )

    result = await router.complete(
        {"model": "auto", "messages": []}, policy="best_quality"
    )

    assert result.provider == "groq"
    assert result.model == "groq-quality"


@pytest.mark.asyncio
async def test_cheapest_policy_prefers_gemini() -> None:
    groq = FakeProvider("groq", default_model="groq-default")
    gemini = FakeProvider("gemini", default_model="gemini-3.5-flash-lite")
    router = ProviderRouter(
        MemoryRedis(), [groq, gemini], retry_attempts=1, backoff_seconds=0
    )

    result = await router.complete(
        {"model": "auto", "messages": []}, policy="cheapest"
    )

    assert result.provider == "gemini"
    assert result.model == "gemini-3.5-flash-lite"


@pytest.mark.asyncio
async def test_rate_limit_falls_back_to_next_provider() -> None:
    groq = FakeProvider(
        "groq", default_model="groq-default", failure=provider_error(429)
    )
    gemini = FakeProvider("gemini", default_model="gemini-3.5-flash-lite")
    redis = MemoryRedis()
    router = ProviderRouter(
        redis, [groq, gemini], retry_attempts=1, backoff_seconds=0
    )

    result = await router.complete(
        {"model": "auto", "messages": []}, policy="fastest"
    )

    assert result.provider == "gemini"
    assert redis.values["tomato:circuit:groq:failures"] == 1


@pytest.mark.asyncio
async def test_server_errors_and_timeouts_retry_with_exponential_backoff(
    monkeypatch: Any,
) -> None:
    delays: list[float] = []

    async def record_delay(delay: float) -> None:
        delays.append(delay)

    monkeypatch.setattr("gateway.routing.asyncio.sleep", record_delay)
    groq = FakeProvider(
        "groq",
        default_model="groq-default",
        failures=[provider_error(503), TimeoutError(), provider_error(429)],
    )
    gemini = FakeProvider("gemini", default_model="gemini-3.5-flash-lite")
    router = ProviderRouter(
        MemoryRedis(),
        [groq, gemini],
        retry_attempts=3,
        backoff_seconds=0.1,
    )

    result = await router.complete(
        {"model": "auto", "messages": []}, policy="fastest"
    )

    assert result.provider == "gemini"
    assert groq.calls == ["groq-default"] * 3
    assert delays == [0.1, 0.2]


@pytest.mark.asyncio
async def test_forced_provider_failure_falls_back_without_breaker_penalty() -> None:
    groq = FakeProvider("groq", default_model="groq-default")
    gemini = FakeProvider("gemini", default_model="gemini-3.5-flash-lite")
    redis = MemoryRedis()
    router = ProviderRouter(
        redis, [groq, gemini], retry_attempts=1, backoff_seconds=0
    )

    result = await router.complete(
        {"model": "auto", "messages": []},
        policy="fastest",
        forced_provider="groq",
    )

    assert result.provider == "gemini"
    assert groq.calls == []
    assert not redis.values
