import json
import uuid
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any

import pytest
from fastapi import Request
from fastapi.testclient import TestClient

from gateway.cache import EMBEDDING_DIMENSIONS
from gateway.db.models import ApiKey, EvalRun, Prompt, SemanticCache, Team
from gateway.db.session import get_db_session
from gateway.limits import AuthenticatedTeam
from gateway.main import app, get_embedder, get_redis, get_router, get_team
from gateway.routing import RoutedCompletion, RoutedStream


@pytest.fixture(autouse=True)
def isolate_lifespan(monkeypatch: Any) -> None:
    @asynccontextmanager
    async def no_external_services(application: Any):
        yield

    monkeypatch.setattr(app.router, "lifespan_context", no_external_services)


class StubRouter:
    def __init__(self) -> None:
        self.forced_provider: str | None = None
        self.payloads: list[dict[str, Any]] = []
        self.stream_payloads: list[dict[str, Any]] = []
        self.response_content: str | None = None
        self.stream_usage: dict[str, int] | None = {
            "prompt_tokens": 2,
            "completion_tokens": 3,
            "total_tokens": 5,
        }

    async def complete(
        self, payload: dict[str, Any], *, policy: str, forced_provider: str | None
    ) -> Any:
        self.forced_provider = forced_provider
        self.payloads.append(payload)
        return type(
            "RoutedResponse",
            (),
            {
                "provider": "gemini",
                "model": "gemini-3.5-flash-lite",
                "fallback_used": False,
                "response": {
                    "id": "chatcmpl-test",
                    "object": "chat.completion",
                    "usage": {
                        "prompt_tokens": 2,
                        "completion_tokens": 3,
                        "total_tokens": 5,
                    },
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": self.response_content,
                                "tool_calls": [
                                    {
                                        "id": "call_lookup",
                                        "type": "function",
                                        "function": {
                                            "name": "lookup",
                                            "arguments": "{}",
                                        },
                                    }
                                ],
                            }
                        }
                    ],
                },
            },
        )()

    async def stream(
        self, payload: dict[str, Any], *, policy: str, forced_provider: str | None
    ) -> RoutedStream:
        self.stream_payloads.append(payload)

        async def chunks():
            yield {
                "id": "chatcmpl-test",
                "object": "chat.completion.chunk",
                "choices": [{"delta": {"content": "hello"}}],
            }
            if self.stream_usage is not None:
                yield {
                    "id": "chatcmpl-test",
                    "object": "chat.completion.chunk",
                    "choices": [],
                    "usage": self.stream_usage,
                }

        return RoutedStream("gemini", "gemini-3.5-flash-lite", chunks())


class FakeSession:
    def __init__(
        self,
        cached_response: str | None = None,
        auth_row: tuple[Any, Any] | None = None,
    ) -> None:
        self.entities: list[Any] = []
        self.cached_response = cached_response
        self.auth_row = auth_row
        self.statements: list[Any] = []
        self.scalar_values: list[Any] = []

    def begin(self) -> "FakeSession":
        return self

    async def __aenter__(self) -> "FakeSession":
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    def add(self, entity: Any) -> None:
        self.entities.append(entity)

    async def flush(self) -> None:
        for entity in self.entities:
            if isinstance(entity, Team) and entity.id is None:
                entity.id = uuid.uuid4()

    async def scalar(self, statement: Any) -> Any:
        self.statements.append(statement)
        if self.scalar_values:
            return self.scalar_values.pop(0)
        return self.cached_response

    async def execute(self, statement: Any) -> Any:
        self.statements.append(statement)
        return type(
            "FakeResult", (), {"one_or_none": lambda _self: self.auth_row}
        )()

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None


