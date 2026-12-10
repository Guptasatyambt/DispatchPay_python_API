"""P02: the only business endpoint. Turns a transcript into a typed proposal; executes nothing."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, Request

from app.contract.v1 import ErrorResponse, ExtractionRequest, ExtractionResponse
from app.errors import unauthenticated
from app.observability import log_fields
from app.security import require_service_token

log = logging.getLogger(__name__)

router = APIRouter(prefix="/internal/v1", tags=["extractions"])

_ERRORS: dict[int | str, dict[str, Any]] = {
    status: {"model": ErrorResponse, "description": description}
    for status, description in {
        401: "Missing/invalid service JWT, or `rid` claim does not match `requestId`.",
        411: "Content-Length header missing.",
        413: "Body larger than the configured limit.",
        422: "Request does not match schema v1 (CONTRACT_VIOLATION). Do not retry.",
        429: "Provider rate limited (PROVIDER_RATE_LIMITED). Retry with backoff.",
        502: "Model output failed validation (INVALID_MODEL_OUTPUT). Do not retry; fall back to manual entry.",
        503: "Provider unavailable (PROVIDER_UNAVAILABLE). Retry with backoff.",
        504: "Provider timed out (PROVIDER_TIMEOUT). Retry with backoff.",
    }.items()
}


@router.post(
    "/extractions",
    response_model=ExtractionResponse,
    responses=_ERRORS,
    summary="Extract a typed proposal from a transcript",
)
async def create_extraction(
    body: ExtractionRequest,
    request: Request,
    claims: dict = Depends(require_service_token),
) -> ExtractionResponse:
    if claims["rid"] != str(body.request_id):
        log.warning("auth_rejected", extra=log_fields(reason="rid_mismatch"))
        raise unauthenticated()
    return await request.app.state.extraction_service.extract(body)
