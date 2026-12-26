import json
import re
from collections.abc import Mapping
from typing import Any

from jsonschema import ValidationError, SchemaError
from jsonschema.validators import validator_for

_DEVANAGARI_DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")

_PII_CONTEXT_PATTERNS = (
    (
        re.compile(
            r"आधार\s*(?:(?:कार्ड|नंबर|नम्बर|संख्या|आईडी|नं\.?|id)\s*)?"
            r"[:：-]?\s*(?P<identifier>(?:\d{4}[\s-]?){2}\d{4})(?!\d)",
            re.IGNORECASE,
        ),
        "[REDACTED_AADHAAR]",
    ),
    (
        re.compile(
            r"पैन\s*(?:(?:कार्ड|नंबर|नम्बर|आईडी|id)\s*)?[:：-]?\s*"
            r"(?P<identifier>[A-Z]{5}\d{4}[A-Z])",
            re.IGNORECASE,
        ),
        "[REDACTED_PAN]",
    ),
    (
        re.compile(
            r"(?:फ़ोन|फोन|मोबाइल|phone|mobile)\s*"
            r"(?:(?:नंबर|नम्बर|number)\s*)?[:：-]?\s*"
            r"(?P<identifier>(?:\+?91[\s-]?)?(?:0[\s-]?)?[6-9](?:[\s-]?\d){9})(?!\w)",
            re.IGNORECASE,
        ),
        "[REDACTED_PHONE]",
    ),
    (
        re.compile(
            r"(?:ईमेल|e-?mail|email)\s*(?:(?:आईडी|id|address)\s*)?"
            r"[:：-]?\s*(?P<identifier>"
            r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,})",
            re.IGNORECASE,
        ),
        "[REDACTED_EMAIL]",
    ),
)

_PII_PATTERNS = (
    (
        re.compile(r"(?<!\d)(?:\d{4}[\s-]?){2}\d{4}(?!\d)"),
        "[REDACTED_AADHAAR]",
    ),
    (
        re.compile(r"(?<![A-Z0-9])[A-Z]{5}\d{4}[A-Z](?![A-Z0-9])", re.IGNORECASE),
        "[REDACTED_PAN]",
    ),
    (
        re.compile(r"(?<![\w.+-])[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}(?![\w.-])", re.IGNORECASE),
        "[REDACTED_EMAIL]",
    ),
    (
        re.compile(
            r"(?<!\w)(?:\+?91[\s-]?)?(?:0[\s-]?)?[6-9](?:[\s-]?\d){9}(?!\w)"
        ),
        "[REDACTED_PHONE]",
    ),
)


def _redact_pattern(
    value: str,
    pattern: re.Pattern[str],
    replacement: str,
    *,
    group: str | None = None,
) -> str:
    normalized = value.translate(_DEVANAGARI_DIGITS)
    matches = list(pattern.finditer(normalized))
    if not matches:
        return value

    parts: list[str] = []
    previous_end = 0
    for match in matches:
        start, end = match.span(group) if group else match.span()
        if start < previous_end:
            continue
        parts.extend((value[previous_end:start], replacement))
        previous_end = end
    parts.append(value[previous_end:])
    return "".join(parts)


def redact_pii(value: Any) -> Any:
    if isinstance(value, str):
        redacted = value
        for pattern, replacement in _PII_CONTEXT_PATTERNS:
            redacted = _redact_pattern(
                redacted, pattern, replacement, group="identifier"
            )
        for pattern, replacement in _PII_PATTERNS:
            redacted = _redact_pattern(redacted, pattern, replacement)
        return redacted
    if isinstance(value, list):
        return [redact_pii(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_pii(item) for item in value)
    if isinstance(value, Mapping):
        return {key: redact_pii(item) for key, item in value.items()}
    return value


def _prompt_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        return " ".join(_prompt_text(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return " ".join(_prompt_text(item) for item in value)
    return ""


def find_blocked_topic(prompt: Any, blocked_topics: list[str] | None) -> str | None:
    normalized_prompt = " ".join(_prompt_text(prompt).casefold().split())
    for topic in blocked_topics or []:
        normalized_topic = " ".join(str(topic).casefold().split())
        if normalized_topic and normalized_topic in normalized_prompt:
            return str(topic)
    return None


def requested_json_schema(response_format: Any) -> dict[str, Any] | None:
    if not isinstance(response_format, Mapping) or response_format.get("type") != "json_schema":
        return None
    json_schema = response_format.get("json_schema")
    schema = json_schema.get("schema") if isinstance(json_schema, Mapping) else None
    if not isinstance(schema, dict):
        raise ValueError("response_format.json_schema.schema must be an object")
    try:
        validator_for(schema).check_schema(schema)
    except SchemaError as error:
        raise ValueError(f"Invalid JSON schema: {error.message}") from error
    return schema


def response_content(response: Any) -> Any:
    if isinstance(response, Mapping):
        choices = response.get("choices") or []
        choice = choices[0] if isinstance(choices, (list, tuple)) and choices else {}
        message = choice.get("message", {}) if isinstance(choice, Mapping) else {}
        return message.get("content") if isinstance(message, Mapping) else None
    else:
        choices = getattr(response, "choices", None) or []
        choice = choices[0] if isinstance(choices, (list, tuple)) and choices else None
        message = getattr(choice, "message", None)
        return getattr(message, "content", None)


def json_schema_validation_error(
    response: Any, schema: dict[str, Any]
) -> str | None:
    content = response_content(response)
    if not isinstance(content, str):
        return "The model response did not contain a JSON string."
    try:
        instance = json.loads(content)
    except json.JSONDecodeError as error:
        return f"The model response is not valid JSON: {error.msg} at character {error.pos}."

    try:
        validator_for(schema)(schema).validate(instance)
    except ValidationError as error:
        path = ".".join(str(part) for part in error.absolute_path) or "$"
        return f"Schema validation failed at {path}: {error.message}"
    return None