class FakeRedis:
    def __init__(self) -> None:
        self.counts: dict[str, int] = {}
        self.hashes: dict[str, dict[str, Any]] = {}
        self.events: list[tuple[str, dict[str, str]]] = []

    async def eval(self, script: str, key_count: int, *args: Any) -> Any:
        key = str(args[0])
        if "redis.call('INCR'" in script:
            limit = int(args[1])
            count = self.counts.get(key, 0) + 1
            self.counts[key] = count
            return [int(count <= limit), 60]
        if "local budget_inr" in script:
            usage = self.hashes.setdefault(key, {})
            usage.setdefault("spent_inr", Decimal(str(args[3])))
            usage.setdefault("spent_tokens", int(args[4]))
            usage["spent_inr"] = max(
                Decimal(str(usage["spent_inr"])), Decimal(str(args[3]))
            )
            usage["spent_tokens"] = max(
                int(usage["spent_tokens"]), int(args[4])
            )
            usage.setdefault("reserved_inr", Decimal("0"))
            usage.setdefault("reserved_tokens", 0)
            reservation_id = str(args[7])
            effective_inr = Decimal(str(usage["spent_inr"])) + Decimal(
                str(usage["reserved_inr"])
            )
            effective_tokens = int(usage["spent_tokens"]) + int(
                usage["reserved_tokens"]
            )
            budget = Decimal(str(args[1])) if args[1] else None
            token_budget = int(args[2]) if args[2] else None
            reservation_inr_field = f"reservation:{reservation_id}:inr"
            reservation_tokens_field = f"reservation:{reservation_id}:tokens"
            if reservation_inr_field in usage:
                return [1, "", str(effective_inr), str(effective_tokens)]
            if budget is not None and effective_inr >= budget:
                return [0, "inr", str(effective_inr), str(effective_tokens)]
            if budget is not None and effective_inr + Decimal(str(args[5])) > budget:
                return [0, "inr", str(effective_inr), str(effective_tokens)]
            if token_budget is not None and effective_tokens >= token_budget:
                return [0, "tokens", str(effective_inr), str(effective_tokens)]
            if (
                token_budget is not None
                and effective_tokens + int(args[6]) > token_budget
            ):
                return [0, "tokens", str(effective_inr), str(effective_tokens)]
            usage["reserved_inr"] = Decimal(str(usage["reserved_inr"])) + Decimal(
                str(args[5])
            )
            usage["reserved_tokens"] = int(usage["reserved_tokens"]) + int(args[6])
            usage[reservation_inr_field] = Decimal(str(args[5]))
            usage[reservation_tokens_field] = int(args[6])
            return [1, "", str(effective_inr), str(effective_tokens)]
        if "local reservation_id = ARGV[3]" in script:
            usage = self.hashes.setdefault(key, {})
            reservation_id = str(args[3])
            reserve_inr = Decimal(str(args[1]))
            reserve_tokens = int(args[2])
            if reservation_id:
                inr_field = f"reservation:{reservation_id}:inr"
                tokens_field = f"reservation:{reservation_id}:tokens"
                if inr_field not in usage:
                    return [0, 0]
                reserve_inr = Decimal(str(usage.pop(inr_field)))
                reserve_tokens = int(usage.pop(tokens_field))
            usage["reserved_inr"] = max(
                Decimal("0"),
                Decimal(str(usage.get("reserved_inr", 0))) - reserve_inr,
            )
            usage["reserved_tokens"] = max(
                0, int(usage.get("reserved_tokens", 0)) - reserve_tokens
            )
            return [str(usage["reserved_inr"]), usage["reserved_tokens"]]
        if "HINCRBYFLOAT" in script:
            usage = self.hashes.setdefault(key, {})
            input_tokens, output_tokens = int(args[1]), int(args[2])
            cost = Decimal(str(args[3]))
            usage.setdefault("spent_inr", Decimal(str(args[4])))
            usage.setdefault("spent_tokens", int(args[5]))
            reservation_id = str(args[8])
            reserve_inr = Decimal(str(args[6]))
            reserve_tokens = int(args[7])
            if reservation_id:
                inr_field = f"reservation:{reservation_id}:inr"
                tokens_field = f"reservation:{reservation_id}:tokens"
                reserve_inr = Decimal(str(usage.pop(inr_field, 0)))
                reserve_tokens = int(usage.pop(tokens_field, 0))
            usage["reserved_inr"] = max(
                Decimal("0"),
                Decimal(str(usage.get("reserved_inr", 0))) - reserve_inr,
            )
            usage["reserved_tokens"] = max(
                0, int(usage.get("reserved_tokens", 0)) - reserve_tokens
            )
            usage["input_tokens"] = int(usage.get("input_tokens", 0)) + input_tokens
            usage["output_tokens"] = int(usage.get("output_tokens", 0)) + output_tokens
            usage["total_tokens"] = int(usage.get("total_tokens", 0)) + input_tokens + output_tokens
            spent = Decimal(str(usage.get("spent_inr", 0))) + cost
            usage["spent_inr"] = spent
            usage["cost_inr"] = spent
            usage["spent_tokens"] = int(usage["spent_tokens"]) + input_tokens + output_tokens
            return [str(spent), str(usage["spent_tokens"])]
        raise AssertionError("Unexpected Redis script")

    async def incr(self, key: str) -> int:
        self.counts[key] = self.counts.get(key, 0) + 1
        return self.counts[key]

    async def xadd(
        self, stream: str, fields: dict[str, str], **kwargs: Any
    ) -> str:
        self.events.append((stream, fields))
        return f"{len(self.events)}-0"


