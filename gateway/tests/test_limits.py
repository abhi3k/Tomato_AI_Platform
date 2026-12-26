import asyncio
import uuid
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException, Request
from sqlalchemy.dialects import postgresql

from gateway.limits import (
    BUDGET_SCRIPT,
    RECORD_USAGE_SCRIPT,
    RELEASE_RESERVATION_SCRIPT,
    AuthenticatedTeam,
    BudgetReservation,
    LimitExceeded,
    enforce_request_limits,
    record_usage,
)
from gateway.main import app, chat_completions, enforce_chat_limits
from gateway.routing import ProvidersUnavailable, RoutedStream
from gateway.schemas import ChatCompletionRequest


class CapturingRedis:
    def __init__(self) -> None:
        self.script: str | None = None
        self.args: tuple[Any, ...] = ()

    async def eval(self, script: str, key_count: int, *args: Any) -> str:
        self.script = script
        self.args = args
        return "0.125"


class AtomicBudgetRedis:
    def __init__(self) -> None:
        self.hashes: dict[str, dict[str, Decimal | int | str]] = {}
        self.lock = asyncio.Lock()

    async def eval(self, script: str, _key_count: int, *args: Any) -> Any:
        key = str(args[0])
        async with self.lock:
            usage = self.hashes.setdefault(key, {})
            if script == BUDGET_SCRIPT:
                budget_inr = Decimal(str(args[1])) if args[1] else None
                token_budget = int(args[2]) if args[2] else None
                postgres_spent = Decimal(str(args[3]))
                postgres_tokens = int(args[4])
                reserve_inr = Decimal(str(args[5]))
                reserve_tokens = int(args[6])
                reservation_id = str(args[7])
                redis_spent = Decimal(str(usage.get("spent_inr", 0)))
                redis_tokens = int(usage.get("spent_tokens", 0))
                effective_inr = max(redis_spent, postgres_spent) + Decimal(
                    str(usage.get("reserved_inr", 0))
                )
                effective_tokens = max(redis_tokens, postgres_tokens) + int(
                    usage.get("reserved_tokens", 0)
                )
                inr_field = f"reservation:{reservation_id}:inr"
                tokens_field = f"reservation:{reservation_id}:tokens"
                if inr_field in usage:
                    return [1, "", str(effective_inr), str(effective_tokens)]
                if budget_inr is not None and effective_inr >= budget_inr:
                    return [0, "inr", str(effective_inr), str(effective_tokens)]
                if (
                    budget_inr is not None
                    and effective_inr + reserve_inr > budget_inr
                ):
                    return [0, "inr", str(effective_inr), str(effective_tokens)]
                if token_budget is not None and effective_tokens >= token_budget:
                    return [0, "tokens", str(effective_inr), str(effective_tokens)]
                if (
                    token_budget is not None
                    and effective_tokens + reserve_tokens > token_budget
                ):
                    return [0, "tokens", str(effective_inr), str(effective_tokens)]
                usage["reserved_inr"] = Decimal(
                    str(usage.get("reserved_inr", 0))
                ) + reserve_inr
                usage["reserved_tokens"] = int(
                    usage.get("reserved_tokens", 0)
                ) + reserve_tokens
                usage[inr_field] = reserve_inr
                usage[tokens_field] = reserve_tokens
                usage["spent_inr"] = max(redis_spent, postgres_spent)
                usage["spent_tokens"] = max(redis_tokens, postgres_tokens)
                return [1, "", str(effective_inr), str(effective_tokens)]

            if script == RELEASE_RESERVATION_SCRIPT:
                reserve_inr = Decimal(str(args[1]))
                reserve_tokens = int(args[2])
                reservation_id = str(args[3])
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

            if script == RECORD_USAGE_SCRIPT:
                input_tokens, output_tokens = int(args[1]), int(args[2])
                cost = Decimal(str(args[3]))
                postgres_spent, postgres_tokens = Decimal(str(args[4])), int(args[5])
                reserve_inr, reserve_tokens = Decimal(str(args[6])), int(args[7])
                reservation_id = str(args[8])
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
                usage["spent_inr"] = Decimal(
                    str(usage.get("spent_inr", postgres_spent))
                ) + cost
                usage["spent_tokens"] = int(
                    usage.get("spent_tokens", postgres_tokens)
                ) + input_tokens + output_tokens
                return [str(usage["spent_inr"]), usage["spent_tokens"]]
        raise AssertionError("Unexpected Redis script")


class CapturingSession:
    def __init__(self) -> None:
        self.statement: Any = None
        self.committed = False

    async def execute(self, statement: Any) -> None:
        self.statement = statement

    async def commit(self) -> None:
        self.committed = True

    async def rollback(self) -> None:
        raise AssertionError("rollback should not be called")


