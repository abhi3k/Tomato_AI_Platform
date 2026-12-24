import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from .api_dependencies import get_team
from .db.models import Trace
from .db.session import get_db_session
from .limits import AuthenticatedTeam

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["analytics"])


@router.get("/metrics/summary")
async def metrics_summary(
    authenticated: Annotated[AuthenticatedTeam, Depends(get_team)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    window_hours: Annotated[int, Query(ge=1, le=720)] = 24,
) -> dict[str, Any]:
    since = datetime.now(timezone.utc) - timedelta(hours=window_hours)
    team_id = authenticated.team.id
    try:
        summary = (
            await session.execute(
                select(
                    func.count(Trace.id),
                    func.percentile_cont(0.5).within_group(Trace.latency_ms),
                    func.percentile_cont(0.95).within_group(Trace.latency_ms),
                    func.count(Trace.id).filter(Trace.status != "completed"),
                    func.count(Trace.id).filter(Trace.cache_hit.is_(True)),
                    func.coalesce(func.sum(Trace.cost_inr), Decimal("0")),
                ).where(Trace.team_id == team_id, Trace.created_at >= since)
            )
        ).one()
        spend_rows = await session.execute(
            select(Trace.team_id, func.coalesce(func.sum(Trace.cost_inr), 0))
            .where(Trace.team_id == team_id, Trace.created_at >= since)
            .group_by(Trace.team_id)
        )
    except SQLAlchemyError as error:
        logger.exception("Could not calculate analytics summary")
        raise HTTPException(
            status_code=503, detail="Analytics storage is unavailable"
        ) from error

    requests, p50, p95, errors, cache_hits, spend = summary
    requests = int(requests or 0)
    return {
        "window_hours": window_hours,
        "total_requests": requests,
        "p50_latency_ms": float(p50 or 0),
        "p95_latency_ms": float(p95 or 0),
        "error_rate": (int(errors or 0) / requests) if requests else 0,
        "cache_hit_rate": (int(cache_hits or 0) / requests) if requests else 0,
        "total_spend_inr": str(spend or Decimal("0")),
        "spend_by_team": [
            {"team_id": str(row[0]), "spend_inr": str(row[1] or Decimal("0"))}
            for row in spend_rows
        ],
    }


@router.get("/traces")
async def list_traces(
    authenticated: Annotated[AuthenticatedTeam, Depends(get_team)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> dict[str, Any]:
    try:
        traces = await session.scalars(
            select(Trace)
            .where(Trace.team_id == authenticated.team.id)
            .order_by(Trace.created_at.desc())
            .limit(limit)
        )
        records = traces.all()
    except SQLAlchemyError as error:
        logger.exception("Could not fetch request traces")
        raise HTTPException(
            status_code=503, detail="Trace storage is unavailable"
        ) from error
    return {
        "traces": [
            {
                "request_id": str(trace.request_id),
                "provider": trace.provider,
                "model": trace.model,
                "tokens": trace.tokens,
                "prompt_tokens": trace.prompt_tokens,
                "completion_tokens": trace.completion_tokens,
                "total_tokens": trace.total_tokens,
                "cost_inr": str(trace.cost_inr or Decimal("0")),
                "latency_ms": trace.latency_ms,
                "cache_hit": trace.cache_hit,
                "fallback_used": trace.fallback_used,
                "status": trace.status,
                "request": trace.request,
                "response": trace.response,
                "created_at": trace.created_at.isoformat(),
            }
            for trace in records
        ]
    }