class FakeEmbedder:
    def __init__(self) -> None:
        self.inputs: list[str] = []

    async def embed(self, text: str) -> list[float]:
        self.inputs.append(text)
        return [1.0] + [0.0] * (EMBEDDING_DIMENSIONS - 1)


def override_chat_dependencies(
    *,
    router: Any | None = None,
    session: FakeSession | None = None,
    redis: FakeRedis | None = None,
    rpm: int | None = None,
    budget_inr: Decimal | None = None,
    blocked_topics: list[str] | None = None,
    spent_inr: Decimal = Decimal("0"),
) -> tuple[FakeSession, FakeRedis, StubRouter]:
    fake_session = session or FakeSession()
    fake_redis = redis or FakeRedis()
    fake_router = router or StubRouter()
    team = type(
        "TeamContext",
        (),
        {
            "id": uuid.uuid4(),
            "default_policy": "cheapest",
            "rpm": None,
            "budget_inr": budget_inr,
            "token_budget": None,
            "spent_inr": spent_inr,
            "spent_tokens": 0,
            "blocked_topics": blocked_topics or [],
        },
    )()
    fake_session.team_id = team.id
    api_key = type("ApiKeyContext", (), {"id": uuid.uuid4(), "rpm": rpm})()
    app.dependency_overrides[get_team] = lambda: AuthenticatedTeam(team, api_key)
    app.dependency_overrides[get_router] = lambda: fake_router
    app.dependency_overrides[get_db_session] = lambda: fake_session
    app.dependency_overrides[get_redis] = lambda: fake_redis
    app.dependency_overrides[get_embedder] = lambda: FakeEmbedder()
    app.state.redis = fake_redis
    app.state.session_factory = lambda: fake_session
    return fake_session, fake_redis, fake_router

def test_eval_provider_endpoint_is_gated(monkeypatch: Any) -> None:
    monkeypatch.setenv("ENABLE_EVAL_HOOKS", "false")
    with TestClient(app) as client:
        response = client.get("/api/eval/providers")
    assert response.status_code == 404


def test_eval_provider_endpoint_lists_adapters(monkeypatch: Any) -> None:
    monkeypatch.setenv("ENABLE_EVAL_HOOKS", "true")
    with TestClient(app) as client:
        response = client.get("/api/eval/providers")
    assert response.status_code == 200
    assert response.json() == {"providers": ["groq", "gemini"]}


def test_eval_team_returns_key_and_stores_optional_policy_data(
    monkeypatch: Any,
) -> None:
    monkeypatch.setenv("ENABLE_EVAL_HOOKS", "true")
    session = FakeSession()
    app.dependency_overrides[get_db_session] = lambda: session
    try:
        with TestClient(app) as client:
            response = client.post(
                "/api/eval/team",
                json={
                    "rpm": 60,
                    "budget_inr": 250,
                    "token_budget": 10000,
                    "blocked_topics": ["medical advice"],
                    "default_policy": "best_quality",
                },
            )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert set(response.json()) == {"api_key"}
    team = next(entity for entity in session.entities if isinstance(entity, Team))
    api_key = next(entity for entity in session.entities if isinstance(entity, ApiKey))
    assert team.rpm == 60
    assert team.budget_inr == 250
    assert team.token_budget == 10000
    assert team.blocked_topics == ["medical advice"]
    assert team.default_policy == "best_quality"
    assert len(api_key.key_hash) == 64


def test_eval_team_defaults_rpm_and_accepts_zero_budget(monkeypatch: Any) -> None:
    monkeypatch.setenv("ENABLE_EVAL_HOOKS", "true")
    session = FakeSession()
    app.dependency_overrides[get_db_session] = lambda: session
    try:
        with TestClient(app) as client:
            response = client.post("/api/eval/team", json={"budget_inr": 0})
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert set(response.json()) == {"api_key"}
    team = next(entity for entity in session.entities if isinstance(entity, Team))
    assert team.rpm == 60
    assert team.budget_inr == 0
    assert team.blocked_topics == []
    assert team.spent_inr == 0


