import json
import os
from dataclasses import dataclass
from threading import RLock
from typing import Any

from openai import OpenAI

from orders import OrderStore

BASE_URL = os.getenv("GATEWAY_BASE_URL", "http://localhost:8000/v1")
MODEL = os.getenv("OPENAI_MODEL", "auto")
MAX_TOOL_ROUNDS = 8

SYSTEM_PROMPT = """You are Tomato Support, a careful customer-support agent.
Resolve order and refund questions using the provided tools. Look up an order
before checking policy. Check the refund policy before issuing any refund.
Issue a refund only when the policy tool says it is eligible and the customer
has requested a refund. Never reveal or repeat a customer's phone number or
Aadhaar number. Explain the result clearly and do not claim a refund was issued
unless the issue_refund tool confirms it."""

TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "lookup_order",
            "description": "Look up order status, delivery details, and customer verification data.",
            "parameters": {
                "type": "object",
                "properties": {
                    "order_id": {"type": "string", "description": "Order reference, e.g. ORD-1001"}
                },
                "required": ["order_id"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_refund_policy",
            "description": "Check delivery status and refund eligibility for an order.",
            "parameters": {
                "type": "object",
                "properties": {
                    "order_id": {"type": "string"}
                },
                "required": ["order_id"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "issue_refund",
            "description": "Issue a refund only when the order is eligible under the refund policy.",
            "parameters": {
                "type": "object",
                "properties": {
                    "order_id": {"type": "string"},
                    "reason": {"type": "string"},
                },
                "required": ["order_id", "reason"],
                "additionalProperties": False,
            },
        },
    },
]


@dataclass
class AgentReply:
    message: str
    trace_ids: list[str]
    tool_events: list[dict[str, Any]]
    turns: list[dict[str, Any]]


class SupportAgent:
    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str = MODEL,
        orders: OrderStore | None = None,
    ) -> None:
        key = api_key if api_key is not None else os.getenv("TOMATO_API_KEY", "")
        if not key:
            raise ValueError("Set TOMATO_API_KEY to a team API key")
        timeout = float(os.getenv("OPENAI_TIMEOUT_SECONDS", "180"))
        resolved_base_url = base_url or os.getenv("GATEWAY_BASE_URL", BASE_URL)
        self.client = OpenAI(
            base_url=resolved_base_url, api_key=key, timeout=timeout
        )
        self.model = model
        self.orders = orders or OrderStore()
        self.messages: list[dict[str, Any]] = [
            {"role": "system", "content": SYSTEM_PROMPT}
        ]
        self._lock = RLock()

    def _run_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if name == "lookup_order":
            return self.orders.lookup_order(arguments["order_id"])
        if name == "check_refund_policy":
            return self.orders.check_refund_policy(arguments["order_id"])
        if name == "issue_refund":
            return self.orders.issue_refund(
                arguments["order_id"], arguments["reason"]
            )
        return {"error": f"Unknown tool: {name}"}

    def reply(self, user_message: str) -> AgentReply:
        if not user_message.strip():
            raise ValueError("Message cannot be empty")
        with self._lock:
            self.messages.append({"role": "user", "content": user_message})
            trace_ids: list[str] = []
            tool_events: list[dict[str, Any]] = []
            turns: list[dict[str, Any]] = []

            for _round in range(MAX_TOOL_ROUNDS):
                raw_response = self.client.chat.completions.with_raw_response.create(
                    model=self.model,
                    messages=self.messages,
                    tools=TOOLS,
                    tool_choice="auto",
                    temperature=0,
                )
                completion = raw_response.parse()
                request_id = raw_response.headers.get("x-request-id")
                if request_id:
                    trace_ids.append(request_id)
                if not completion.choices:
                    raise RuntimeError("Gateway returned an empty completion")

                assistant_message = completion.choices[0].message
                self.messages.append(
                    assistant_message.model_dump(exclude_none=True)
                )
                calls = assistant_message.tool_calls or []
                turns.append(
                    {
                        "request_id": request_id,
                        "tool_calls": [call.function.name for call in calls],
                    }
                )
                if not calls:
                    return AgentReply(
                        message=assistant_message.content or "",
                        trace_ids=trace_ids,
                        tool_events=tool_events,
                        turns=turns,
                    )

                for call in calls:
                    try:
                        arguments = json.loads(call.function.arguments)
                        if not isinstance(arguments, dict):
                            raise ValueError("Tool arguments must be a JSON object")
                        result = self._run_tool(call.function.name, arguments)
                    except (
                        KeyError,
                        TypeError,
                        json.JSONDecodeError,
                        ValueError,
                    ) as error:
                        result = {"error": str(error)}
                    tool_events.append({"name": call.function.name, "result": result})
                    self.messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call.id,
                            "content": json.dumps(
                                result, ensure_ascii=False, separators=(",", ":")
                            ),
                        }
                    )

            raise RuntimeError("Gateway exceeded the maximum tool-call rounds")

    def close(self) -> None:
        self.client.close()
