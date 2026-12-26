import asyncio
import json
import logging
import os
import re
import secrets
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Annotated, Any

from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.middleware.cors import CORSMiddleware
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .api_dependencies import get_redis, get_team
from .cache import (
    GeminiEmbedder,
    cache_hit_key,
    completion_cost_inr,
    completion_usage,
    has_completion_usage,
    lookup_cached_response,
    store_cached_response,
)
from .cache_safety import is_cacheable_request
from .analytics import router as analytics_router
from .agent_api import router as agent_router
from .db.models import ApiKey, Prompt, Team
from .db.migrations import ensure_team_constraint_schema
from .db.session import create_database_engine, get_db_session
from .evaluations import router as evaluations_router
from .limits import (
    AuthenticatedTeam,
    BudgetReservation,
    LimitExceeded,
    enforce_request_limits,
    record_usage,
    release_reservation,
)
from .providers import GeminiProvider, GroqProvider
from .orders import ensure_orders_schema, seed_orders
from .prompt_registry import (
    render_prompt_template,
    router as prompt_registry_router,
)
from .guardrails import (
    find_blocked_topic,
    json_schema_validation_error,
    redact_pii,
    response_content,
    requested_json_schema,
)
from .routing import ProviderRouter, ProvidersUnavailable, UpstreamProviderError
from .schemas import ChatCompletionRequest, EvalTeamRequest, EvalTeamResponse
from .security import hash_api_key
from .traces import persist_trace_event, publish_trace_event

logger = logging.getLogger(__name__)
CHAOS_HEADER = re.compile(r"^fail-provider=(groq|gemini)$")
SUPPORTED_POLICIES = {"cheapest", "fastest", "best_quality"}
_pending_trace_tasks: set[asyncio.Task[None]] = set()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    engine = create_database_engine()
    redis = Redis.from_url(
        os.getenv("REDIS_URL", "redis://localhost:6379/0"),
        decode_responses=True,
        socket_connect_timeout=5,
        socket_timeout=5,
    )
    router = ProviderRouter(redis)
    embedder = GeminiEmbedder()
    try:
        app.state.engine = engine
        app.state.session_factory = async_sessionmaker(engine, expire_on_commit=False)
        app.state.redis = redis
        app.state.router = router
        app.state.embedder = embedder
        await ensure_team_constraint_schema(engine)
        await ensure_orders_schema(engine)
        await seed_orders(app.state.session_factory)
        yield
    finally:
        await embedder.aclose()
        await router.close()
        await redis.aclose()
        await engine.dispose()


app = FastAPI(title="Tomato AI Gateway", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        origin.strip()
        for origin in os.getenv("CORS_ORIGINS", "http://localhost:3000").split(",")
        if origin.strip()
    ],
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=[
        "Authorization",
        "Content-Type",
        "Cache-Control",
        "X-Tomato-AB-Split",
        "X-Tomato-AB-Variant",
    ],
    expose_headers=[
        "X-Request-ID",
        "X-Tomato-AB-Variant",
        "X-Tomato-Provider",
        "X-Tomato-Model",
    ],
)
app.include_router(prompt_registry_router)
app.include_router(evaluations_router)
app.include_router(analytics_router)
app.include_router(agent_router)


async def _finalize_request_trace(
    redis: Redis,
    session_factory: async_sessionmaker[AsyncSession],
    trace: dict[str, Any],
    started_at: float,
    status_code: int,
) -> None:
    trace["latency_ms"] = int((time.perf_counter() - started_at) * 1000)
    trace["status"] = "completed" if status_code < 400 else "error"
    try:
        await publish_trace_event(redis, trace)
    except RedisError:
        logger.exception("Could not publish request trace")
    try:
        await persist_trace_event(session_factory, trace)
    except SQLAlchemyError:
        logger.exception("Could not persist request trace")


def _schedule_failed_request_trace(request: Request, started_at: float) -> None:
    trace = request.state.tomato_trace
    trace["status"] = "error"
    task = asyncio.create_task(
        _finalize_request_trace(
            request.app.state.redis,
            request.app.state.session_factory,
            trace,
            started_at,
            500,
        )
    )
    _pending_trace_tasks.add(task)
    task.add_done_callback(_pending_trace_tasks.discard)


