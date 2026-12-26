import json
import uuid
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any

import pytest
from fastapi import Request
from fastapi.testclient import TestClient

from gateway.api_dependencies import get_team
from gateway.db.session import get_db_session
from gateway.limits import AuthenticatedTeam, BudgetReservation
from gateway.main import (
    app,
    enforce_chat_limits,
    get_ab_variant,
    get_embedder,
    get_redis,
    get_router,
)
from gateway.routing import ProviderRouter, RoutedCompletion, RoutedStream


class FakeSession:
    def __init__(self) -> None:
        self.rows: list[Any] = []

    async def execute(self, statement: Any) -> Any:
        return type("FakeResult", (), {"all": lambda _self: self.rows})()

    async def commit(self) -> None:
        return None

    async def __aenter__(self) -> "FakeSession":
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None


class FakeRedis:
    def __init__(self) -> None:
        self.events: list[dict[str, str]] = []

    async def xadd(self, *args: Any, **kwargs: Any) -> str:
        self.events.append(args[1])
        return "1-0"

    async def eval(self, *args: Any) -> list[Any]:
        return [Decimal("0.0001"), 3]

    async def exists(self, key: str) -> bool:
        return False

    async def delete(self, *keys: str) -> None:
        return None


class RoutingProvider:
    def __init__(self, name: str) -> None:
        self.name = name
        self.default_model = f"{name}-model"
        self.calls: list[str] = []

    def supports(self, model: str) -> bool:
        return False

    async def create_chat_completion(
        self, payload: dict[str, Any], model: str
    ) -> dict[str, Any]:
        self.calls.append(model)
        return {"provider": self.name}


class FakeRouter:
    def __init__(self) -> None:
        self.preferred_providers: list[str | None] = []

    async def complete(
        self,
        payload: dict[str, Any],
        *,
        policy: str,
        forced_provider: str | None,
        preferred_provider: str | None = None,
    ) -> RoutedCompletion:
        self.preferred_providers.append(preferred_provider)
        provider = preferred_provider or "groq"
        model = f"{provider}-test-model"
        return RoutedCompletion(
            provider,
            model,
            {
                "id": "ab-test",
                "object": "chat.completion",
                "usage": {
                    "prompt_tokens": 2,
                    "completion_tokens": 1,
                    "total_tokens": 3,
                },
                "choices": [
                    {"message": {"role": "assistant", "content": "ok"}}
                ],
            },
        )

    async def stream(
        self,
        payload: dict[str, Any],
        *,
        policy: str,
        forced_provider: str | None,
        preferred_provider: str | None = None,
    ) -> RoutedStream:
        self.preferred_providers.append(preferred_provider)
        provider = preferred_provider or "groq"

        async def chunks():
            yield {
                "id": "ab-test",
                "choices": [{"delta": {"content": "ok"}}],
            }
            yield {
                "id": "ab-test",
                "choices": [],
                "usage": {
                    "prompt_tokens": 2,
                    "completion_tokens": 1,
                    "total_tokens": 3,
                },
            }

        return RoutedStream(provider, f"{provider}-test-model", chunks())


class FakeEmbedder:
    async def embed(self, text: str) -> list[float]:
        raise AssertionError("A/B test request should bypass the semantic cache")


@pytest.fixture
def api_client(monkeypatch: pytest.MonkeyPatch):
    @asynccontextmanager
    async def no_lifespan(application: Any):
        yield

    monkeypatch.setattr(app.router, "lifespan_context", no_lifespan)
    team = type(
        "Team",
        (),
        {
            "id": uuid.uuid4(),
            "default_policy": "cheapest",
            "rpm": None,
            "budget_inr": None,
            "token_budget": None,
            "spent_inr": Decimal("0"),
            "spent_tokens": 0,
            "blocked_topics": [],
        },
    )()
    api_key = type("ApiKey", (), {"id": uuid.uuid4(), "rpm": None})()
    session = FakeSession()
    redis = FakeRedis()
    router = FakeRouter()

    async def no_limits(request: Request):
        request.state.budget_reservation = BudgetReservation(
            "test-reservation", Decimal("0"), 0
        )
        yield

    app.dependency_overrides[get_team] = lambda: AuthenticatedTeam(team, api_key)
    app.dependency_overrides[get_router] = lambda: router
    app.dependency_overrides[get_db_session] = lambda: session
    app.dependency_overrides[get_redis] = lambda: redis
    app.dependency_overrides[get_embedder] = lambda: FakeEmbedder()
    app.dependency_overrides[enforce_chat_limits] = no_limits
    app.state.redis = redis
    app.state.session_factory = lambda: session
    try:
        with TestClient(app) as client:
            yield client, session, router
    finally:
        app.dependency_overrides.clear()


