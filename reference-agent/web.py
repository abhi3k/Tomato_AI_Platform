import os
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

app = FastAPI(title="Tomato Customer Support Demo")
_index_html = Path(__file__).with_name("index.html")


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=4000)


def _gateway_root() -> str:
    base_url = os.getenv("GATEWAY_BASE_URL", "http://localhost:8000/v1").rstrip("/")
    return base_url[:-3] if base_url.endswith("/v1") else base_url


@app.get("/", response_class=HTMLResponse)
async def home() -> HTMLResponse:
    return HTMLResponse(_index_html.read_text(encoding="utf-8"))


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/chat")
async def chat(body: ChatRequest) -> dict[str, Any]:
    api_key = os.getenv("TOMATO_API_KEY", "")
    if not api_key:
        raise HTTPException(
            status_code=503,
            detail="Configure TOMATO_API_KEY with a team API key before chatting.",
        )
    try:
        async with httpx.AsyncClient(timeout=55) as client:
            response = await client.post(
                f"{_gateway_root()}/api/agent/chat",
                headers={"Authorization": f"Bearer {api_key}"},
                json={"message": body.message, "api_key": api_key},
            )
            response.raise_for_status()
    except httpx.HTTPStatusError as error:
        detail = error.response.json().get("detail", "Gateway request failed")
        raise HTTPException(status_code=error.response.status_code, detail=detail) from error
    except httpx.HTTPError as error:
        raise HTTPException(
            status_code=502, detail="The Tomato gateway could not complete the request"
        ) from error
    return response.json()
