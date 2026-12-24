import os
from typing import Any

from openai import AsyncOpenAI


def _configured_models(environment_key: str, default_model: str) -> set[str]:
    configured = os.getenv(environment_key, default_model)
    return {model.strip() for model in configured.split(",") if model.strip()}


def _provider_timeout() -> float:
    return float(os.getenv("PROVIDER_TIMEOUT_SECONDS", "30"))


class OpenAICompatibleProvider:
    name: str

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        default_model: str,
        supported_models: set[str],
    ) -> None:
        self.default_model = default_model
        self.supported_models = supported_models
        self.client = AsyncOpenAI(
            base_url=base_url,
            api_key=api_key,
            timeout=_provider_timeout(),
            max_retries=0,
        )

    def supports(self, model: str) -> bool:
        return model in self.supported_models

    async def create_chat_completion(
        self, payload: dict[str, Any], model: str
    ) -> Any:
        request = {**payload, "model": model}
        return await self.client.chat.completions.create(**request)

    async def close(self) -> None:
        await self.client.close()


class GroqProvider(OpenAICompatibleProvider):
    name = "groq"

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        default_model: str | None = None,
    ) -> None:
        key = api_key if api_key is not None else os.getenv("GROQ_API_KEY", "")
        model = default_model or os.getenv(
            "GROQ_MODEL", "openai/gpt-oss-120b"
        )
        fastest_model = os.getenv("GROQ_FAST_MODEL", "openai/gpt-oss-20b")
        super().__init__(
            base_url=base_url or os.getenv(
                "GROQ_BASE_URL", "https://api.groq.com/openai/v1"
            ),
            api_key=key or "groq-not-configured",
            default_model=model,
            supported_models=_configured_models(
                "GROQ_MODELS",
                ",".join(
                    {
                        model,
                        fastest_model,
                        "openai/gpt-oss-20b",
                        "openai/gpt-oss-120b",
                    }
                ),
            ),
        )
        self.fastest_model = fastest_model
        self.best_quality_model = model
        self.available = bool(key)


class GeminiProvider(OpenAICompatibleProvider):
    name = "gemini"

    def __init__(self) -> None:
        api_key = os.getenv("GEMINI_API_KEY")
        model = "gemini-3.5-flash-lite"
        super().__init__(
            base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
            api_key=api_key or "gemini-not-configured",
            default_model=model,
            supported_models={model},
        )
        self.fastest_model = model
        self.best_quality_model = model
        self.available = bool(api_key)
