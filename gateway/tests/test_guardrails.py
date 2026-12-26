from gateway.guardrails import (
    find_blocked_topic,
    json_schema_validation_error,
    redact_pii,
    requested_json_schema,
)


def test_pii_redactor_masks_indian_identifiers_recursively() -> None:
    prompt = {
        "messages": [
            {
                "role": "user",
                "content": (
                    "Call +91 98765 43210 or 9876543210; "
                    "email user@example.in; Aadhaar 1234 5678 9012; "
                    "PAN ABCDE1234F."
                ),
            }
        ]
    }

    redacted = redact_pii(prompt)
    content = redacted["messages"][0]["content"]

    assert "[REDACTED_PHONE]" in content
    assert content.count("[REDACTED_PHONE]") == 2
    assert "[REDACTED_EMAIL]" in content
    assert "[REDACTED_AADHAAR]" in content
    assert "[REDACTED_PAN]" in content
    assert "98765" not in content
    assert "user@example.in" not in content
    assert "1234 5678 9012" not in content
    assert "ABCDE1234F" not in content


def test_pii_redactor_masks_devanagari_aadhaar_and_phone_numbers() -> None:
    prompt = (
        "आधार नंबर १२३४ ५६७८ ९०१२, फ़ोन +९१ ९८७६५ ४३२१०, "
        "मोबाइल ०९८७६५४३२१०"
    )

    redacted = redact_pii(prompt)

    assert redacted.count("[REDACTED_AADHAAR]") == 1
    assert redacted.count("[REDACTED_PHONE]") == 2
    assert "१२३४ ५६७८ ९०१२" not in redacted
    assert "९८७६५ ४३२१०" not in redacted
    assert "०९८७६५४३२१०" not in redacted


def test_pii_redactor_handles_mixed_hindi_english_support_prompt() -> None:
    prompt = (
        "नमस्ते, मेरा आधार कार्ड १२३४-५६७८-९०१२ है। "
        "पैन ABCDE1234F, ईमेल: customer@example.in, "
        "और फोन नंबर 9876543210."
    )

    redacted = redact_pii({"messages": [{"role": "user", "content": prompt}]})
    content = redacted["messages"][0]["content"]

    assert "[REDACTED_AADHAAR]" in content
    assert "[REDACTED_PAN]" in content
    assert "[REDACTED_EMAIL]" in content
    assert "[REDACTED_PHONE]" in content
    assert "१२३४-५६७८-९०१२" not in content
    assert "ABCDE1234F" not in content
    assert "customer@example.in" not in content
    assert "9876543210" not in content


def test_pii_redactor_preserves_unrelated_devanagari_numerals() -> None:
    text = "मेरे पास ३ किताबें हैं।"

    assert redact_pii(text) == text


def test_blocked_topics_match_case_insensitively_across_messages() -> None:
    messages = [
        {"role": "system", "content": "Be helpful."},
        {"role": "user", "content": "Explain a topic involving CREDIT card fraud."},
    ]

    assert find_blocked_topic(messages, ["credit card fraud"]) == "credit card fraud"
    assert find_blocked_topic(messages, ["weapons"]) is None


def test_json_schema_validator_accepts_and_rejects_responses() -> None:
    schema = {"type": "object", "required": ["count"], "properties": {"count": {"type": "integer"}}}
    response_format = {
        "type": "json_schema",
        "json_schema": {"name": "count_response", "schema": schema},
    }

    validated_schema = requested_json_schema(response_format)

    assert validated_schema == schema
    assert (
        json_schema_validation_error(
            {"choices": [{"message": {"content": '{"count": 3}'}}]}, schema
        )
        is None
    )
    assert "count" in (
        json_schema_validation_error(
            {"choices": [{"message": {"content": '{"count": "three"}'}}]}, schema
        )
        or ""
    )


def test_json_schema_configuration_is_rejected_if_invalid() -> None:
    import pytest

    with pytest.raises(ValueError, match="Invalid JSON schema"):
        requested_json_schema(
            {
                "type": "json_schema",
                "json_schema": {"schema": {"type": "not-a-json-schema-type"}},
            }
        )


def test_json_schema_validation_handles_malformed_provider_response() -> None:
    schema = {"type": "object"}

    assert "did not contain a JSON string" in (
        json_schema_validation_error({"choices": {"unexpected": True}}, schema) or ""
    )