@app.middleware("http")
async def publish_chat_traces(request: Request, call_next: Any) -> Any:
    if request.url.path != "/v1/chat/completions" or request.method != "POST":
        return await call_next(request)
    started_at = time.perf_counter()
    request.state.tomato_trace = {
        "request_id": str(uuid.uuid4()),
        "team_id": "",
        "route_policy": "",
        "provider": "",
        "model": "",
        "tokens": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "cost_inr": "0",
        "latency_ms": 0,
        "cache_hit": False,
        "fallback_used": False,
        "request": {},
        "response": {},
        "status": "completed",
    }
    try:
        response = await call_next(request)
    except BaseException:
        _schedule_failed_request_trace(request, started_at)
        raise

    trace = request.state.tomato_trace
    response.headers["X-Request-ID"] = trace["request_id"]
    ab_variant = getattr(request.state, "tomato_ab_variant", None)
    if ab_variant is not None:
        response.headers["X-Tomato-AB-Variant"] = ab_variant
    background_tasks = BackgroundTasks()
    if response.background is not None:
        background_tasks.add_task(response.background)
    background_tasks.add_task(
        _finalize_request_trace,
        request.app.state.redis,
        request.app.state.session_factory,
        trace,
        started_at,
        response.status_code,
    )
    response.background = background_tasks
    return response


@app.exception_handler(LimitExceeded)
async def limit_exceeded_handler(request: Request, error: LimitExceeded) -> JSONResponse:
    headers = (
        {"Retry-After": str(error.retry_after)}
        if error.retry_after is not None
        else None
    )
    return JSONResponse(
        status_code=429,
        headers=headers,
        content={
            "error": {
                "message": str(error),
                "type": error.error_type,
                "code": error.code,
            }
        },
    )


def get_router(request: Request) -> ProviderRouter:
    return request.app.state.router


def get_embedder(request: Request) -> GeminiEmbedder:
    return request.app.state.embedder


async def enforce_chat_limits(
    request: Request,
    authenticated: Annotated[AuthenticatedTeam, Depends(get_team)],
    redis: Annotated[Redis, Depends(get_redis)],
) -> AsyncIterator[None]:
    request.state.tomato_trace.update(
        team_id=str(authenticated.team.id),
        route_policy=authenticated.team.default_policy or "cheapest",
    )
    reservation: BudgetReservation | None = None
    try:
        reservation = await enforce_request_limits(
            redis,
            authenticated,
            reservation_id=request.state.tomato_trace["request_id"],
        )
    except RuntimeError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    request.state.budget_reservation = reservation
    try:
        yield
    finally:
        if reservation is not None:
            await release_reservation(
                redis,
                authenticated.team.id,
                reservation.reserve_inr,
                reservation.reserve_tokens,
                reservation_id=reservation.reservation_id,
            )


def get_forced_provider(value: str | None) -> str | None:
    if value is None:
        return None
    match = CHAOS_HEADER.fullmatch(value.strip())
    if match is None:
        raise HTTPException(
            status_code=400,
            detail="X-Tomato-Chaos must use fail-provider=groq or fail-provider=gemini",
        )
    return match.group(1)


def get_ab_variant(split_value: str | None, override: str | None) -> str | None:
    split: int | None = None
    if split_value is not None:
        try:
            split = int(split_value.strip())
        except ValueError as error:
            raise HTTPException(
                status_code=400,
                detail="X-Tomato-AB-Split must be an integer from 0 to 100",
            ) from error
        if not 0 <= split <= 100:
            raise HTTPException(
                status_code=400,
                detail="X-Tomato-AB-Split must be an integer from 0 to 100",
            )

    if override is not None:
        variant = override.strip()
        if variant not in {"A", "B"}:
            raise HTTPException(
                status_code=400,
                detail="X-Tomato-AB-Variant must be A or B",
            )
        return variant
    if split is None:
        return None
    return "B" if secrets.randbelow(100) < split else "A"


def _jsonable_completion(response: Any) -> dict[str, Any]:
    if isinstance(response, dict):
        return response
    if hasattr(response, "model_dump"):
        return response.model_dump(mode="json", exclude_none=True)
    raise HTTPException(status_code=502, detail="Provider returned an invalid response")


