"""Extraction contract, schema version 1. FROZEN: additive changes go to v2."""

from app.contract.v1.common import SCHEMA_VERSION, Intent, Locale, Unit
from app.contract.v1.errors import ErrorCode, ErrorResponse
from app.contract.v1.request import ExtractionRequest
from app.contract.v1.response import (
    ExtractionBody,
    ExtractionMetadata,
    ExtractionResponse,
    ExtractionStatus,
    ProviderName,
    UnsupportedReason,
)

__all__ = [
    "SCHEMA_VERSION",
    "ErrorCode",
    "ErrorResponse",
    "ExtractionBody",
    "ExtractionMetadata",
    "ExtractionRequest",
    "ExtractionResponse",
    "ExtractionStatus",
    "Intent",
    "Locale",
    "ProviderName",
    "Unit",
    "UnsupportedReason",
]
