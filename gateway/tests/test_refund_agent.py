import asyncio
import json
from types import SimpleNamespace
from typing import Any

from gateway import refund_agent


class FakeRawResponse:
    def __init__(self, request_id: str, message: Any) -> None:
        self.headers = {"x-request-id": request_id}
        self.message = message

    def parse(self) -> Any:
        return SimpleNamespace(choices=[SimpleNamespace(message=self.message)])


def _assistant_message(content: str, tool_calls: list[Any] | None = None) -> Any:
    calls = tool_calls or []
    return SimpleNamespace(
        content=content,
        tool_calls=calls,
        model_dump=lambda **_kwargs: {
            "role": "assistant",
            "content": content,
            "tool_calls": calls,
        },
    )


def test_refund_agent_calls_gateway_then_executes_tools(monkeypatch: Any) -> None:
    calls: list[dict[str, Any]] = []
    response_messages = [
        _assistant_message(
            "",
            [
                SimpleNamespace(
                    id="call-1",
                    function=SimpleNamespace(
                        name="lookup_order",
                        arguments=json.dumps({"order_id": "ORD-1001"}),
                    ),
                )
            ],
        ),
        _assistant_message("Order ORD-1001 is eligible."),
    ]

    class FakeClient:
        def __init__(self, **kwargs: Any) -> None:
            calls.append({"client": kwargs})
            self.chat = SimpleNamespace(
                completions=SimpleNamespace(
                    with_raw_response=SimpleNamespace(create=self.create)
                )
            )

        async def create(self, **kwargs: Any) -> FakeRawResponse:
            calls.append({"request": kwargs})
            message = response_messages.pop(0)
            return FakeRawResponse(f"trace-{len(calls)}", message)

        async def close(self) -> None:
            return None

    async def fake_execute_order_tool(
        _session_factory: Any, name: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        calls.append({"tool": name, "arguments": arguments})
        return {"found": True, "order_id": arguments["order_id"]}

    monkeypatch.setattr(refund_agent, "AsyncOpenAI", FakeClient)
    monkeypatch.setattr(refund_agent, "execute_order_tool", fake_execute_order_tool)

    result = asyncio.run(
        refund_agent.run_refund_agent(
            "Please check ORD-1001",
            "tomato-test-key",
            "https://tomato.example.vercel.app/v1",
            session_factory=object(),
        )
    )

    assert calls[0]["client"]["base_url"] == "https://tomato.example.vercel.app/v1"
    assert calls[0]["client"]["api_key"] == "tomato-test-key"
    assert calls[1]["request"]["tools"] == refund_agent.TOOLS
    assert calls[2] == {
        "tool": "lookup_order",
        "arguments": {"order_id": "ORD-1001"},
    }
    assert result["assistant_response"] == "Order ORD-1001 is eligible."
    assert result["tool_calls"][0]["result"]["found"] is True
    assert len(result["trace_ids"]) == 2
