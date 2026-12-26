import asyncio
from typing import Any

import httpx
import pytest
from openai import APIStatusError

from gateway.routing import ProviderRouter, RECORD_FAILURE_SCRIPT, RedisCircuitBreaker


class MemoryRedis:
    def __init__(self) -> None:
        self.values: dict[str, int | str] = {}
        self.ttls: dict[str, int] = {}
        self.eval_lock = asyncio.Lock()

    async def exists(self, key: str) -> bool:
        return key in self.values

    async def eval(self, script: str, key_count: int, *args: Any) -> int:
        if script != RECORD_FAILURE_SCRIPT:
            raise AssertionError("Unexpected Redis script")
        failures_key, open_key = str(args[0]), str(args[1])
        threshold, window_seconds, reset_seconds = map(int, args[2:5])
        async with self.eval_lock:
            count = int(self.values.get(failures_key, 0)) + 1
            self.values[failures_key] = count
            if count == 1:
                self.ttls[failures_key] = window_seconds
            if count >= threshold:
                self.values[open_key] = "1"
                self.ttls[open_key] = reset_seconds
            return count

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
            self.ttls.pop(key, None)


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


class FakeStreamProvider(FakeProvider):
    async def create_chat_completion(
        self, payload: dict[str, Any], model: str
    ) -> Any:
        self.calls.append(model)

        async def chunks():
            yield {
                "id": "chatcmpl-test",
                "choices": [{"delta": {"content": "ok"}}],
            }

        return chunks()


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
async def test_forced_provider_failure_falls_back_and_records_breaker_failure() -> None:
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
    assert result.fallback_used is True
    assert groq.calls == []
    assert redis.values["tomato:circuit:groq:failures"] == 1
    assert "tomato:circuit:groq:open" not in redis.values


@pytest.mark.asyncio
async def test_chaos_failures_open_circuit_skip_until_expiry_then_recover() -> None:
    redis = MemoryRedis()
    gemini = FakeProvider("gemini", default_model="gemini-default")
    groq = FakeProvider("groq", default_model="groq-default")
    router = ProviderRouter(
        redis,
        [groq, gemini],
        retry_attempts=1,
        backoff_seconds=0,
        circuit_threshold=3,
        circuit_reset_seconds=30,
    )
    payload = {"model": "auto", "messages": []}
    failures_key = "tomato:circuit:gemini:failures"
    open_key = "tomato:circuit:gemini:open"

    for _ in range(3):
        result = await router.complete(
            payload, policy="cheapest", forced_provider="gemini"
        )
        assert result.provider == "groq"
        assert result.fallback_used is True

    assert redis.values[failures_key] == 3
    assert redis.values[open_key] == "1"
    assert redis.ttls[open_key] == 30

    forced_while_open = await router.complete(
        payload, policy="cheapest", forced_provider="gemini"
    )
    assert forced_while_open.provider == "groq"
    assert redis.values[failures_key] == 3

    while_open = await router.complete(payload, policy="cheapest")
    assert while_open.provider == "groq"
    assert while_open.fallback_used is True
    assert gemini.calls == []

    redis.values.pop(open_key)
    redis.ttls.pop(open_key)
    recovered = await router.complete(payload, policy="cheapest")

    assert recovered.provider == "gemini"
    assert recovered.fallback_used is False
    assert gemini.calls == ["gemini-default"]
    assert failures_key not in redis.values
    assert open_key not in redis.values


@pytest.mark.asyncio
async def test_stream_chaos_failure_records_circuit_and_falls_back() -> None:
    redis = MemoryRedis()
    gemini = FakeStreamProvider("gemini", default_model="gemini-default")
    groq = FakeStreamProvider("groq", default_model="groq-default")
    router = ProviderRouter(
        redis,
        [groq, gemini],
        retry_attempts=1,
        backoff_seconds=0,
        circuit_threshold=1,
    )

    result = await router.stream(
        {"model": "auto", "messages": [], "stream": True},
        policy="cheapest",
        forced_provider="gemini",
    )
    chunks = [chunk async for chunk in result.chunks]

    assert result.provider == "groq"
    assert result.fallback_used is True
    assert chunks[0]["choices"][0]["delta"]["content"] == "ok"
    assert gemini.calls == []
    assert redis.values["tomato:circuit:gemini:failures"] == 1
    assert redis.values["tomato:circuit:gemini:open"] == "1"


@pytest.mark.asyncio
async def test_concurrent_failures_open_breaker_atomically_and_preserve_ttl() -> None:
    class ConcurrentFailureProvider(FakeProvider):
        async def create_chat_completion(
            self, payload: dict[str, Any], model: str
        ) -> dict[str, str]:
            self.calls.append(model)
            await asyncio.sleep(0)
            raise provider_error(503)

    redis = MemoryRedis()
    router = ProviderRouter(
        redis,
        [
            ConcurrentFailureProvider("groq", default_model="groq-default"),
            FakeProvider("gemini", default_model="gemini-default"),
        ],
        retry_attempts=1,
        backoff_seconds=0,
        circuit_threshold=3,
        circuit_reset_seconds=17,
    )
    failures_key = "tomato:circuit:groq:failures"
    open_key = "tomato:circuit:groq:open"
    await router.breaker.record_failure("groq")
    redis.ttls[failures_key] = 41

    results = await asyncio.gather(
        *(
            router.complete(
                {"model": "auto", "messages": []}, policy="fastest"
            )
            for _ in range(8)
        )
    )

    assert all(result.provider == "gemini" for result in results)
    assert redis.values[failures_key] == 9
    assert redis.ttls[failures_key] == 41
    assert redis.values[open_key] == "1"
    assert redis.ttls[open_key] == 17


@pytest.mark.asyncio
async def test_success_clears_failure_and_open_circuit_keys() -> None:
    redis = MemoryRedis()
    breaker = RedisCircuitBreaker(
        redis,
        threshold=2,
        reset_seconds=17,
    )
    await breaker.record_failure("groq")
    await breaker.record_failure("groq")

    await breaker.record_success("groq")

    assert "tomato:circuit:groq:failures" not in redis.values
    assert "tomato:circuit:groq:open" not in redis.values
    assert "tomato:circuit:groq:failures" not in redis.ttls
    assert "tomato:circuit:groq:open" not in redis.ttls