def _sse_chunk(chunk: Any) -> str:
    if isinstance(chunk, dict):
        import json

        payload = json.dumps(chunk, separators=(",", ":"))
    elif hasattr(chunk, "model_dump_json"):
        payload = chunk.model_dump_json(exclude_none=True)
    elif hasattr(chunk, "model_dump"):
        import json

        payload = json.dumps(chunk.model_dump(mode="json", exclude_none=True))
    else:
        import json

        payload = json.dumps(chunk)
    return f"data: {payload}\n\n"


def _chunk_data(chunk: Any) -> dict[str, Any]:
    if isinstance(chunk, dict):
        return chunk
    if hasattr(chunk, "model_dump"):
        return chunk.model_dump(mode="json", exclude_none=True)
    return {}


def _stream_delta_text(chunk: Any) -> str:
    data = _chunk_data(chunk)
    pieces: list[str] = []
    for choice in data.get("choices") or []:
        delta = choice.get("delta") or {}
        content = delta.get("content")
        if isinstance(content, str):
            pieces.append(content)
        for tool_call in delta.get("tool_calls") or []:
            arguments = (tool_call.get("function") or {}).get("arguments")
            if isinstance(arguments, str):
                pieces.append(arguments)
    return "".join(pieces)


def _prompt_text(payload: dict[str, Any]) -> str:
    return " ".join(
        message.get("content", "")
        for message in payload.get("messages", [])
        if isinstance(message, dict) and isinstance(message.get("content"), str)
    )


