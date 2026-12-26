import asyncio
import logging
import os
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from typing import Any

from openai import APIConnectionError, APIStatusError, APITimeoutError
from redis.exceptions import RedisError

from .providers import GeminiProvider, GroqProvider, OpenAICompatibleProvider

logger = logging.getLogger(__name__)

POLICY_ORDER: dict[str, tuple[str, str]] = {
    "cheapest": ("gemini", "groq"),
    "fastest": ("groq", "gemini"),
    "best_quality": ("groq", "gemini"),
}

RECORD_FAILURE_SCRIPT = """
local count = redis.call('INCR', KEYS[1])
if count == 1 then
    redis.call('EXPIRE', KEYS[1], tonumber(ARGV[2]))
end
if count >= tonumber(ARGV[1]) then
    redis.call('SET', KEYS[2], '1', 'EX', tonumber(ARGV[3]))
end
return count
"""


class ProvidersUnavailable(Exception):
    pass


class UpstreamProviderError(Exception):
    pass


class ForcedProviderFailure(Exception):
    pass


@dataclass
class RoutedCompletion:
    provider: str
    model: str
    response: Any
    fallback_used: bool = False


@dataclass
class RoutedStream:
    provider: str
    model: str
    chunks: AsyncIterator[Any]
    fallback_used: bool = False


class RedisCircuitBreaker:
    def __init__(
        self,
        redis: Any,
        *,
        threshold: int = 3,
        window_seconds: int = 30,
        reset_seconds: int = 30,
    ) -> None:
        self.redis = redis
        self.threshold = threshold
        self.window_seconds = window_seconds
        self.reset_seconds = reset_seconds

    async def is_open(self, provider: str) -> bool:
        try:
            return bool(await self.redis.exists(f"tomato:circuit:{provider}:open"))
        except RedisError:
            logger.warning("Redis circuit breaker unavailable while checking %s", provider)
            return False

    async def record_failure(self, provider: str) -> None:
        failures_key = f"tomato:circuit:{provider}:failures"
        open_key = f"tomato:circuit:{provider}:open"
        try:
            await self.redis.eval(
                RECORD_FAILURE_SCRIPT,
                2,
                failures_key,
                open_key,
                self.threshold,
                self.window_seconds,
                self.reset_seconds,
            )
        except RedisError:
            logger.warning("Redis circuit breaker unavailable while recording %s failure", provider)

    async def record_success(self, provider: str) -> None:
        try:
            await self.redis.delete(
                f"tomato:circuit:{provider}:failures",
                f"tomato:circuit:{provider}:open",
            )
        except RedisError:
            logger.warning("Redis circuit breaker unavailable while recording %s success", provider)


def _is_retryable(error: Exception) -> bool:
    if isinstance(
        error,
        (APIConnectionError, APITimeoutError, TimeoutError, asyncio.TimeoutError),
    ):
        return True
    return isinstance(error, APIStatusError) and (
        error.status_code == 429 or error.status_code >= 500
    )


def _policy_order(policy: str) -> tuple[str, str]:
    return POLICY_ORDER.get(policy, POLICY_ORDER["cheapest"])


def _provider_model(
    provider: OpenAICompatibleProvider, requested_model: str, policy: str
) -> str:
    if provider.supports(requested_model):
        return requested_model
    policy_model = getattr(provider, f"{policy}_model", None)
    return policy_model or provider.default_model