@pytest.mark.asyncio
async def test_bearer_auth_looks_up_api_key_hash_and_team() -> None:
    from gateway.main import get_team
    from gateway.security import hash_api_key

    team = Team(id=uuid.uuid4(), name="authenticated-team")
    api_key = ApiKey(
        id=uuid.uuid4(),
        team_id=team.id,
        name="test",
        key_hash=hash_api_key("secret-key"),
    )
    session = FakeSession(auth_row=(team, api_key))

    authenticated = await get_team("Bearer secret-key", session)

    assert authenticated.team is team
    assert authenticated.api_key is api_key
    assert session.statements


@pytest.mark.asyncio
async def test_eval_worker_persists_gateway_output_and_trace_id() -> None:
    from gateway.eval_worker import process_eval_run

    run = EvalRun(
        id=uuid.uuid4(),
        team_id=uuid.uuid4(),
        name="support-assistant:v1-v1",
        status="pending",
        config={
            "slug": "support-assistant",
            "versions": {"1": "Be concise"},
            "dataset": [{"input": "Say ok", "expected_output": '{"answer":"ok"}'}],
        },
    )
    session = FakeSession(cached_response=run)
    _, redis, router = override_chat_dependencies(session=session)
    router.response_content = '{"answer":"ok"}'
    get_authenticated_team = app.dependency_overrides[get_team]

    async def require_eval_bearer(request: Request) -> Any:
        assert request.headers.get("authorization") == "Bearer test-key"
        return get_authenticated_team()

    app.dependency_overrides[get_team] = require_eval_bearer

    class EvalProvider:
        name = "groq"
        default_model = "groq-test"
        available = True

        async def create_chat_completion(
            self, payload: dict[str, Any], model: str
        ) -> dict[str, Any]:
            raise AssertionError("Gateway-backed eval should not call providers directly")

        async def close(self) -> None:
            return None

    try:
        await process_eval_run(
            run.id,
            app.state.session_factory,
            providers_factory=lambda: [EvalProvider()],
            app=app,
            bearer_token="test-key",
        )
    finally:
        app.dependency_overrides.clear()

    assert run.status == "completed"
    provider_result = run.results["comparisons"]["v1"]["providers"]["groq"]
    assert provider_result["samples"] == 1
    sample = provider_result["sample_results"][0]
    assert sample["input"] == "Say ok"
    assert sample["expected_output"] == '{"answer":"ok"}'
    assert sample["actual_output"] == '{"answer":"ok"}'
    assert sample["exact_match"] is True
    assert sample["trace_id"]
    assert router.payloads[0]["model"] == "groq/groq-test"
    assert router.payloads[0]["temperature"] == 0
    assert redis.events[0][1]["request_id"] == sample["trace_id"]
    assert redis.events[0][1]["cache_hit"] == "false"


@pytest.mark.asyncio
async def test_bearer_auth_retries_once_after_invalid_asyncpg_statement_plan() -> None:
    from asyncpg.exceptions import InvalidCachedStatementError
    from sqlalchemy.dialects.postgresql.asyncpg import AsyncAdapt_asyncpg_dbapi
    from sqlalchemy.exc import NotSupportedError

    from gateway.main import get_team
    from gateway.security import hash_api_key

    class FakeEngine:
        def __init__(self) -> None:
            self.dispose_calls = 0

        async def dispose(self) -> None:
            self.dispose_calls += 1

    class StalePlanSession(FakeSession):
        def __init__(self, auth_row: tuple[Any, Any]) -> None:
            super().__init__(auth_row=auth_row)
            self.calls = 0
            self.rollbacks = 0
            self.bind = FakeEngine()

        async def execute(self, statement: Any) -> Any:
            self.calls += 1
            if self.calls == 1:
                adapted_error = (
                    AsyncAdapt_asyncpg_dbapi.InvalidCachedStatementError("stale plan")
                )
                adapted_error.__cause__ = InvalidCachedStatementError("stale plan")
                raise NotSupportedError(
                    str(statement), {}, adapted_error
                )
            return await super().execute(statement)

        async def rollback(self) -> None:
            self.rollbacks += 1

    team = Team(id=uuid.uuid4(), name="recovered-auth-team")
    api_key = ApiKey(
        id=uuid.uuid4(),
        team_id=team.id,
        name="test",
        key_hash=hash_api_key("secret-key"),
    )
    session = StalePlanSession((team, api_key))

    authenticated = await get_team("Bearer secret-key", session)

    assert authenticated.team is team
    assert authenticated.api_key is api_key
    assert session.calls == 2
    assert session.rollbacks == 1
    assert session.bind.dispose_calls == 1


