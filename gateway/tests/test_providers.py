from typing import Any

from gateway.providers import GeminiProvider


def test_gemini_provider_uses_openai_sdk_configuration(
    monkeypatch: Any,
) -> None:
    client_options: dict[str, Any] = {}

    class FakeAsyncOpenAI:
        def __init__(self, **kwargs: Any) -> None:
            client_options.update(kwargs)

    monkeypatch.setattr("gateway.providers.AsyncOpenAI", FakeAsyncOpenAI)
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")

    provider = GeminiProvider()

    assert (
        client_options["base_url"]
        == "https://generativelanguage.googleapis.com/v1beta/openai/"
    )
    assert client_options["api_key"] == "test-gemini-key"
    assert provider.name == "gemini"
    assert provider.default_model == "gemini-3.5-flash-lite"
    assert provider.supports("gemini-3.5-flash-lite")
    assert provider.available


def test_gemini_provider_is_unavailable_without_api_key(
    monkeypatch: Any,
) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    provider = GeminiProvider()

    assert not provider.available
