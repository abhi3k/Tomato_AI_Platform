import logging
import re
from collections.abc import Mapping
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from .api_dependencies import get_team
from .db.models import Prompt
from .db.session import get_db_session
from .limits import AuthenticatedTeam
from .schemas import (
    PromptCreateRequest,
    PromptRenderRequest,
    PromptRenderResponse,
    PromptResponse,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/prompts", tags=["prompts"])
_PROMPT_VARIABLE = re.compile(r"\{\{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\}\}")


def extract_prompt_variables(content: str) -> list[str]:
    return list(
        dict.fromkeys(
            match.group(1) for match in _PROMPT_VARIABLE.finditer(content)
        )
    )


def render_prompt_template(
    content: str, variables: Mapping[str, Any] | None
) -> str:
    values = variables or {}
    required = extract_prompt_variables(content)
    missing = [name for name in required if name not in values]
    if missing:
        raise ValueError(
            f"Missing required prompt variables: {', '.join(missing)}"
        )
    return _PROMPT_VARIABLE.sub(
        lambda match: str(values[match.group(1)]), content
    )


def _prompt_response(prompt: Prompt) -> PromptResponse:
    return PromptResponse(
        slug=prompt.name,
        version=prompt.version,
        content=prompt.content,
        active=prompt.active,
        variables=extract_prompt_variables(prompt.content),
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


@router.post("/{slug}/render", response_model=PromptRenderResponse)
async def render_prompt(
    slug: str,
    body: PromptRenderRequest,
    authenticated: Annotated[AuthenticatedTeam, Depends(get_team)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> PromptRenderResponse:
    statement = select(Prompt).where(
        Prompt.team_id == authenticated.team.id,
        Prompt.name == slug,
    )
    if body.version is None:
        statement = statement.where(Prompt.active.is_(True))
    else:
        statement = statement.where(Prompt.version == body.version)
    try:
        prompt = await session.scalar(statement)
    except SQLAlchemyError as error:
        logger.exception("Could not fetch prompt for rendering")
        raise HTTPException(
            status_code=503, detail="Prompt storage is unavailable"
        ) from error
    if prompt is None:
        raise HTTPException(status_code=404, detail="Prompt not found")
    try:
        rendered_content = render_prompt_template(prompt.content, body.variables)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return PromptRenderResponse(
        slug=prompt.name,
        version=prompt.version,
        rendered_content=rendered_content,
    )