class ProviderRouter:
    def __init__(
        self,
        redis: Any,
        providers: Sequence[OpenAICompatibleProvider] | None = None,
        *,
        retry_attempts: int | None = None,
        backoff_seconds: float | None = None,
        circuit_threshold: int | None = None,
        circuit_reset_seconds: int | None = None,
    ) -> None:
        self.providers = list(
            providers if providers is not None else [GroqProvider(), GeminiProvider()]
        )
        self.providers_by_name = {provider.name: provider for provider in self.providers}
        self.retry_attempts = retry_attempts or int(
            os.getenv("PROVIDER_RETRY_ATTEMPTS", "2")
        )
        self.backoff_seconds = (
            float(os.getenv("PROVIDER_BACKOFF_SECONDS", "0.25"))
            if backoff_seconds is None
            else backoff_seconds
        )
        self.breaker = RedisCircuitBreaker(
            redis,
            threshold=circuit_threshold
            or int(os.getenv("CIRCUIT_BREAKER_THRESHOLD", "3")),
            reset_seconds=circuit_reset_seconds
            or int(os.getenv("CIRCUIT_BREAKER_RESET_SECONDS", "30")),
        )

    def _ordered_providers(
        self,
        model: str,
        policy: str,
        forced_provider: str | None,
        preferred_provider: str | None = None,
    ) -> list[tuple[OpenAICompatibleProvider, str]]:
        requested = model
        preferred_name: str | None = None
        if "/" in model:
            prefix, candidate_model = model.split("/", 1)
            if prefix in self.providers_by_name and candidate_model:
                preferred_name = prefix
                requested = candidate_model

        model_provider = next(
            (
                provider.name
                for provider in self.providers
                if provider.supports(requested)
            ),
            None,
        )
        names = list(_policy_order(policy))
        if preferred_name:
            names.remove(preferred_name)
            names.insert(0, preferred_name)
        elif model_provider:
            names.remove(model_provider)
            names.insert(0, model_provider)
        if preferred_provider in names:
            names.remove(preferred_provider)
            names.insert(0, preferred_provider)
        if forced_provider in names:
            names.remove(forced_provider)
            names.insert(0, forced_provider)

        ordered: list[tuple[OpenAICompatibleProvider, str]] = []
        for name in names:
            provider = self.providers_by_name.get(name)
            if provider is None:
                continue
            provider_model = (
                requested
                if name == preferred_name and preferred_name is not None
                else _provider_model(provider, requested, policy)
            )
            ordered.append((provider, provider_model))
        return ordered

    async def _is_circuit_open(self, provider: str) -> bool:
        return await self.breaker.is_open(provider)

    async def complete(
        self,
        payload: dict[str, Any],
        *,
        policy: str,
        forced_provider: str | None = None,
        preferred_provider: str | None = None,
    ) -> RoutedCompletion:
        requested_model = str(payload.get("model", "auto"))
        last_error: Exception | None = None
        candidates = self._ordered_providers(
            requested_model, policy, forced_provider, preferred_provider
        )
        for provider_index, (provider, model) in enumerate(candidates):
            forced = provider.name == forced_provider
            if not getattr(provider, "available", True) and not forced:
                continue
            if await self._is_circuit_open(provider.name):
                continue
            if forced:
                await self.breaker.record_failure(provider.name)
                last_error = ForcedProviderFailure(provider.name)
                continue
            for attempt in range(self.retry_attempts):
                try:
                    response = await provider.create_chat_completion(payload, model)
                except (
                    APIConnectionError,
                    APITimeoutError,
                    APIStatusError,
                    TimeoutError,
                ) as error:
                    if _is_retryable(error):
                        last_error = error
                        await self.breaker.record_failure(provider.name)
                        if attempt + 1 < self.retry_attempts:
                            await asyncio.sleep(self.backoff_seconds * (2**attempt))
                        continue
                    raise UpstreamProviderError(
                        f"Provider {provider.name} rejected the request"
                    ) from error
                await self.breaker.record_success(provider.name)
                return RoutedCompletion(
                    provider.name, model, response, fallback_used=provider_index > 0
                )
        if last_error is None:
            raise ProvidersUnavailable("No model providers are currently available")
        raise ProvidersUnavailable("All available model providers failed") from last_error

    async def stream(
        self,
        payload: dict[str, Any],
        *,
        policy: str,
        forced_provider: str | None = None,
        preferred_provider: str | None = None,
    ) -> RoutedStream:
        requested_model = str(payload.get("model", "auto"))
        last_error: Exception | None = None
        candidates = self._ordered_providers(
            requested_model, policy, forced_provider, preferred_provider
        )
        for provider_index, (provider, model) in enumerate(candidates):
            forced = provider.name == forced_provider
            if not getattr(provider, "available", True) and not forced:
                continue
            if await self._is_circuit_open(provider.name):
                continue
            if forced:
                await self.breaker.record_failure(provider.name)
                last_error = ForcedProviderFailure(provider.name)
                continue
            for attempt in range(self.retry_attempts):
                stream: Any = None
                try:
                    stream = await provider.create_chat_completion(payload, model)
                    iterator = stream.__aiter__()
                    first_chunk = await iterator.__anext__()
                except StopAsyncIteration:
                    first_chunk = None
                    iterator = None
                except (
                    APIConnectionError,
                    APITimeoutError,
                    APIStatusError,
                    TimeoutError,
                ) as error:
                    if _is_retryable(error):
                        last_error = error
                        await self.breaker.record_failure(provider.name)
                        close = getattr(stream, "close", None)
                        if close is not None:
                            await close()
                        if attempt + 1 < self.retry_attempts:
                            await asyncio.sleep(self.backoff_seconds * (2**attempt))
                        continue
                    raise UpstreamProviderError(
                        f"Provider {provider.name} rejected the request"
                    ) from error

                async def tracked_chunks(
                    current_provider: str = provider.name,
                    initial_chunk: Any = first_chunk,
                    source: Any = iterator,
                ) -> AsyncIterator[Any]:
                    try:
                        if initial_chunk is not None:
                            yield initial_chunk
                        if source is not None:
                            async for chunk in source:
                                yield chunk
                    except (
                        APIConnectionError,
                        APITimeoutError,
                        APIStatusError,
                        TimeoutError,
                    ) as error:
                        if _is_retryable(error):
                            await self.breaker.record_failure(current_provider)
                            logger.warning(
                                "Provider %s failed after streaming began; fallback is not safe",
                                current_provider,
                            )
                            yield {
                                "error": {
                                    "message": "The selected provider failed during streaming",
                                    "type": "upstream_error",
                                    "code": "provider_stream_error",
                                }
                            }
                            return
                        raise
                    else:
                        await self.breaker.record_success(current_provider)

                return RoutedStream(
                    provider.name,
                    model,
                    tracked_chunks(),
                    fallback_used=provider_index > 0,
                )
        if last_error is None:
            raise ProvidersUnavailable("No model providers are currently available")
        raise ProvidersUnavailable("All available model providers failed") from last_error

    async def close(self) -> None:
        for provider in self.providers:
            await provider.close()