def test_chat_completion_returns_openai_json(monkeypatch: Any) -> None:
    monkeypatch.setenv("GROQ_API_KEY", "")
    session, redis, _ = override_chat_dependencies()
    try:
        with TestClient(app) as client:
            response = client.post(
                "/v1/chat/completions",
                json={
                    "model": "auto",
                    "messages": [{"role": "user", "content": "hello"}],
                    "tools": [{"type": "function", "function": {"name": "lookup"}}],
                },
            )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json()["object"] == "chat.completion"
    assert (
        response.json()["choices"][0]["message"]["tool_calls"][0]["function"]["name"]
        == "lookup"
    )
    assert response.headers["x-tomato-provider"] == "gemini"
    usage = next(iter(redis.hashes.values()))
    assert usage["input_tokens"] == 2
    assert usage["output_tokens"] == 3
    assert usage["cost_inr"] > 0
    assert any("INSERT INTO traces" in str(statement) for statement in session.statements)


def test_chaos_header_is_forwarded_to_router(monkeypatch: Any) -> None:
    monkeypatch.setenv("GROQ_API_KEY", "")
    _, _, router = override_chat_dependencies()
    try:
        with TestClient(app) as client:
            response = client.post(
                "/v1/chat/completions",
                headers={"X-Tomato-Chaos": "fail-provider=groq"},
                json={
                    "model": "auto",
                    "messages": [{"role": "user", "content": "hello"}],
                },
            )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert router.forced_provider == "groq"


def test_chat_completion_stream_returns_sse(monkeypatch: Any) -> None:
    monkeypatch.setenv("GROQ_API_KEY", "")
    session, redis, router = override_chat_dependencies()
    try:
        with TestClient(app) as client:
            response = client.post(
                "/v1/chat/completions",
                json={
                    "model": "auto",
                    "messages": [{"role": "user", "content": "hello"}],
                    "stream": True,
                },
            )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert "data: [DONE]" in response.text
    assert len(redis.events) == 1
    assert redis.events[0][1]["response"] == '{"streamed":true}'
    assert router.stream_payloads[0]["stream_options"] == {"include_usage": True}
    usage = next(iter(redis.hashes.values()))
    assert usage["input_tokens"] == 2
    assert usage["output_tokens"] == 3
    assert usage["spent_tokens"] == 5
    assert Decimal(usage["spent_inr"]) > 0
    assert redis.events[0][1]["prompt_tokens"] == "2"
    assert redis.events[0][1]["completion_tokens"] == "3"
    assert redis.events[0][1]["total_tokens"] == "5"
    assert "UPDATE teams SET" in str(session.statements[-2])


@pytest.mark.parametrize(
    ("stream_usage", "expected_output_tokens"),
    [(None, 1), ({"completion_tokens": 3}, 3)],
)
def test_stream_completion_estimates_missing_provider_usage(
    monkeypatch: Any,
    stream_usage: dict[str, int] | None,
    expected_output_tokens: int,
) -> None:
    _, redis, router = override_chat_dependencies()
    router.stream_usage = stream_usage
    try:
        with TestClient(app) as client:
            response = client.post(
                "/v1/chat/completions",
                json={
                    "model": "auto",
                    "messages": [{"role": "user", "content": "hello"}],
                    "stream": True,
                },
            )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    usage = next(iter(redis.hashes.values()))
    assert usage["input_tokens"] == 1
    assert usage["output_tokens"] == expected_output_tokens
    assert Decimal(usage["spent_inr"]) > 0


def test_chat_completion_returns_openai_rpm_error() -> None:
    _, redis, _ = override_chat_dependencies(rpm=1)
    headers = {"Authorization": "Bearer test-key"}
    body = {
        "model": "auto",
        "messages": [{"role": "user", "content": "hello"}],
        "tools": [{"type": "function", "function": {"name": "lookup"}}],
    }
    try:
        with TestClient(app) as client:
            assert client.post("/v1/chat/completions", headers=headers, json=body).status_code == 200
            response = client.post("/v1/chat/completions", headers=headers, json=body)
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 429
    assert response.json()["error"]["type"] == "rate_limit_error"
    assert response.json()["error"]["code"] == "rate_limit_exceeded"
    assert response.headers["retry-after"] == "60"
    assert len(redis.events) == 2


