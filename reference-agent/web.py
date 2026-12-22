import logging
import os
import threading
import uuid
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from openai import APIConnectionError, APIStatusError
from pydantic import BaseModel, Field

from agent import SupportAgent
from orders import DEFAULT_DB_PATH, OrderStore

logger = logging.getLogger("reference-agent")
app = FastAPI(title="Tomato Customer Support Demo")
_sessions: dict[str, SupportAgent] = {}
_sessions_lock = threading.Lock()
_index_html = Path(__file__).with_name("index.html")
_orders = OrderStore(DEFAULT_DB_PATH)


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    session_id: str | None = None


def _get_session(session_id: str | None) -> tuple[str, SupportAgent]:
    key = os.getenv("TOMATO_API_KEY", "")
    if not key:
        raise HTTPException(
            status_code=503,
            detail="Configure TOMATO_API_KEY with a team API key before chatting.",
        )
    session_id = session_id or str(uuid.uuid4())
    with _sessions_lock:
        agent = _sessions.get(session_id)
        if agent is None:
            agent = SupportAgent(api_key=key, orders=_orders)
            _sessions[session_id] = agent
    return session_id, agent


@app.get("/", response_class=HTMLResponse)
async def home() -> HTMLResponse:
    return HTMLResponse(_index_html.read_text(encoding="utf-8"))


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/chat")
def chat(body: ChatRequest) -> dict[str, Any]:
    session_id, agent = _get_session(body.session_id)
    try:
        reply = agent.reply(body.message)
    except (APIConnectionError, APIStatusError) as error:
        logger.exception("Gateway chat request failed")
        raise HTTPException(
            status_code=502, detail="The Tomato gateway could not complete the request"
        ) from error
    except (RuntimeError, ValueError) as error:
        logger.exception("Customer support agent could not complete the request")
        raise HTTPException(status_code=502, detail=str(error)) from error
    return {
        "session_id": session_id,
        "message": reply.message,
        "trace_ids": reply.trace_ids,
        "tool_calls": [event["name"] for event in reply.tool_events],
        "tool_turns": reply.turns,
    }


@app.on_event("shutdown")
def close_sessions() -> None:
    with _sessions_lock:
        for agent in _sessions.values():
            agent.close()
        _sessions.clear()
