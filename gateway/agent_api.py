import logging
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from openai import APIError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from .api_dependencies import authenticate_api_key, get_team
from .db.session import get_db_session
from .guardrails import redact_pii
from .limits import AuthenticatedTeam
from .orders import list_orders, reset_orders
from .refund_agent import run_refund_agent
from .schemas import AgentChatRequest

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/agent", tags=["reference agent"])


def _public_origin(request: Request) -> str:
    host = request.headers.get("x-forwarded-host", "").split(",", 1)[0].strip()
    scheme = request.headers.get("x-forwarded-proto", "").split(",", 1)[0].strip()
    if not host:
        host = request.url.netloc or "localhost:8000"
    if not scheme:
        scheme = request.url.scheme or "http"
    return f"{scheme}://{host}"


@router.get("/orders")
async def get_orders(
    _authenticated: Annotated[AuthenticatedTeam, Depends(get_team)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    try:
        return {"orders": await list_orders(session)}
    except SQLAlchemyError as error:
        logger.exception("Could not list reference-agent orders")
        raise HTTPException(status_code=503, detail="Order storage is unavailable") from error


@router.post("/reset")
async def reset_demo_orders(
    request: Request,
    _authenticated: Annotated[AuthenticatedTeam, Depends(get_team)],
) -> dict[str, Any]:
    try:
        await reset_orders(request.app.state.session_factory)
        async with request.app.state.session_factory() as session:
            orders = await list_orders(session)
    except SQLAlchemyError as error:
        logger.exception("Could not reset reference-agent orders")
        raise HTTPException(status_code=503, detail="Order storage is unavailable") from error
    return {"reset": True, "orders": orders}


@router.post("/chat")
async def chat_with_agent(
    body: AgentChatRequest,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    await authenticate_api_key(body.api_key.strip(), session)
    try:
        result = await run_refund_agent(
            body.message,
            body.api_key.strip(),
            f"{_public_origin(request)}/v1",
            session_factory=request.app.state.session_factory,
        )
        return {**result, "redacted_request": redact_pii(body.message)}
    except SQLAlchemyError as error:
        logger.exception("Reference-agent order operation failed")
        raise HTTPException(status_code=503, detail="Order storage is unavailable") from error
    except TimeoutError as error:
        raise HTTPException(
            status_code=504, detail="The refund agent exceeded its execution time limit"
        ) from error
    except (APIError, RuntimeError, ValueError) as error:
        logger.exception("Reference agent could not complete the request")
        raise HTTPException(
            status_code=502,
            detail="The reference agent could not complete the request",
        ) from error