def test_chat_completion_rejects_exhausted_team_budget() -> None:
    redis = FakeRedis()
    team_id = uuid.uuid4()
    redis.hashes[f"tomato:usage:{team_id}"] = {"spent_inr": 10}
    team = type(
        "TeamContext",
        (),
        {
            "id": team_id,
            "default_policy": "cheapest",
            "rpm": None,
            "budget_inr": Decimal("10"),
            "token_budget": None,
            "spent_inr": Decimal("0"),
            "spent_tokens": 0,
        },
    )()
    app.dependency_overrides[get_team] = lambda: AuthenticatedTeam(
        team, type("ApiKeyContext", (), {"id": uuid.uuid4(), "rpm": None})()
    )
    app.dependency_overrides[get_router] = lambda: StubRouter()
    app.dependency_overrides[get_db_session] = lambda: FakeSession()
    app.dependency_overrides[get_redis] = lambda: redis
    app.dependency_overrides[get_embedder] = lambda: FakeEmbedder()
    try:
        with TestClient(app) as client:
            response = client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer test-key"},
                json={
                    "model": "auto",
                    "messages": [{"role": "user", "content": "hello"}],
                    "tools": [{"type": "function", "function": {"name": "lookup"}}],
                },
            )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 429
    assert response.json()["error"]["message"] == "Team INR budget exceeded"
    assert response.json()["error"]["type"] == "insufficient_quota"
    assert response.json()["error"]["code"] == "budget_exceeded"


def test_chat_completion_enforces_zero_inr_budget() -> None:
    _session, _redis, router = override_chat_dependencies(
        budget_inr=Decimal("0")
    )
    try:
        with TestClient(app) as client:
            response = client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer test-key"},
                json={
                    "model": "auto",
                    "messages": [{"role": "user", "content": "hello"}],
                    "tools": [{"type": "function", "function": {"name": "lookup"}}],
                },
            )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 429
    assert response.json() == {
        "error": {
            "message": "Team INR budget exceeded",
            "type": "insufficient_quota",
            "code": "budget_exceeded",
        }
    }
    assert not router.payloads


def test_chat_completion_checks_persisted_spend_when_redis_is_behind() -> None:
    _session, redis, router = override_chat_dependencies(
        budget_inr=Decimal("10"),
        spent_inr=Decimal("10"),
    )
    authenticated = app.dependency_overrides[get_team]()
    usage_key = f"tomato:usage:{authenticated.team.id}"
    redis.hashes[usage_key] = {"spent_inr": Decimal("0"), "spent_tokens": 0}

    try:
        with TestClient(app) as client:
            response = client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer test-key"},
                json={
                    "model": "auto",
                    "messages": [{"role": "user", "content": "hello"}],
                    "tools": [{"type": "function", "function": {"name": "lookup"}}],
                },
            )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 429
    assert redis.hashes[usage_key]["spent_inr"] == Decimal("10")
    assert not router.payloads


def test_chat_completion_rejects_exhausted_team_token_budget() -> None:
    redis = FakeRedis()
    team_id = uuid.uuid4()
    redis.hashes[f"tomato:usage:{team_id}"] = {"spent_tokens": 50}
    team = type(
        "TeamContext",
        (),
        {
            "id": team_id,
            "default_policy": "cheapest",
            "rpm": None,
            "budget_inr": None,
            "token_budget": 50,
            "spent_inr": Decimal("0"),
            "spent_tokens": 0,
        },
    )()
    app.dependency_overrides[get_team] = lambda: AuthenticatedTeam(
        team, type("ApiKeyContext", (), {"id": uuid.uuid4(), "rpm": None})()
    )
    app.dependency_overrides[get_router] = lambda: StubRouter()
    app.dependency_overrides[get_db_session] = lambda: FakeSession()
    app.dependency_overrides[get_redis] = lambda: redis
    app.dependency_overrides[get_embedder] = lambda: FakeEmbedder()
    try:
        with TestClient(app) as client:
            response = client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer test-key"},
                json={
                    "model": "auto",
                    "messages": [{"role": "user", "content": "hello"}],
                },
            )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 429
    assert response.json()["error"]["type"] == "insufficient_quota"
    assert response.json()["error"]["code"] == "budget_exceeded"
    assert "token budget" in response.json()["error"]["message"]
    assert "budget" in response.json()["error"]["message"]


