import asyncio
import json
import os
from typing import Any

from openai import AsyncOpenAI
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .db.session import create_database_engine
from .guardrails import redact_pii
from .orders import execute_order_tool

MAX_TOOL_ROUNDS = 8
MODEL = os.getenv("OPENAI_MODEL", "auto")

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
            "description": "Look up order status, delivery details, and product information.",
            "parameters": {
                "type": "object",
                "properties": {
                    "order_id": {
                        "type": "string",
                        "description": "Order reference, e.g. ORD-1001",
                    }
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
                "properties": {"order_id": {"type": "string"}},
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


async def _run_conversation(
    client: AsyncOpenAI,
    user_message: str,
    session_factory: async_sessionmaker[AsyncSession],
) -> dict[str, Any]:
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_message},
    ]
    trace_ids: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    execution_log: list[dict[str, Any]] = []
    for _ in range(MAX_TOOL_ROUNDS):
        raw_response = await client.chat.completions.with_raw_response.create(
            model=MODEL,
            messages=messages,
            tools=TOOLS,
            tool_choice="auto",
            temperature=0,
        )
        request_id = raw_response.headers.get("x-request-id")
        if request_id:
            trace_ids.append(request_id)
        completion = raw_response.parse()
        if not completion.choices:
            raise RuntimeError("Gateway returned an empty completion")

        assistant_message = completion.choices[0].message
        messages.append(assistant_message.model_dump(exclude_none=True))
        calls = assistant_message.tool_calls or []
        execution_log.append(
            {
                "step": len(execution_log) + 1,
                "type": "gateway_response",
                "request_id": request_id,
                "tool_calls": [call.function.name for call in calls],
            }
        )
        if not calls:
            return {
                "message": assistant_message.content or "",
                "assistant_response": assistant_message.content or "",
                "tool_calls": tool_calls,
                "execution_log": execution_log,
                "trace_ids": trace_ids,
            }

        for call in calls:
            arguments: dict[str, Any] = {}
            try:
                parsed_arguments = json.loads(call.function.arguments)
                if not isinstance(parsed_arguments, dict):
                    raise ValueError("Tool arguments must be a JSON object")
                arguments = parsed_arguments
                result = await execute_order_tool(
                    session_factory, call.function.name, arguments
                )
            except (KeyError, TypeError, json.JSONDecodeError, ValueError) as error:
                result = {"error": str(error)}

            tool_event = {
                "name": call.function.name,
                "arguments": redact_pii(arguments),
                "result": redact_pii(result),
            }
            tool_calls.append(tool_event)
            execution_log.append(
                {
                    "step": len(execution_log) + 1,
                    "type": "tool_execution",
                    **tool_event,
                }
            )
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call.id,
                    "content": json.dumps(
                        result, ensure_ascii=False, separators=(",", ":")
                    ),
                }
            )

    raise RuntimeError("Gateway exceeded the maximum tool-call rounds")


async def run_refund_agent(
    user_message: str,
    api_key: str,
    gateway_base_url: str,
    *,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> dict[str, Any]:
    if not user_message.strip():
        raise ValueError("Message cannot be empty")
    if not api_key.strip():
        raise ValueError("A team API key is required")
    if not gateway_base_url.strip():
        raise ValueError("A gateway base URL is required")

    engine = None
    if session_factory is None:
        engine = create_database_engine()
        session_factory = async_sessionmaker(engine, expire_on_commit=False)

    timeout_seconds = float(os.getenv("AGENT_TIMEOUT_SECONDS", "50"))
    client = AsyncOpenAI(
        base_url=gateway_base_url.rstrip("/"),
        api_key=api_key,
        timeout=timeout_seconds,
        max_retries=0,
    )
    try:
        return await asyncio.wait_for(
            _run_conversation(client, user_message, session_factory),
            timeout=timeout_seconds,
        )
    finally:
        await client.close()
        if engine is not None:
            await engine.dispose()
