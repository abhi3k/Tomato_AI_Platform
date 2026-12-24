import re
from collections.abc import Mapping
from typing import Any

ENTITY_PATTERNS = (
    re.compile(r"\b(?:ORD|ORDER|INV|TXN|REF|TKT)[-_]?\d+\b"),
    re.compile(r"#\d{3,}\b"),
    re.compile(r"\b\d{6,}\b"),
)
_GENERAL_POLICY = re.compile(
    r"\b(?:refund|return)\s+(?:policy|window|period|terms?)\b"
    r"|\b(?:how many|how long)\b.{0,80}\b(?:days?|weeks?|months?)\b"
    r".{0,80}\b(?:refund|return)\b",
    re.IGNORECASE | re.DOTALL,
)
_PERSONAL_STATE_CONTEXT = re.compile(
    r"\b(?:my|our|this|that)\s+"
    r"(?:order|refund|account|transaction|ticket|shipment)\b"
    r"|\bwhere\s+is\s+my\b"
    r"|\b(?:i|we)\s+(?:need|want|requested|would like to)\s+"
    r"(?:a\s+)?(?:refund|return|cancellation)\b",
    re.IGNORECASE,
)
_MUTABLE_STATE_REQUEST = re.compile(
    r"\b(?:order|refund|account|transaction|ticket|shipment)\s+"
    r"(?:status|tracking|location|eligibility|history)\b"
    r"|\b(?:status|tracking|eligibility)\s+of\s+"
    r"(?:my\s+|this\s+|the\s+)?"
    r"(?:order|refund|account|transaction|ticket|shipment)\b"
    r"|\b(?:track|cancel|refund|return)\s+"
    r"(?:my\s+|this\s+|the\s+)?(?:order|shipment|ticket)\b"
    r"|\b(?:check|look up|lookup|find|show)\s+"
    r"(?:the\s+)?(?:status|details|history)\s+"
    r"(?:of\s+)?(?:my\s+|this\s+|the\s+)?"
    r"(?:order|refund|account|transaction|ticket|shipment)\b",
    re.IGNORECASE,
)


def extract_entity_identifiers(messages: list[dict[str, Any]]) -> set[str]:
    identifiers: set[str] = set()
    for message in messages:
        if (
            not isinstance(message, dict)
            or message.get("role") not in {"user", "system"}
            or not isinstance(message.get("content"), str)
        ):
            continue
        content = message["content"].upper()
        for pattern in ENTITY_PATTERNS:
            identifiers.update(match.group(0) for match in pattern.finditer(content))
    return identifiers


def is_cacheable_request(
    request_payload: dict[str, Any],
    headers: Mapping[str, str] | None,
) -> tuple[bool, str]:
    if request_payload.get("stream") is True:
        return False, "streaming requests are not cached"
    if "tools" in request_payload or "tool_choice" in request_payload:
        return False, "tool requests are not cached"
    if "response_format" in request_payload:
        return False, "structured response requests are not cached"

    for name, value in (headers or {}).items():
        header = name.lower()
        normalized_value = str(value).strip().lower()
        if header == "cache-control" and "no-cache" in {
            directive.strip().split("=", 1)[0]
            for directive in normalized_value.split(",")
        }:
            return False, "request Cache-Control disables caching"
        if header == "x-tomato-no-cache" and normalized_value == "true":
            return False, "X-Tomato-No-Cache disables caching"

    temperature = request_payload.get("temperature", 0)
    try:
        if float(temperature) > 0.3:
            return False, "temperature above 0.3 is not cached"
    except (TypeError, ValueError):
        return False, "invalid temperature disables caching"

    messages = request_payload.get("messages")
    if not isinstance(messages, list) or not messages:
        return False, "messages are missing or invalid"
    if not all(
        isinstance(message, dict)
        and isinstance(message.get("content"), str)
        and not message.get("tool_calls")
        and message.get("role") in {"system", "user", "assistant"}
        for message in messages
    ):
        return False, "message format is not cacheable"

    if extract_entity_identifiers(messages):
        return False, "record identifiers make the response state-specific"

    text = "\n".join(
        message["content"]
        for message in messages
        if message.get("role") in {"user", "system"}
    )
    has_personal_context = _PERSONAL_STATE_CONTEXT.search(text) is not None
    is_general_policy = (
        _GENERAL_POLICY.search(text) is not None and not has_personal_context
    )
    if not is_general_policy and (
        has_personal_context or _MUTABLE_STATE_REQUEST.search(text)
    ):
        return False, "mutable or user-specific state is not cached"

    return True, "cacheable"