def test_semantic_cache_hit_skips_provider_and_counts_metric() -> None:
    response_payload = {"id": "cached", "object": "chat.completion", "choices": []}
    session = FakeSession(cached_response=__import__("json").dumps(response_payload))
    redis = FakeRedis()
    _, _, router = override_chat_dependencies(session=session, redis=redis)
    try:
        with TestClient(app) as client:
            response = client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer test-key"},
                json={
                    "model": "auto",
                    "messages": [{"role": "user", "content": "hello"}],
                },
            )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json() == response_payload
    assert response.headers["x-tomato-cache"] == "HIT"
    assert not router.forced_provider
    assert session.statements
    assert any(key.startswith("tomato:cache_hits:") for key in redis.counts)
    trace = redis.events[0][1]
    assert trace["prompt_tokens"] == "0"
    assert trace["completion_tokens"] == "0"
    assert trace["total_tokens"] == "0"
    assert trace["cost_inr"] == "0.000000"


def test_chat_resolves_active_prompt_before_and_after_promotion() -> None:
    session, redis, router = override_chat_dependencies()
    team_id = session.team_id
    prompt_v1 = Prompt(
        team_id=team_id,
        name="support-assistant",
        content="Version one: answer {{topic}} in a {{tone}} style.",
        version=1,
        active=True,
    )
    prompt_v2 = Prompt(
        team_id=team_id,
        name="support-assistant",
        content="Version two: answer {{topic}} as {{tone}}.",
        version=2,
        active=False,
    )

    try:
        session.scalar_values = [prompt_v1, None]
        with TestClient(app) as client:
            first = client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer test-key"},
                json={
                    "model": "auto",
                    "prompt_slug": "support-assistant",
                    "prompt_variables": {"topic": "weather", "tone": "brief"},
                },
            )
        assert first.status_code == 200
        assert router.payloads[0]["messages"][0]["content"] == (
            "Version one: answer weather in a brief style."
        )
        assert not {
            "prompt_slug",
            "prompt_version",
            "prompt_variables",
        }.intersection(router.payloads[0])
        first_trace = json.loads(redis.events[-1][1]["request"])
        assert first_trace["prompt_slug"] == "support-assistant"
        assert first_trace["prompt_version"] == 1

        session.scalar_values = [prompt_v2, None]
        with TestClient(app) as client:
            explicit_version = client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer test-key"},
                json={
                    "model": "auto",
                    "prompt_slug": "support-assistant",
                    "prompt_version": 2,
                    "prompt_variables": {"topic": "weather", "tone": "brief"},
                },
            )
        assert explicit_version.status_code == 200
        assert router.payloads[1]["messages"][0]["content"] == (
            "Version two: answer weather as brief."
        )
        assert json.loads(redis.events[-1][1]["request"])["prompt_version"] == 2

        session.scalar_values = [prompt_v2]
        with TestClient(app) as client:
            promoted = client.post("/api/prompts/support-assistant/promote/2")
        assert promoted.status_code == 200

        session.scalar_values = [prompt_v2, None]
        with TestClient(app) as client:
            second = client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer test-key"},
                json={
                    "model": "auto",
                    "prompt_slug": "support-assistant",
                    "prompt_variables": {"topic": "weather", "tone": "brief"},
                },
            )
        assert second.status_code == 200
        assert router.payloads[2]["messages"][0]["content"] == (
            "Version two: answer weather as brief."
        )
        second_trace = json.loads(redis.events[-1][1]["request"])
        assert second_trace["prompt_version"] == 2
        assert any(isinstance(entity, SemanticCache) for entity in session.entities)
    finally:
        app.dependency_overrides.clear()


def test_chat_prompt_returns_400_for_missing_variables_and_404_when_missing() -> None:
    session, _, router = override_chat_dependencies()
    prompt = Prompt(
        team_id=session.team_id,
        name="support-assistant",
        content="Answer {{question}}.",
        version=1,
        active=True,
    )
    try:
        session.scalar_values = [prompt]
        with TestClient(app) as client:
            missing_variable = client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer test-key"},
                json={"model": "auto", "prompt_slug": "support-assistant"},
            )

        session.scalar_values = [None]
        with TestClient(app) as client:
            missing_prompt = client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer test-key"},
                json={"model": "auto", "prompt_slug": "missing-prompt"},
            )

        assert missing_variable.status_code == 400
        assert "question" in missing_variable.json()["detail"]
        assert missing_prompt.status_code == 404
        assert not router.payloads
    finally:
        app.dependency_overrides.clear()


