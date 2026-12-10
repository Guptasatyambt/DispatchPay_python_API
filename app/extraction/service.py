"""Extraction pipeline: provider -> schema validation -> guards -> v1 response."""

from __future__ import annotations

import logging
import time

from pydantic import ValidationError

from app.config import Settings
from app.contract.v1 import (
    SCHEMA_VERSION,
    ErrorCode,
    ExtractionBody,
    ExtractionRequest,
    ExtractionResponse,
)
from app.errors import ApiError
from app.extraction.guards import apply_guards
from app.observability import log_fields
from app.providers import LlmProvider, ProviderError

log = logging.getLogger(__name__)


class ExtractionService:
    def __init__(self, provider: LlmProvider, settings: Settings) -> None:
        self._provider = provider
        self._prompt_version = settings.prompt_version

    async def extract(self, request: ExtractionRequest) -> ExtractionResponse:
        started = time.perf_counter()
        try:
            result = await self._provider.extract(request)
        except ProviderError as exc:
            log.warning("provider_error", extra=log_fields(code=exc.code, provider=self._provider.name))
            raise ApiError(exc.code, exc.status_code, exc.message, retryable=exc.retryable) from None

        try:
            body = ExtractionBody.model_validate(result.output)
            guarded = apply_guards(body.model_dump(mode="json"), request)
            response = ExtractionResponse.model_validate(
                {
                    **guarded,
                    "requestId": str(request.request_id),
                    "schemaVersion": SCHEMA_VERSION,
                    "metadata": {
                        "provider": self._provider.name,
                        "modelVersion": result.model_version,
                        "promptVersion": self._prompt_version,
                        "latencyMs": int((time.perf_counter() - started) * 1000),
                    },
                }
            )
        except ValidationError as exc:
            # Invalid model output never reaches Spring as a proposal.
            log.warning(
                "invalid_model_output",
                extra=log_fields(
                    provider=self._provider.name,
                    errors=[{"loc": e["loc"], "type": e["type"]} for e in exc.errors()[:20]],
                ),
            )
            raise ApiError(
                ErrorCode.INVALID_MODEL_OUTPUT,
                502,
                "The model returned output that does not match schema v1. Use manual entry.",
                retryable=False,
            ) from None

        log.info(
            "extraction_done",
            extra=log_fields(
                status=response.status,
                intent=response.intent,
                locale=request.locale,
                transcriptChars=len(request.transcript),
                missing=len(response.missing_fields),
                ambiguities=len(response.ambiguities),
                latencyMs=response.metadata.latency_ms,
            ),
        )
        return response
