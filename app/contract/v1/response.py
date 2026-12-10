"""Response body of ``POST /internal/v1/extractions`` (schema v1)."""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Any, Literal, Self
from uuid import UUID

from pydantic import Field, model_validator

from app.contract.v1.common import Ambiguity, ContractModel, FieldPath, Intent, ReferenceText
from app.contract.v1.intents import FIELDS_BY_INTENT, IntentFields, top_level_field_names


class ExtractionStatus(StrEnum):
    OK = "OK"
    """One supported intent was found. Check missingFields/ambiguities before treating it as complete."""
    UNSUPPORTED = "UNSUPPORTED"
    """Nothing we may propose. See unsupportedReason."""
    NEEDS_SPLIT = "NEEDS_SPLIT"
    """More than one mutation in one utterance. See detectedIntents."""


class UnsupportedReason(StrEnum):
    UNKNOWN_REQUEST = "UNKNOWN_REQUEST"
    INTENT_NOT_ALLOWED = "INTENT_NOT_ALLOWED"
    ARBITRARY_QUERY = "ARBITRARY_QUERY"
    DESTRUCTIVE_REQUEST = "DESTRUCTIVE_REQUEST"
    NOT_A_COMMAND = "NOT_A_COMMAND"


class ProviderName(StrEnum):
    MOCK = "mock"
    GEMINI = "gemini"


class ExtractionBody(ContractModel):
    """What the model is allowed to say. The provider output is validated against this."""

    status: ExtractionStatus
    intent: Intent | None = None
    fields: IntentFields | None = None
    detected_intents: list[Intent] = Field(default_factory=list, max_length=5)
    missing_fields: list[FieldPath] = Field(default_factory=list, max_length=30)
    ambiguities: list[Ambiguity] = Field(default_factory=list, max_length=30)
    unsupported_reason: UnsupportedReason | None = None

    @model_validator(mode="before")
    @classmethod
    def _parse_fields_for_intent(cls, data: Any) -> Any:
        # `fields` is validated against the model of the declared intent only, so a payload
        # can never be accepted under a different intent's shape.
        if isinstance(data, dict) and isinstance(data.get("fields"), dict):
            try:
                model = FIELDS_BY_INTENT[Intent(data.get("intent"))]
            except ValueError as exc:
                raise ValueError("fields require a valid intent") from exc
            data = {**data, "fields": model.model_validate(data["fields"])}
        return data

    @model_validator(mode="after")
    def _status_rules(self) -> Self:
        if self.status is ExtractionStatus.OK:
            if self.intent is None or self.fields is None:
                raise ValueError("OK needs intent and fields")
            if self.detected_intents or self.unsupported_reason is not None:
                raise ValueError("OK cannot carry detectedIntents or unsupportedReason")
            allowed_roots = top_level_field_names(self.intent)
            paths = [*self.missing_fields, *(a.field for a in self.ambiguities)]
            for path in paths:
                root = path.split(".", 1)[0].split("[", 1)[0]
                if root not in allowed_roots:
                    raise ValueError(f"'{path}' is not a field of {self.intent}")
            return self

        if self.intent is not None or self.fields is not None or self.missing_fields or self.ambiguities:
            raise ValueError(f"{self.status} cannot carry intent, fields, missingFields or ambiguities")
        if self.status is ExtractionStatus.UNSUPPORTED:
            if self.unsupported_reason is None or self.detected_intents:
                raise ValueError("UNSUPPORTED needs unsupportedReason and no detectedIntents")
        else:  # NEEDS_SPLIT
            if len(self.detected_intents) < 2 or self.unsupported_reason is not None:
                raise ValueError("NEEDS_SPLIT needs at least two detectedIntents and no unsupportedReason")
        return self


class ExtractionMetadata(ContractModel):
    provider: ProviderName
    model_version: ReferenceText
    prompt_version: ReferenceText
    latency_ms: Annotated[int, Field(ge=0)]


class ExtractionResponse(ExtractionBody):
    request_id: UUID
    schema_version: Literal["1"]
    metadata: ExtractionMetadata