@pytest.mark.parametrize(
    ("header", "provider", "variant"),
    [
        ("A", "groq", "A"),
        ("B", "gemini", "B"),
    ],
)
def test_chat_completion_routes_and_marks_ab_variant(
    api_client: Any, header: str, provider: str, variant: str
) -> None:
    client, _session, router = api_client

    response = client.post(
        "/v1/chat/completions",
        headers={
            "Authorization": "Bearer test-key",
            "X-Tomato-AB-Variant": header,
        },
        json={
            "model": "auto",
            "messages": [{"role": "user", "content": "hello"}],
        },
    )

    assert response.status_code == 200, response.text
    assert response.headers["X-Tomato-AB-Variant"] == variant
    assert response.headers["X-Tomato-Provider"] == provider
    assert router.preferred_providers == [provider]


def test_ab_split_bounds_and_variant_override() -> None:
    assert get_ab_variant("0", None) == "A"
    assert get_ab_variant("100", None) == "B"
    assert get_ab_variant("0", "B") == "B"


@pytest.mark.asyncio
@pytest.mark.parametrize(("variant", "provider_name"), [("A", "groq"), ("B", "gemini")])
async def test_provider_router_honors_ab_provider_preference(
    variant: str, provider_name: str
) -> None:
    groq = RoutingProvider("groq")
    gemini = RoutingProvider("gemini")
    router = ProviderRouter(
        FakeRedis(), [groq, gemini], retry_attempts=1, backoff_seconds=0
    )

    result = await router.complete(
        {"model": "auto", "messages": []},
        policy="cheapest",
        preferred_provider=provider_name,
    )

    assert result.provider == provider_name
    assert (groq.calls if variant == "A" else gemini.calls) == [
        f"{provider_name}-model"
    ]
    assert (gemini.calls if variant == "A" else groq.calls) == []


def test_ab_split_assigns_variant_by_percentage(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("gateway.main.secrets.randbelow", lambda _limit: 24)
    assert get_ab_variant("25", None) == "B"
    monkeypatch.setattr("gateway.main.secrets.randbelow", lambda _limit: 25)
    assert get_ab_variant("25", None) == "A"


@pytest.mark.parametrize(
    ("split", "random_value", "variant", "provider"),
    [("0", 0, "A", "groq"), ("100", 99, "B", "gemini")],
)
def test_ab_split_header_selects_provider_and_response_variant(
    api_client: Any,
    monkeypatch: pytest.MonkeyPatch,
    split: str,
    random_value: int,
    variant: str,
    provider: str,
) -> None:
    monkeypatch.setattr(
        "gateway.main.secrets.randbelow", lambda _limit: random_value
    )
    client, _session, router = api_client

    response = client.post(
        "/v1/chat/completions",
        headers={
            "Authorization": "Bearer test-key",
            "X-Tomato-AB-Split": split,
        },
        json={
            "model": "auto",
            "messages": [{"role": "user", "content": "hello"}],
        },
    )

    assert response.status_code == 200
    assert response.headers["X-Tomato-AB-Variant"] == variant
    assert response.headers["X-Tomato-Provider"] == provider
    assert router.preferred_providers == [provider]


def test_streaming_chat_completion_uses_ab_variant(api_client: Any) -> None:
    client, _session, router = api_client

    response = client.post(
        "/v1/chat/completions",
        headers={
            "Authorization": "Bearer test-key",
            "X-Tomato-AB-Variant": "B",
        },
        json={
            "model": "auto",
            "stream": True,
            "messages": [{"role": "user", "content": "hello"}],
        },
    )

    assert response.status_code == 200
    assert response.headers["X-Tomato-AB-Variant"] == "B"
    assert response.headers["X-Tomato-Provider"] == "gemini"
    assert "data: [DONE]" in response.text
    assert router.preferred_providers == ["gemini"]


def test_ab_metrics_are_team_scoped_and_aggregate_variants(api_client: Any) -> None:
    client, session, _router = api_client
    session.rows = [
        ("A", 2, 20.0, 40.0, 1, Decimal("0.01"), Decimal("0.02")),
        ("B", 1, 10.0, 10.0, 0, Decimal("0.03"), Decimal("0.03")),
    ]

    response = client.get(
        "/api/metrics/ab",
        headers={"Authorization": "Bearer test-key"},
    )

    assert response.status_code == 200, response.text
    metrics = response.json()["variants"]
    assert metrics["A"] == {
        "requests": 2,
        "p50_latency_ms": 20.0,
        "p95_latency_ms": 40.0,
        "error_rate": 0.5,
        "avg_cost_inr": "0.01",
        "total_cost_inr": "0.02",
    }
    assert metrics["B"] == {
        "requests": 1,
        "p50_latency_ms": 10.0,
        "p95_latency_ms": 10.0,
        "error_rate": 0.0,
        "avg_cost_inr": "0.03",
        "total_cost_inr": "0.03",
    }


def test_chat_completion_trace_records_ab_variant(api_client: Any) -> None:
    client, _session, _router = api_client
    response = client.post(
        "/v1/chat/completions",
        headers={
            "Authorization": "Bearer test-key",
            "X-Tomato-AB-Variant": "B",
        },
        json={
            "model": "auto",
            "messages": [{"role": "user", "content": "hello"}],
        },
    )

    assert response.status_code == 200
    redis = app.state.redis
    assert json.loads(redis.events[-1]["request"])["ab_variant"] == "B"

