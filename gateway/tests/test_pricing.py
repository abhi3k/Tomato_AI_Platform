import pytest

from gateway.pricing import MODEL_PRICING_INR_PER_1M, calculate_cost_inr


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("openai/gpt-oss-120b", 0.117),
        ("openai/gpt-oss-20b", 0.0115),
        ("gemini-3.5-flash-lite", 0.04),
        ("unknown-model", 0.04),
    ],
)
def test_cost_uses_model_rate_card_and_nonzero_default(
    model: str, expected: float
) -> None:
    assert calculate_cost_inr(model, 1000, 1000) == expected
    assert MODEL_PRICING_INR_PER_1M["default"]["input_inr_per_1m"] > 0
    assert MODEL_PRICING_INR_PER_1M["default"]["output_inr_per_1m"] > 0


def test_cost_rounds_to_six_decimal_places() -> None:
    assert calculate_cost_inr("openai/gpt-oss-20b", 1, 1) == 0.000012


def test_cost_rejects_negative_token_counts() -> None:
    with pytest.raises(ValueError, match="cannot be negative"):
        calculate_cost_inr("openai/gpt-oss-120b", -1, 1)
