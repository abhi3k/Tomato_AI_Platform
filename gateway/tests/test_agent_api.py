from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

from fastapi import HTTPException
from fastapi.testclient import TestClient

from gateway import agent_api
from gateway.db.session import get_db_session
from gateway.main import app


def test_agent_chat_uses_the_incoming_public_origin(monkeypatch: Any) -> None:
    @asynccontextmanager
    async def no_lifespan(application: Any):
        yield

    called: dict[str, Any] = {}

    async def fake_run_refund_agent(
        message: str, api_key: str, base_url: str, *, session_factory: Any
    ) -> dict[str, Any]:
        called.update(
            message=message,
            api_key=api_key,
            base_url=base_url,
            session_factory=session_factory,
        )
        return {
            "assistant_response": "Refund checked.",
            "tool_calls": [],
            "execution_log": [],
            "trace_ids": [],
        }

    monkeypatch.setattr(app.router, "lifespan_context", no_lifespan)
    monkeypatch.setattr(agent_api, "run_refund_agent", fake_run_refund_agent)

    async def fake_authenticate_api_key(key: str, _session: Any) -> Any:
        if key != "tomato-test-key":
            raise HTTPException(status_code=401, detail="Invalid API key")
        return SimpleNamespace(team=team, api_key=SimpleNamespace())

    monkeypatch.setattr(agent_api, "authenticate_api_key", fake_authenticate_api_key)
    api_key = "tomato-test-key"
    message = "Check ORD-1001; phone 9876543210; PAN ABCDE1234F"
    team = SimpleNamespace(id="team-1")
    session_factory = object()
    session = object()
    app.state.session_factory = session_factory
    app.dependency_overrides[get_db_session] = lambda: session

    try:
        with TestClient(app) as client:
            response = client.post(
                "/api/agent/chat",
                headers={
                    "x-forwarded-host": "tomato.example.vercel.app",
                    "x-forwarded-proto": "https",
                },
                json={"message": message, "api_key": api_key},
            )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json()["assistant_response"] == "Refund checked."
    assert response.json()["redacted_request"] == (
        "Check ORD-1001; phone [REDACTED_PHONE]; PAN [REDACTED_PAN]"
    )
    assert called == {
        "message": message,
        "api_key": api_key,
        "base_url": "https://tomato.example.vercel.app/v1",
        "session_factory": session_factory,
    }


def test_agent_chat_rejects_invalid_body_api_key(monkeypatch: Any) -> None:
    @asynccontextmanager
    async def no_lifespan(application: Any):
        yield

    monkeypatch.setattr(app.router, "lifespan_context", no_lifespan)

    async def reject_api_key(_api_key: str, _session: Any) -> Any:
        raise HTTPException(status_code=401, detail="Invalid API key")

    monkeypatch.setattr(agent_api, "authenticate_api_key", reject_api_key)
    app.state.session_factory = object()
    app.dependency_overrides[get_db_session] = lambda: object()

    try:
        with TestClient(app) as client:
            response = client.post(
                "/api/agent/chat",
                json={"message": "Check ORD-1001", "api_key": "bad-key"},
            )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 401
