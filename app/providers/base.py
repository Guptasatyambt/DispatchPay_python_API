"""Provider-independent extraction interface (fully implemented for real LLMs in P03)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from app.contract.v1 import ErrorCode, ExtractionRequest, ProviderName


@dataclass(frozen=True)
class ProviderResult:
    output: dict[str, Any]
    """Raw JSON-like output. Untrusted: validated against ExtractionBody before use."""
    model_version: str


class ProviderError(Exception):
    """Classified provider failure that Spring can act on."""

    def __init__(self, code: ErrorCode, status_code: int, retryable: bool, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.retryable = retryable
        self.message = message


class LlmProvider(Protocol):
    name: ProviderName

    async def extract(self, request: ExtractionRequest) -> ProviderResult: ...

    def readiness(self) -> str | None:
        """None when ready, otherwise a short reason."""
        ...
