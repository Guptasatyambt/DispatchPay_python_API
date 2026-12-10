from __future__ import annotations

from app.config import Environment, Settings
from app.providers.base import LlmProvider, ProviderError, ProviderResult
from app.providers.gemini import GeminiProvider
from app.providers.mock import MockProvider


class ProviderConfigError(RuntimeError):
    pass


def build_provider(settings: Settings) -> LlmProvider:
    if settings.env is Environment.PROD and settings.llm_provider == "mock":
        # Fixture answers and failure simulation must never serve real users.
        raise ProviderConfigError("Refusing to start: DPAI_LLM_PROVIDER=mock is not allowed when DPAI_ENV=prod")
    if settings.llm_provider == "gemini":
        return GeminiProvider(settings)
    return MockProvider(settings.mock_fixtures_dir)


async def close_provider(provider: LlmProvider) -> None:
    aclose = getattr(provider, "aclose", None)
    if aclose is not None:
        await aclose()


__all__ = ["LlmProvider", "ProviderConfigError", "ProviderError", "ProviderResult", "build_provider", "close_provider"]