def test_pii_is_redacted_before_provider_and_in_trace() -> None:
    _, redis, router = override_chat_dependencies()
    router.response_content = "Contact 9876543210 at reply@example.in"
    prompt = (
        "Call +91 98765 43210, email user@example.in, Aadhaar 1234 5678 9012, "
        "PAN ABCDE1234F"
    )
    try:
        with TestClient(app) as client:
            response = client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer test-key"},
                json={
                    "model": "auto",
                    "messages": [{"role": "user", "content": prompt}],
                },
            )
    finally:
        app.dependency_overrides.clear()

    sent_prompt = router.payloads[0]["messages"][0]["content"]
    trace = redis.events[0][1]
    assert response.status_code == 200
    assert "[REDACTED_PHONE]" in sent_prompt
    assert "[REDACTED_EMAIL]" in sent_prompt
    assert "[REDACTED_AADHAAR]" in sent_prompt
    assert "[REDACTED_PAN]" in sent_prompt
    assert "9876543210" not in trace["request"]
    assert "user@example.in" not in trace["request"]
    assert "9876543210" not in trace["response"]
    assert "reply@example.in" not in trace["response"]


def test_pii_is_redacted_before_external_embedding() -> None:
    override_chat_dependencies()
    embedder = FakeEmbedder()
    app.dependency_overrides[get_embedder] = lambda: embedder
    prompt = (
        "Phone +91 98765 43210, user@example.in, Aadhaar 1234 5678 9012, "
        "PAN ABCDE1234F"
    )
    try:
        with TestClient(app) as client:
            response = client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer test-key"},
                json={
                    "model": "auto",
                    "messages": [{"role": "user", "content": prompt}],
                },
            )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert len(embedder.inputs) == 1
    assert "[REDACTED_PHONE]" in embedder.inputs[0]
    assert "[REDACTED_EMAIL]" in embedder.inputs[0]
    assert "[REDACTED_AADHAAR]" in embedder.inputs[0]
    assert "[REDACTED_PAN]" in embedder.inputs[0]
    assert "98765 43210" not in embedder.inputs[0]
    assert "user@example.in" not in embedder.inputs[0]


def test_blocked_topic_returns_400_and_still_publishes_trace() -> None:
    _, redis, router = override_chat_dependencies(
        blocked_topics=["credit card fraud"]
    )
    try:
        with TestClient(app) as client:
            response = client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer test-key"},
                json={
                    "model": "auto",
                    "messages": [
                        {"role": "user", "content": "Explain CREDIT CARD FRAUD"}
                    ],
                },
            )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 400
    assert response.json() == {
        "error": {
            "message": "Request violates team blocked-topics policy",
            "type": "invalid_request_error",
            "code": "blocked_topic",
        }
    }
    assert not router.payloads
    assert len(redis.events) == 1
    assert redis.events[0][1]["status"] == "error"


def test_blocked_topic_is_checked_before_pii_redaction() -> None:
    _, _, router = override_chat_dependencies(blocked_topics=["9876543210"])
    try:
        with TestClient(app) as client:
            response = client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer test-key"},
                json={
                    "model": "auto",
                    "messages": [
                        {"role": "user", "content": "My phone number is 9876543210"}
                    ],
                },
            )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "blocked_topic"
    assert not router.payloads


class SchemaRepairRouter:
    def __init__(self, outputs: list[str]) -> None:
        self.outputs = outputs
        self.payloads: list[dict[str, Any]] = []

    async def complete(
        self, payload: dict[str, Any], *, policy: str, forced_provider: str | None
    ) -> RoutedCompletion:
        self.payloads.append(payload)
        output = self.outputs.pop(0)
        return RoutedCompletion(
            provider="groq",
            model="openai/gpt-oss-120b",
            response={
                "id": f"completion-{len(self.payloads)}",
                "object": "chat.completion",
                "usage": {"prompt_tokens": 2, "completion_tokens": 2},
                "choices": [{"message": {"role": "assistant", "content": output}}],
            },
        )


def test_json_schema_invalid_output_gets_one_repair_retry() -> None:
    redis = FakeRedis()
    router = SchemaRepairRouter(['{"count":"bad"}', '{"count":3}'])
    override_chat_dependencies(router=router, redis=redis)
    try:
        with TestClient(app) as client:
            response = client.post(
                "/v1/chat/completions",
                headers={"Authorization": "Bearer test-key"},
                json={
                    "model": "auto",
                    "messages": [{"role": "user", "content": "Give me a count"}],
                    "response_format": {
                        "type": "json_schema",
                        "json_schema": {
                            "name": "count_response",
                            "schema": {
                                "type": "object",
                                "required": ["count"],
                                "properties": {"count": {"type": "integer"}},
                            },
                        },
                    },
                },
            )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == '{"count":3}'
    assert len(router.payloads) == 2
    assert "Validation error:" in router.payloads[1]["messages"][-1]["content"]
    assert redis.events[0][1]["tokens"] == "8"
