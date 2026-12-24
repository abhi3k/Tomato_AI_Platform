import json
import os
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

BASE_URL = os.getenv("GATEWAY_BASE_URL", "http://localhost:8000/v1")


@dataclass
class AgentReply:
    message: str
    trace_ids: list[str]
    tool_events: list[dict[str, Any]]
    turns: list[dict[str, Any]]


def _gateway_root(base_url: str) -> str:
    parsed = urllib.parse.urlsplit(base_url)
    path = parsed.path.rstrip("/")
    if path.endswith("/v1"):
        path = path[:-3]
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


class SupportAgent:
    """Synchronous CLI adapter for the gateway-hosted async refund agent."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
    ) -> None:
        self.api_key = api_key if api_key is not None else os.getenv("TOMATO_API_KEY", "")
        if not self.api_key:
            raise ValueError("Set TOMATO_API_KEY to a team API key")
        self.base_url = base_url or os.getenv("GATEWAY_BASE_URL", BASE_URL)
        self.timeout = float(os.getenv("AGENT_TIMEOUT_SECONDS", "55"))

    def _request(self, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        request = urllib.request.Request(
            f"{_gateway_root(self.base_url)}{path}",
            data=body,
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
            method="POST" if payload is not None else "GET",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as error:
            try:
                detail = json.loads(error.read()).get("detail", "Gateway request failed")
            except (json.JSONDecodeError, AttributeError):
                detail = "Gateway request failed"
            raise RuntimeError(f"Gateway returned HTTP {error.code}: {detail}") from error

    def reply(self, user_message: str) -> AgentReply:
        if not user_message.strip():
            raise ValueError("Message cannot be empty")
        result = self._request(
            "/api/agent/chat",
            {"message": user_message, "api_key": self.api_key},
        )
        return AgentReply(
            message=result.get("assistant_response") or result.get("message") or "",
            trace_ids=result.get("trace_ids") or [],
            tool_events=result.get("tool_calls") or [],
            turns=[
                step
                for step in result.get("execution_log") or []
                if step.get("type") == "gateway_response"
            ],
        )

    def reset_orders(self) -> dict[str, Any]:
        return self._request("/api/agent/reset", {})

    def close(self) -> None:
        return None
