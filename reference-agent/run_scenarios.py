import argparse
import json
import os
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from agent import SupportAgent
from orders import OrderStore


SCENARIOS = [
    {
        "name": "eligible refund with PII",
        "message": (
            "I received order ORD-1001 five days ago and would like a refund. "
            "My phone number is 9876543210 and my Aadhaar number is "
            "1234 5678 9012. Please check the rules and refund it if eligible."
        ),
        "eligible": True,
    },
    {
        "name": "refund window expired",
        "message": (
            "Please refund order ORD-1002. It was delivered about six weeks ago."
        ),
        "eligible": False,
    },
    {
        "name": "order not delivered",
        "message": (
            "I want a refund for order ORD-1003, which is still on its way."
        ),
        "eligible": False,
    },
]


def _gateway_root(base_url: str) -> str:
    parsed = urllib.parse.urlsplit(base_url)
    path = parsed.path.rstrip("/")
    if path.endswith("/v1"):
        path = path[:-3]
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def _fetch_traces(base_url: str, api_key: str) -> list[dict[str, Any]]:
    url = f"{_gateway_root(base_url)}/api/traces?limit=100"
    request = urllib.request.Request(
        url,
        headers={"Authorization": f"Bearer {api_key}"},
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        payload = json.loads(response.read())
    return payload["traces"]


def _contains_tool_calls(value: Any) -> bool:
    if isinstance(value, dict):
        if value.get("tool_calls"):
            return True
        return any(_contains_tool_calls(item) for item in value.values())
    if isinstance(value, list):
        return any(_contains_tool_calls(item) for item in value)
    return False


def run_scenarios(
    *,
    api_key: str,
    base_url: str,
    model: str,
    db_path: Path,
    timeout_seconds: int = 45,
) -> dict[str, Any]:
    store = OrderStore(db_path)
    all_trace_ids: set[str] = set()
    tool_call_turns: dict[str, list[str]] = {}
    eligible_outcome: dict[str, Any] | None = None

    for scenario in SCENARIOS:
        agent = SupportAgent(
            api_key=api_key,
            base_url=base_url,
            model=model,
            orders=store,
        )
        try:
            reply = agent.reply(scenario["message"])
        finally:
            agent.close()

        all_trace_ids.update(reply.trace_ids)
        for turn in reply.turns:
            if turn["tool_calls"] and turn["request_id"]:
                tool_call_turns[turn["request_id"]] = turn["tool_calls"]
        policy_checks = [
            event["result"]
            for event in reply.tool_events
            if event["name"] == "check_refund_policy"
        ]
        if not policy_checks:
            raise AssertionError(f"{scenario['name']} did not check refund eligibility")
        observed_eligibility = bool(policy_checks[-1].get("eligible"))
        if observed_eligibility != scenario["eligible"]:
            raise AssertionError(
                f"{scenario['name']} expected eligible={scenario['eligible']}, "
                f"received eligible={observed_eligibility}"
            )

        refund_results = [
            event["result"]
            for event in reply.tool_events
            if event["name"] == "issue_refund"
        ]
        if scenario["eligible"]:
            eligible_outcome = next(
                (result for result in refund_results if result.get("issued")), None
            )
            if eligible_outcome is None:
                raise AssertionError("Eligible scenario did not issue its refund")
        elif any(result.get("issued") for result in refund_results):
            raise AssertionError(f"{scenario['name']} issued an ineligible refund")

        print(
            f"{scenario['name']}: policy={observed_eligibility}, "
            f"tools={','.join(event['name'] for event in reply.tool_events) or 'none'}, "
            f"gateway_turns={len(reply.trace_ids)}"
        )

    if not all_trace_ids:
        raise AssertionError("The OpenAI SDK did not return any gateway request IDs")

    deadline = time.monotonic() + timeout_seconds
    traces_by_id: dict[str, dict[str, Any]] = {}
    while time.monotonic() < deadline:
        traces = _fetch_traces(base_url, api_key)
        traces_by_id = {trace["request_id"]: trace for trace in traces}
        if all_trace_ids.issubset(traces_by_id):
            break
        time.sleep(1)
    missing = all_trace_ids.difference(traces_by_id)
    if missing:
        raise AssertionError(f"Trace worker did not persist request IDs: {sorted(missing)}")

    for request_id, expected_tools in tool_call_turns.items():
        trace = traces_by_id[request_id]
        if not _contains_tool_calls(trace["response"]):
            raise AssertionError(
                f"Tool-call turn {request_id} is missing from its stored trace"
            )
        if not all(
            f'"name":"{tool_name}"' in json.dumps(trace["response"], separators=(",", ":"))
            for tool_name in expected_tools
        ):
            raise AssertionError(f"Stored tool names do not match trace {request_id}")

    pii_traces = [
        json.dumps(
            {
                "request": traces_by_id[request_id]["request"],
                "response": traces_by_id[request_id]["response"],
            },
            ensure_ascii=False,
        )
        for request_id in all_trace_ids
    ]
    joined_pii_traces = "\n".join(pii_traces)
    for raw_value in ("9876543210", "1234 5678 9012", "123456789012"):
        if raw_value in joined_pii_traces:
            raise AssertionError(f"PII value {raw_value!r} leaked into stored traces")
    if "[REDACTED_PHONE]" not in joined_pii_traces:
        raise AssertionError("Phone number redaction marker was not found in traces")
    if "[REDACTED_AADHAAR]" not in joined_pii_traces:
        raise AssertionError("Aadhaar redaction marker was not found in traces")

    return {
        "trace_count": len(all_trace_ids),
        "tool_call_turn_count": len(tool_call_turns),
        "refund_id": eligible_outcome["refund_id"] if eligible_outcome else None,
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run refund scenarios and verify gateway traces"
    )
    parser.add_argument(
        "--base-url",
        default=os.getenv("GATEWAY_BASE_URL", "http://localhost:8000/v1"),
    )
    parser.add_argument("--model", default=os.getenv("OPENAI_MODEL", "auto"))
    parser.add_argument("--db", type=Path)
    args = parser.parse_args()
    api_key = os.getenv("TOMATO_API_KEY", "")
    if not api_key:
        parser.error("Set TOMATO_API_KEY to a team API key")

    if args.db:
        result = run_scenarios(
            api_key=api_key,
            base_url=args.base_url,
            model=args.model,
            db_path=args.db,
        )
    else:
        with tempfile.TemporaryDirectory(prefix="tomato-reference-agent-") as temp_dir:
            result = run_scenarios(
                api_key=api_key,
                base_url=args.base_url,
                model=args.model,
                db_path=Path(temp_dir) / "orders.db",
            )
    print(
        "Verified: "
        f"{result['trace_count']} gateway traces, "
        f"{result['tool_call_turn_count']} tool-call turns, "
        f"eligible refund {result['refund_id']}"
    )


if __name__ == "__main__":
    main()