def _estimated_tokens(text: str) -> int:
    return max(1, len(text) // 4)


def _estimated_completion_usage(
    payload: dict[str, Any], response_text: str
) -> tuple[int, int]:
    return _estimated_tokens(_prompt_text(payload)), _estimated_tokens(response_text)


def _fill_missing_usage(
    payload: dict[str, Any],
    response_text: str,
    prompt_tokens: int,
    completion_tokens: int,
) -> tuple[int, int]:
    if prompt_tokens > 0 and completion_tokens > 0:
        return prompt_tokens, completion_tokens
    estimated_prompt, estimated_completion = _estimated_completion_usage(
        payload, response_text
    )
    return (
        prompt_tokens or estimated_prompt,
        completion_tokens or estimated_completion,
    )


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/v1/chat/completions")
async def chat_completions(
    body: ChatCompletionRequest,
    request: Request,
    authenticated: Annotated[AuthenticatedTeam, Depends(get_team)],
    router: Annotated[ProviderRouter, Depends(get_router)],
    session: Annotated[Any, Depends(get_db_session)],
    redis: Annotated[Redis, Depends(get_redis)],
    embedder: Annotated[GeminiEmbedder, Depends(get_embedder)],
    _limits: Annotated[None, Depends(enforce_chat_limits)],
    chaos: Annotated[str | None, Header(alias="X-Tomato-Chaos")] = None,
    ab_split_header: Annotated[str | None, Header(alias="X-Tomato-AB-Split")] = None,
    ab_variant_override: Annotated[
        str | None, Header(alias="X-Tomato-AB-Variant")
    ] = None,
) -> Any:
    forced_provider = get_forced_provider(chaos)
    ab_variant = get_ab_variant(ab_split_header, ab_variant_override)
    if ab_variant is not None:
        request.state.tomato_ab_variant = ab_variant
    preferred_provider = {"A": "groq", "B": "gemini"}.get(ab_variant)
    payload = body.model_dump(exclude_none=True)
    team = authenticated.team
    policy = team.default_policy if team.default_policy in SUPPORTED_POLICIES else "cheapest"
    trace = request.state.tomato_trace
    trace.update(
        team_id=str(team.id),
        route_policy=policy,
    )
    if ab_variant is not None:
        trace["request"] = {"ab_variant": ab_variant}
    prompt_trace_metadata: dict[str, Any] = {}
    if body.prompt_slug:
        prompt_statement = select(Prompt).where(
            Prompt.team_id == team.id,
            Prompt.name == body.prompt_slug,
        )
        if body.prompt_version is None:
            prompt_statement = prompt_statement.where(Prompt.active.is_(True))
        else:
            prompt_statement = prompt_statement.where(
                Prompt.version == body.prompt_version
            )
        try:
            prompt = await session.scalar(prompt_statement)
        except SQLAlchemyError as error:
            logger.exception("Could not resolve prompt for chat completion")
            raise HTTPException(
                status_code=503, detail="Prompt storage is unavailable"
            ) from error
        if prompt is None:
            raise HTTPException(status_code=404, detail="Prompt not found")
        try:
            rendered_prompt = render_prompt_template(
                prompt.content, body.prompt_variables
            )
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        payload["messages"] = [
            {"role": "system", "content": rendered_prompt},
            *payload.get("messages", []),
        ]
        prompt_trace_metadata = {
            "prompt_slug": prompt.name,
            "prompt_version": prompt.version,
        }
    if ab_variant is not None:
        prompt_trace_metadata["ab_variant"] = ab_variant
    routing_options: dict[str, Any] = {
        "policy": policy,
        "forced_provider": forced_provider,
    }
    if preferred_provider is not None:
        routing_options["preferred_provider"] = preferred_provider
    for field in ("prompt_slug", "prompt_version", "prompt_variables"):
        payload.pop(field, None)
    raw_payload = {**payload, "messages": list(payload.get("messages", []))}
    user_messages = [
        message for message in payload["messages"] if message.get("role") == "user"
    ]
    blocked_topic = find_blocked_topic(user_messages, team.blocked_topics)
    if blocked_topic is not None:
        trace_request = redact_pii(payload)
        trace_request.update(prompt_trace_metadata)
        trace["request"] = trace_request
        return JSONResponse(
            status_code=400,
            content={
                "error": {
                    "message": "Request violates team blocked-topics policy",
                    "type": "invalid_request_error",
                    "code": "blocked_topic",
                }
            },
        )
    payload["messages"] = redact_pii(payload["messages"])
    trace_request = redact_pii(payload)
    trace_request.update(prompt_trace_metadata)
    trace["request"] = trace_request
    try:
        schema = requested_json_schema(payload.get("response_format"))
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error

    embedding: list[float] | None = None
    if ab_variant is not None:
        is_cacheable = False
        cache_bypass_reason = "A/B routing requires a provider call"
    else:
        is_cacheable, cache_bypass_reason = is_cacheable_request(
            raw_payload, request.headers
        )
    if not is_cacheable:
        logger.debug("Semantic cache bypassed: %s", cache_bypass_reason)
    if is_cacheable:
        try:
            embedding = await embedder.embed(
                json.dumps(
                    payload["messages"],
                    sort_keys=True,
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
            )
            cached_response = await lookup_cached_response(
                session,
                team_id=team.id,
                payload=payload,
                embedding=embedding,
                headers=request.headers,
            )
        except (RuntimeError, ValueError) as error:
            raise HTTPException(status_code=503, detail=str(error)) from error
        if cached_response is not None:
            try:
                await redis.incr(cache_hit_key(team.id))
            except RedisError as error:
                logger.exception("Could not increment semantic cache hit metric")
                raise HTTPException(
                    status_code=503, detail="Cache metrics are unavailable"
                ) from error
            trace.update(
                cache_hit=True,
                tokens=0,
                prompt_tokens=0,
                completion_tokens=0,
                total_tokens=0,
                cost_inr="0.000000",
                response=redact_pii(cached_response),
            )
            return JSONResponse(
                content=cached_response,
                headers={"X-Tomato-Cache": "HIT"},
            )
    try:
        if body.stream:
            stream_payload = {
                **payload,
                "stream_options": {
                    **(payload.get("stream_options") or {}),
                    "include_usage": True,
                },
            }
            routed = await router.stream(
                stream_payload,
                **routing_options,
            )

            async def events() -> AsyncIterator[str]:
                input_tokens = 0
                output_tokens = 0
                usage_data: dict[str, Any] | None = None
                output_text: list[str] = []
                cost = Decimal("0")
                usage_recorded = False
                try:
                    async for chunk in routed.chunks:
                        chunk_data = _chunk_data(chunk)
                        if has_completion_usage(chunk_data):
                            usage_data = chunk_data
                        output_text.append(_stream_delta_text(chunk))
                        yield _sse_chunk(chunk)
                    yield "data: [DONE]\n\n"
                except (RuntimeError, ValueError) as error:
                    logger.exception("Streamed provider completion failed")
                    yield _sse_chunk(
                        {
                            "error": {
                                "message": str(error),
                                "type": "server_error",
                                "code": "usage_accounting_error",
                            }
                        }
                    )
                finally:
                    if usage_data is not None:
                        input_tokens, output_tokens = completion_usage(usage_data)
                    if not usage_recorded and (
                        input_tokens > 0 or output_tokens > 0 or any(output_text)
                    ):
                        if (
                            usage_data is None
                            or not input_tokens
                            or not output_tokens
                        ):
                            input_tokens, output_tokens = _fill_missing_usage(
                                stream_payload,
                                "".join(output_text),
                                input_tokens,
                                output_tokens,
                            )
                        cost = completion_cost_inr(
                            routed.model, input_tokens, output_tokens
                        )
                        trace.update(
                            prompt_tokens=input_tokens,
                            completion_tokens=output_tokens,
                            tokens=input_tokens + output_tokens,
                            cost_inr=str(cost),
                        )
                        reservation = request.state.budget_reservation
                        usage_task = asyncio.create_task(
                            record_usage(
                                redis,
                                session,
                                team_id=team.id,
                                input_tokens=input_tokens,
                                output_tokens=output_tokens,
                                cost_inr=cost,
                                spent_inr=Decimal(str(team.spent_inr or 0)),
                                spent_tokens=int(team.spent_tokens or 0),
                                reserve_inr=reservation.reserve_inr,
                                reserve_tokens=reservation.reserve_tokens,
                                reservation_id=reservation.reservation_id,
                            )
                        )
                        try:
                            await asyncio.shield(usage_task)
                        except asyncio.CancelledError:
                            await asyncio.shield(usage_task)
                            raise
                        usage_recorded = True
                    trace.update(
                        provider=routed.provider,
                        model=routed.model,
                        tokens=input_tokens + output_tokens,
                        prompt_tokens=input_tokens,
                        completion_tokens=output_tokens,
                        total_tokens=input_tokens + output_tokens,
                        cost_inr=str(cost),
                        fallback_used=routed.fallback_used,
                        response={"streamed": True},
                    )

            trace.update(provider=routed.provider, model=routed.model)
            return StreamingResponse(
                events(),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "X-Tomato-Provider": routed.provider,
                    "X-Tomato-Model": routed.model,
                },
            )

        routed = await router.complete(
            payload,
            **routing_options,
        )
    except ProvidersUnavailable as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except UpstreamProviderError as error:
        raise HTTPException(status_code=502, detail=str(error)) from error

    response = _jsonable_completion(routed.response)
    input_tokens, output_tokens = completion_usage(response)
    if not has_completion_usage(response) or not input_tokens or not output_tokens:
        generated_text = response_content(response)
        input_tokens, output_tokens = _fill_missing_usage(
            payload,
            generated_text if isinstance(generated_text, str) else "",
            input_tokens,
            output_tokens,
        )
    fallback_used = routed.fallback_used
    final_provider = routed.provider
    final_model = routed.model
    cost = completion_cost_inr(final_model, input_tokens, output_tokens)
    validation_error = (
        json_schema_validation_error(response, schema) if schema is not None else None
    )
    if validation_error is not None and schema is not None:
        message_content = response_content(response)
        repair_payload = dict(payload)
        repair_payload["messages"] = [
            *payload["messages"],
            {
                "role": "assistant",
                "content": redact_pii(message_content if isinstance(message_content, str) else ""),
            },
            {
                "role": "user",
                "content": redact_pii(
                    "Repair the JSON response so it satisfies the requested schema. "
                    f"Validation error: {validation_error}. Return only valid JSON."
                ),
            },
        ]
        try:
            repaired = await router.complete(
                repair_payload,
                **routing_options,
            )
        except ProvidersUnavailable as error:
            raise HTTPException(status_code=503, detail=str(error)) from error
        except UpstreamProviderError as error:
            raise HTTPException(status_code=502, detail=str(error)) from error
        repaired_response = _jsonable_completion(repaired.response)
        repaired_input, repaired_output = completion_usage(repaired_response)
        if (
            not has_completion_usage(repaired_response)
            or not repaired_input
            or not repaired_output
        ):
            repaired_text = response_content(repaired_response)
            repaired_input, repaired_output = _fill_missing_usage(
                repair_payload,
                repaired_text if isinstance(repaired_text, str) else "",
                repaired_input,
                repaired_output,
            )
        cost += completion_cost_inr(
            repaired.model, repaired_input, repaired_output
        )
        input_tokens += repaired_input
        output_tokens += repaired_output
        response = repaired_response
        final_provider = repaired.provider
        final_model = repaired.model
        fallback_used = fallback_used or repaired.fallback_used
        validation_error = json_schema_validation_error(response, schema)

    trace.update(
        provider=final_provider,
        model=final_model,
        tokens=input_tokens + output_tokens,
        prompt_tokens=input_tokens,
        completion_tokens=output_tokens,
        total_tokens=input_tokens + output_tokens,
        cost_inr=str(cost),
        fallback_used=fallback_used,
        response=redact_pii(response),
    )
    try:
        reservation = request.state.budget_reservation
        await record_usage(
            redis,
            session,
            team_id=team.id,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_inr=cost,
            spent_inr=Decimal(str(team.spent_inr or 0)),
            spent_tokens=int(team.spent_tokens or 0),
            reserve_inr=reservation.reserve_inr,
            reserve_tokens=reservation.reserve_tokens,
            reservation_id=reservation.reservation_id,
        )
    except (RuntimeError, ValueError) as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    if validation_error is not None:
        raise HTTPException(
            status_code=502,
            detail={
                "message": "Model output did not satisfy the requested JSON schema after one repair attempt",
                "validation_error": validation_error,
            },
        )
    if is_cacheable and embedding is not None:
        try:
            await store_cached_response(
                session,
                team_id=team.id,
                payload=payload,
                response=response,
                embedding=embedding,
                headers=request.headers,
            )
        except (RuntimeError, ValueError) as error:
            raise HTTPException(status_code=503, detail=str(error)) from error
    headers = {
        "X-Tomato-Provider": final_provider,
        "X-Tomato-Model": final_model,
        "X-Tomato-Cache": "MISS" if is_cacheable else "BYPASS",
    }
    return JSONResponse(content=response, headers=headers)


def _eval_hooks_enabled() -> bool:
    return os.getenv("ENABLE_EVAL_HOOKS", "false").strip().lower() == "true"


def _require_eval_hooks() -> None:
    if not _eval_hooks_enabled():
        raise HTTPException(status_code=404, detail="Not found")


@app.post("/api/eval/team", response_model=EvalTeamResponse)
async def create_eval_team(
    body: EvalTeamRequest,
    session: Any = Depends(get_db_session),
) -> EvalTeamResponse:
    _require_eval_hooks()
    api_key = f"tomato_{secrets.token_urlsafe(32)}"
    team = Team(
        name=f"eval-{uuid.uuid4().hex}",
        default_policy=body.default_policy,
        rpm=body.rpm,
        budget_inr=body.budget_inr,
        token_budget=body.token_budget,
        blocked_topics=body.blocked_topics or [],
        spent_inr=Decimal("0"),
    )
    try:
        async with session.begin():
            session.add(team)
            await session.flush()
            session.add(
                ApiKey(
                    team_id=team.id,
                    name="evaluation",
                    key_hash=hash_api_key(api_key),
                    rpm=body.rpm,
                )
            )
    except SQLAlchemyError as error:
        logger.exception("Could not create evaluation team")
        raise HTTPException(
            status_code=503, detail="Evaluation team storage is unavailable"
        ) from error
    return EvalTeamResponse(api_key=api_key)


@app.get("/api/eval/providers")
async def list_eval_providers() -> dict[str, list[str]]:
    _require_eval_hooks()
    return {"providers": [GroqProvider.name, GeminiProvider.name]}