@pytest.mark.asyncio
async def test_usage_updates_redis_and_persistent_team_counters() -> None:
    redis = CapturingRedis()
    session = CapturingSession()

    await record_usage(
        redis,
        session,  # type: ignore[arg-type]
        team_id="team-id",
        input_tokens=10,
        output_tokens=5,
        cost_inr=Decimal("0.125"),
        spent_inr=Decimal("1.25"),
        spent_tokens=100,
    )

    assert redis.args[4:6] == ("1.25", 100)
    assert redis.args[6:8] == ("0", 0)
    assert (
        "HINCRBYFLOAT', KEYS[1], 'spent_inr', ARGV[3]"
        in RECORD_USAGE_SCRIPT
    )
    assert "HINCRBY', KEYS[1], 'spent_tokens'" in RECORD_USAGE_SCRIPT
    sql = str(session.statement.compile(dialect=postgresql.dialect()))
    assert "UPDATE teams SET" in sql
    assert "teams.spent_inr +" in sql
    assert "teams.spent_tokens +" in sql
    assert session.committed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("budget_inr", "token_budget"),
    [(Decimal("0.03"), None), (None, 3000)],
)
async def test_concurrent_budget_reservations_reject_requests_over_budget(
    budget_inr: Decimal | None,
    token_budget: int | None,
) -> None:
    redis = AtomicBudgetRedis()
    team_id = uuid.uuid4()
    authenticated = AuthenticatedTeam(
        team=SimpleNamespace(
            id=team_id,
            rpm=None,
            budget_inr=budget_inr,
            token_budget=token_budget,
            spent_inr=Decimal("0"),
            spent_tokens=0,
        ),
        api_key=SimpleNamespace(id=uuid.uuid4(), rpm=None),
    )

    results = await asyncio.gather(
        *(
            enforce_request_limits(
                redis, authenticated, reservation_id=f"request-{index}"
            )
            for index in range(10)
        ),
        return_exceptions=True,
    )

    reservations = [result for result in results if isinstance(result, BudgetReservation)]
    rejected = [result for result in results if isinstance(result, LimitExceeded)]
    usage = redis.hashes[f"tomato:usage:{team_id}"]
    assert len(reservations) == 3
    assert len(rejected) == 7
    assert all(result.code == "budget_exceeded" for result in rejected)
    assert usage["reserved_inr"] == Decimal("0.03")
    assert usage["reserved_tokens"] == 3000


@pytest.mark.asyncio
async def test_failed_upstream_request_releases_its_reservation() -> None:
    redis = AtomicBudgetRedis()
    team_id = uuid.uuid4()
    authenticated = AuthenticatedTeam(
        team=SimpleNamespace(
            id=team_id,
            default_policy="cheapest",
            rpm=None,
            budget_inr=Decimal("1"),
            token_budget=None,
            spent_inr=Decimal("0"),
            spent_tokens=0,
            blocked_topics=[],
        ),
        api_key=SimpleNamespace(id=uuid.uuid4(), rpm=None),
    )
    request = _request("failed-upstream")
    limits = enforce_chat_limits(request, authenticated, redis)
    await anext(limits)
    reservation = request.state.budget_reservation
    session = CapturingSession()

    class FailingRouter:
        async def complete(self, *_args: Any, **_kwargs: Any) -> Any:
            raise ProvidersUnavailable("provider failed")

    with pytest.raises(HTTPException) as error:
        await chat_completions(
            ChatCompletionRequest(
                model="auto", messages=[{"role": "user", "content": "hello"}]
            ),
            request,
            authenticated,
            FailingRouter(),
            session,
            redis,
            object(),
            None,
        )
    await limits.aclose()

    assert error.value.status_code == 503
    usage = redis.hashes[f"tomato:usage:{team_id}"]
    assert usage["reserved_inr"] == Decimal("0")
    assert usage["reserved_tokens"] == 0
    assert f"reservation:{reservation.reservation_id}:inr" not in usage


@pytest.mark.asyncio
async def test_cancelled_stream_records_partial_usage_and_releases_reservation() -> None:
    redis = AtomicBudgetRedis()
    team_id = uuid.uuid4()
    authenticated = AuthenticatedTeam(
        team=SimpleNamespace(
            id=team_id,
            default_policy="cheapest",
            rpm=None,
            budget_inr=Decimal("1"),
            token_budget=None,
            spent_inr=Decimal("0"),
            spent_tokens=0,
            blocked_topics=[],
        ),
        api_key=SimpleNamespace(id=uuid.uuid4(), rpm=None),
    )
    request = _request("partial-stream")
    limits = enforce_chat_limits(request, authenticated, redis)
    await anext(limits)
    reservation = request.state.budget_reservation
    session = CapturingSession()
    waiting_for_next_chunk = asyncio.Event()

    class PartialRouter:
        async def stream(self, *_args: Any, **_kwargs: Any) -> RoutedStream:
            async def chunks():
                yield {
                    "choices": [{"delta": {"content": "partial output"}}],
                }
                waiting_for_next_chunk.set()
                await asyncio.Event().wait()

            return RoutedStream("gemini", "gemini-3.5-flash-lite", chunks())

    response = await chat_completions(
        ChatCompletionRequest(
            model="auto",
            messages=[{"role": "user", "content": "hello"}],
            stream=True,
        ),
        request,
        authenticated,
        PartialRouter(),
        session,
        redis,
        object(),
        None,
    )
    iterator = response.body_iterator
    first_chunk = await anext(iterator)
    assert "partial output" in first_chunk
    pending_chunk = asyncio.create_task(anext(iterator))
    await waiting_for_next_chunk.wait()
    pending_chunk.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending_chunk
    await limits.aclose()

    usage = redis.hashes[f"tomato:usage:{team_id}"]
    assert usage["spent_tokens"] == 4
    assert Decimal(str(usage["spent_inr"])) > 0
    assert usage["reserved_inr"] == Decimal("0")
    assert usage["reserved_tokens"] == 0
    assert session.committed
    assert request.state.tomato_trace["tokens"] == usage["spent_tokens"]


def _request(request_id: str) -> Request:
    request = Request(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/v1/chat/completions",
            "raw_path": b"/v1/chat/completions",
            "query_string": b"",
            "headers": [(b"cache-control", b"no-cache")],
            "server": ("test", 80),
            "client": ("test", 1),
            "root_path": "",
            "app": app,
        }
    )
    request.state.tomato_trace = {
        "request_id": request_id,
        "team_id": "",
        "route_policy": "",
    }
    return request
