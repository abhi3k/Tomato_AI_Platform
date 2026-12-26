import logging
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Query, Request, status
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from .api_dependencies import get_team
from .db.models import EvalRun, Prompt
from .db.session import get_db_session
from .eval_worker import process_eval_run
from .guardrails import redact_pii
from .limits import AuthenticatedTeam
from .schemas import EvalRunRequest

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/evals", tags=["evaluations"])


def _run_summary(run: EvalRun) -> dict[str, Any]:
    return {
        "id": str(run.id),
        "name": run.name,
        "status": run.status,
        "results": run.results,
        "created_at": run.created_at.isoformat(),
        "completed_at": run.completed_at.isoformat() if run.completed_at else None,
    }


@router.post("/run", status_code=status.HTTP_202_ACCEPTED)
async def start_eval_run(
    body: EvalRunRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    authenticated: Annotated[AuthenticatedTeam, Depends(get_team)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    authorization: Annotated[str | None, Header()] = None,
) -> dict[str, Any]:
    version_order = (body.v1, body.v2)
    versions = set(version_order)
    try:
        prompts = await session.scalars(
            select(Prompt).where(
                Prompt.team_id == authenticated.team.id,
                Prompt.name == body.slug,
                Prompt.version.in_(versions),
            )
        )
        prompts_by_version = {prompt.version: prompt for prompt in prompts}
        if versions.difference(prompts_by_version):
            raise HTTPException(
                status_code=404, detail="One or both prompt versions were not found"
            )

        run = EvalRun(
            team_id=authenticated.team.id,
            name=f"{body.slug}:v{body.v1}-v{body.v2}",
            status="pending",
            config={
                "slug": body.slug,
                "versions": {
                    str(version): prompts_by_version[version].content
                    for version in version_order
                },
                "dataset": [
                    {
                        "input": redact_pii(item.input),
                        "expected_output": redact_pii(item.expected_output),
                        **(
                            {"variables": redact_pii(item.variables)}
                            if item.variables is not None
                            else {}
                        ),
                    }
                    for item in body.dataset
                ],
            },
        )
        session.add(run)
        await session.flush()
        await session.commit()
    except HTTPException:
        await session.rollback()
        raise
    except SQLAlchemyError as error:
        await session.rollback()
        logger.exception("Could not create evaluation run")
        raise HTTPException(
            status_code=503, detail="Evaluation storage is unavailable"
        ) from error

    scheme, separator, bearer_token = (authorization or "").partition(" ")
    if not separator or scheme.lower() != "bearer" or not bearer_token.strip():
        bearer_token = None
    background_tasks.add_task(
        process_eval_run,
        run.id,
        request.app.state.session_factory,
        app=request.app,
        bearer_token=bearer_token.strip() if bearer_token else None,
    )
    return {"id": str(run.id), "status": run.status}


@router.get("")
async def list_eval_runs(
    authenticated: Annotated[AuthenticatedTeam, Depends(get_team)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    limit: Annotated[int, Query(ge=1, le=50)] = 10,
) -> dict[str, Any]:
    try:
        runs = await session.scalars(
            select(EvalRun)
            .where(EvalRun.team_id == authenticated.team.id)
            .order_by(EvalRun.created_at.desc())
            .limit(limit)
        )
        records = runs.all()
    except SQLAlchemyError as error:
        logger.exception("Could not list evaluation runs")
        raise HTTPException(
            status_code=503, detail="Evaluation storage is unavailable"
        ) from error
    return {"runs": [_run_summary(run) for run in records]}


@router.get("/{run_id}")
async def get_eval_run(
    run_id: uuid.UUID,
    authenticated: Annotated[AuthenticatedTeam, Depends(get_team)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    try:
        run = await session.scalar(
            select(EvalRun).where(
                EvalRun.id == run_id,
                EvalRun.team_id == authenticated.team.id,
            )
        )
    except SQLAlchemyError as error:
        logger.exception("Could not fetch evaluation run")
        raise HTTPException(
            status_code=503, detail="Evaluation storage is unavailable"
        ) from error
    if run is None:
        raise HTTPException(status_code=404, detail="Evaluation run not found")
    return _run_summary(run)
