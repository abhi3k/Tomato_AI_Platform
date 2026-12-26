from typing import Any

import pytest

from gateway.eval_worker import evaluate_comparison


class FakeProvider:
    def __init__(self, name: str, output: str) -> None:
        self.name = name
        self.default_model = f"{name}-test"
        self.output = output
        self.payloads: list[dict[str, Any]] = []
        self.available = True

    async def create_chat_completion(
        self, payload: dict[str, Any], model: str
    ) -> dict[str, Any]:
        self.payloads.append(payload)
        return {
            "choices": [{"message": {"content": self.output}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 2},
        }


@pytest.mark.asyncio
async def test_eval_scores_both_versions_and_providers() -> None:
    groq = FakeProvider("groq", '{"answer":"ok"}')
    gemini = FakeProvider("gemini", "not-json")

    results = await evaluate_comparison(
        slug="support-assistant",
        versions={"1": "Be clear", "2": "Be concise"},
        dataset=[
            {"input": "Say ok", "expected_output": '{"answer":"ok"}'},
            {"input": "Say anything", "expected_output": '{"answer":"other"}'},
        ],
        providers=[groq, gemini],
    )

    assert results["dataset_size"] == 2
    assert set(results["comparisons"]) == {"v1", "v2"}
    assert results["comparisons"]["v1"]["providers"]["groq"]["json_validity"] == 1
    assert results["comparisons"]["v1"]["providers"]["groq"]["exact_match_accuracy"] == 0.5
    groq_result = results["comparisons"]["v1"]["providers"]["groq"]
    assert groq_result["samples"] == 2
    assert len(groq_result["sample_results"]) == 2
    assert groq_result["sample_results"][0]["actual_output"] == '{"answer":"ok"}'
    assert groq_result["sample_results"][0]["trace_id"] is None
    assert results["comparisons"]["v2"]["providers"]["gemini"]["json_validity"] == 0
    assert results["comparisons"]["v2"]["providers"]["gemini"]["errors"] == 0
    assert len(groq.payloads) == 4
    assert groq.payloads[0]["messages"][0]["content"] == "Be clear"


@pytest.mark.asyncio
async def test_eval_renders_input_and_custom_template_variables() -> None:
    provider = FakeProvider("groq", '{"answer":"ok"}')

    await evaluate_comparison(
        slug="support-assistant",
        versions={"1": "Input: {{ input }}; order status: {{order_status}}"},
        dataset=[
            {
                "input": "Check this order",
                "expected_output": '{"answer":"ok"}',
                "variables": {"order_status": "shipped"},
            }
        ],
        providers=[provider],
    )

    messages = provider.payloads[0]["messages"]
    assert messages[0]["content"] == "Input: Check this order; order status: shipped"
    assert messages[1]["content"] == "Check this order"
