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
    ollama = FakeProvider("ollama", "not-json")

    results = await evaluate_comparison(
        slug="support-assistant",
        versions={"1": "Be clear", "2": "Be concise"},
        dataset=[
            {"input": "Say ok", "expected_output": '{"answer":"ok"}'},
            {"input": "Say anything", "expected_output": '{"answer":"other"}'},
        ],
        providers=[groq, ollama],
    )

    assert results["dataset_size"] == 2
    assert set(results["comparisons"]) == {"v1", "v2"}
    assert results["comparisons"]["v1"]["providers"]["groq"]["json_validity"] == 1
    assert results["comparisons"]["v1"]["providers"]["groq"]["exact_match_accuracy"] == 0.5
    assert results["comparisons"]["v2"]["providers"]["ollama"]["json_validity"] == 0
    assert results["comparisons"]["v2"]["providers"]["ollama"]["errors"] == 0
    assert len(groq.payloads) == 4
    assert groq.payloads[0]["messages"][0]["content"] == "Be clear"
