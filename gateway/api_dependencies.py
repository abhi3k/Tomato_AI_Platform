import logging
from datetime import datetime, timezone
from typing import Annotated

from asyncpg.exceptions import InvalidCachedStatementError
from fastapi import Depends, Header, HTTPException, Request
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from .db.models import ApiKey, Team
from .db.session import get_db_session
from .limits import AuthenticatedTeam
from .security import hash_api_key

logger = logging.getLogger(__name__)


async def get_team(
    authorization: Annotated[str | None, Header()] = None,
    session: AsyncSession = Depends(get_db_session),
) -> AuthenticatedTeam:
    scheme, separator, api_key = (authorization or "").partition(" ")
    if not separator or scheme.lower() != "bearer" or not api_key.strip():
        raise HTTPException(status_code=401, detail="A valid bearer API key is required")

    return await authenticate_api_key(api_key.strip(), session)


async def authenticate_api_key(
    api_key: str, session: AsyncSession
) -> AuthenticatedTeam:
    statement = (
        select(Team, ApiKey)
        .join(ApiKey, ApiKey.team_id == Team.id)
        .where(ApiKey.key_hash == hash_api_key(api_key.strip()))
        .where(
            (ApiKey.expires_at.is_(None))
            | (ApiKey.expires_at > datetime.now(timezone.utc))
        )
    )
    try:
        result = await session.execute(statement)
    except DBAPIError as error:
        if not (
            isinstance(error.orig, InvalidCachedStatementError)
            or isinstance(error.orig.__cause__, InvalidCachedStatementError)
        ):
            raise
        logger.warning("Retrying API-key lookup after a stale asyncpg plan")
        await session.rollback()
        engine = session.bind
        if engine is None:
            raise RuntimeError(
                "API-key authentication session has no bound async database engine"
            )
        await engine.dispose()
        result = await session.execute(statement)
    row = result.one_or_none()
    if row is None:
        raise HTTPException(status_code=401, detail="Invalid or expired API key")
    return AuthenticatedTeam(team=row[0], api_key=row[1])


def get_redis(request: Request) -> Redis:
    return request.app.state.redis
