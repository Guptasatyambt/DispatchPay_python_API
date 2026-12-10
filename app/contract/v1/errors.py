"""Error envelope shared by every non-2xx response."""

from __future__ import annotations

from enum import StrEnum

from pydantic import Field

from app.contract.v1.common import ContractModel


class ErrorCode(StrEnum):
    UNAUTHENTICATED = "UNAUTHENTICATED"  # 401
    NOT_FOUND = "NOT_FOUND"  # 404
    METHOD_NOT_ALLOWED = "METHOD_NOT_ALLOWED"  # 405
    LENGTH_REQUIRED = "LENGTH_REQUIRED"  # 411
    PAYLOAD_TOO_LARGE = "PAYLOAD_TOO_LARGE"  # 413
    CONTRACT_VIOLATION = "CONTRACT_VIOLATION"  # 422 - caller sent an invalid request
    PROVIDER_RATE_LIMITED = "PROVIDER_RATE_LIMITED"  # 429 - retryable
    INTERNAL_ERROR = "INTERNAL_ERROR"  # 500
    INVALID_MODEL_OUTPUT = "INVALID_MODEL_OUTPUT"  # 502 - not retryable, use manual entry
    PROVIDER_UNAVAILABLE = "PROVIDER_UNAVAILABLE"  # 503 - retryable
    PROVIDER_TIMEOUT = "PROVIDER_TIMEOUT"  # 504 - retryable


class ErrorDetail(ContractModel):
    loc: list[str | int]
    msg: str
    type: str


class ErrorResponse(ContractModel):
    code: ErrorCode
    message: str
    correlation_id: str
    retryable: bool
    details: list[ErrorDetail] = Field(default_factory=list)
