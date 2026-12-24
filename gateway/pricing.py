import json
import os
from decimal import Decimal


MODEL_PRICING_INR_PER_1M: dict[str, dict[str, Decimal]] = {
    "openai/gpt-oss-120b": {
        "input_inr_per_1m": Decimal("50.0"),
        "output_inr_per_1m": Decimal("67.0"),
    },
    "openai/gpt-oss-20b": {
        "input_inr_per_1m": Decimal("4.5"),
        "output_inr_per_1m": Decimal("7.0"),
    },
    "gemini-3.5-flash-lite": {
        "input_inr_per_1m": Decimal("10.0"),
        "output_inr_per_1m": Decimal("30.0"),
    },
    "default": {
        "input_inr_per_1m": Decimal("10.0"),
        "output_inr_per_1m": Decimal("30.0"),
    },
}


def _rate_card(model: str) -> dict[str, Decimal]:
    card = MODEL_PRICING_INR_PER_1M.get(
        model, MODEL_PRICING_INR_PER_1M["default"]
    ).copy()
    configured = os.getenv("MODEL_PRICING_INR_PER_1M")
    if configured:
        try:
            overrides = json.loads(configured)
            model_override = overrides.get(model, overrides.get("default", {}))
            if isinstance(model_override, dict):
                input_rate = model_override.get(
                    "input_inr_per_1m", model_override.get("input")
                )
                output_rate = model_override.get(
                    "output_inr_per_1m", model_override.get("output")
                )
                if input_rate is not None:
                    card["input_inr_per_1m"] = Decimal(str(input_rate))
                if output_rate is not None:
                    card["output_inr_per_1m"] = Decimal(str(output_rate))
        except (json.JSONDecodeError, AttributeError, TypeError, ValueError) as error:
            raise ValueError(
                "MODEL_PRICING_INR_PER_1M must be a model-to-rate JSON object"
            ) from error
    return card


def calculate_cost_inr(
    model: str, prompt_tokens: int, completion_tokens: int
) -> float:
    if prompt_tokens < 0 or completion_tokens < 0:
        raise ValueError("Token counts cannot be negative")
    rates = _rate_card(model)
    cost = (
        Decimal(prompt_tokens) * rates["input_inr_per_1m"]
        + Decimal(completion_tokens) * rates["output_inr_per_1m"]
    ) / Decimal(1_000_000)
    return round(float(cost), 6)
