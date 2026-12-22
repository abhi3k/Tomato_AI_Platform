import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from .api_dependencies import get_team
from .db.models import Prompt
from .db.session import get_db_session
from .limits import AuthenticatedTeam
from .schemas import PromptCreateRequest, PromptResponse

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/prompts", tags=["prompts"])


def _prompt_response(prompt: Prompt) -> PromptResponse:
    return PromptResponse(
        slug=prompt.name,
        version=prompt.version,
        content=prompt.content,
        active=prompt.active,
    )


@router.post("", response_model=PromptResponse, status_code=201)
async def create_prompt(
    body: PromptCreateRequest,
    authenticated: Annotated[AuthenticatedTeam, Depends(get_team)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> PromptResponse:
    try:
        latest_version = await session.scalar(
            select(func.max(Prompt.version)).where(
                Prompt.team_id == authenticated.team.id,
                Prompt.name == body.slug,
            )
        )
        active_prompt = await session.scalar(
            select(Prompt.id).where(
                Prompt.team_id == authenticated.team.id,
                Prompt.name == body.slug,
                Prompt.active.is_(True),
            )
        )
        prompt = Prompt(
            team_id=authenticated.team.id,
            name=body.slug,
            content=body.content,
            version=(latest_version or 0) + 1,
            active=active_prompt is None,
        )
        session.add(prompt)
        await session.flush()
        await session.commit()
    except IntegrityError as error:
        await session.rollback()
        raise HTTPException(
            status_code=409,
            detail="A prompt version was created concurrently; retry the request",
        ) from error
    except SQLAlchemyError as error:
        await session.rollback()
        logger.exception("Could not create prompt version")
        raise HTTPException(status_code=503, detail="Prompt storage is unavailable") from error
    return _prompt_response(prompt)


@router.post("/{slug}/promote/{version}", response_model=PromptResponse)
async def promote_prompt(
    slug: str,
    version: int,
    authenticated: Annotated[AuthenticatedTeam, Depends(get_team)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> PromptResponse:
    if version < 1:
        raise HTTPException(status_code=422, detail="Prompt version must be positive")
    try:
        prompt = await session.scalar(
            select(Prompt).where(
                Prompt.team_id == authenticated.team.id,
                Prompt.name == slug,
                Prompt.version == version,
            )
        )
        if prompt is None:
            raise HTTPException(status_code=404, detail="Prompt version not found")
        await session.execute(
            update(Prompt)
            .where(
                Prompt.team_id == authenticated.team.id,
                Prompt.name == slug,
                Prompt.active.is_(True),
            )
            .values(active=False)
        )
        prompt.active = True
        await session.commit()
    except HTTPException:
        await session.rollback()
        raise
    except IntegrityError as error:
        await session.rollback()
        raise HTTPException(
            status_code=409, detail="Could not promote prompt version"
        ) from error
    except SQLAlchemyError as error:
        await session.rollback()
        logger.exception("Could not promote prompt version")
        raise HTTPException(status_code=503, detail="Prompt storage is unavailable") from error
    return _prompt_response(prompt)


@router.get("/{slug}/active", response_model=PromptResponse)
async def get_active_prompt(
    slug: str,
    authenticated: Annotated[AuthenticatedTeam, Depends(get_team)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> PromptResponse:
    try:
        prompt = await session.scalar(
            select(Prompt).where(
                Prompt.team_id == authenticated.team.id,
                Prompt.name == slug,
                Prompt.active.is_(True),
            )
        )
    except SQLAlchemyError as error:
        logger.exception("Could not fetch active prompt")
        raise HTTPException(status_code=503, detail="Prompt storage is unavailable") from error
    if prompt is None:
        raise HTTPException(status_code=404, detail="Active prompt not found")
    return _prompt_response(prompt)
