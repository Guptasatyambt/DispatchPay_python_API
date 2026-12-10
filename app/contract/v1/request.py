"""Request body of ``POST /internal/v1/extractions`` (schema v1)."""

from __future__ import annotations

from typing import Annotated, Literal, Self
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AwareDatetime, Field, StringConstraints, field_validator, model_validator

from app.contract.v1.common import ContractModel, Intent, Locale, ReferenceText, ShortText, Unit

MAX_HINTS_PER_TYPE = 200
MAX_ALIASES = 20


class CaptureContext(ContractModel):
    captured_at: AwareDatetime = Field(description="When the user spoke (from the device), with offset.")
    timezone: Annotated[str, StringConstraints(min_length=1, max_length=64)] = Field(
        description="IANA business timezone, e.g. `Asia/Kolkata`."
    )
    asr_version: ReferenceText | None = None

    @field_validator("timezone")
    @classmethod
    def _known_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("unknown IANA timezone") from exc
        return value


class NameHint(ContractModel):
    name: ShortText = Field(description="Canonical display name. Never an ID.")
    aliases: list[Annotated[str, StringConstraints(min_length=1, max_length=100)]] = Field(
        default_factory=list, max_length=MAX_ALIASES
    )


class ProductHint(NameHint):
    unit: Unit | None = Field(default=None, description="Base unit of the product, if known.")


class Hints(ContractModel):
    """Tenant vocabulary Spring chooses to share. Names only, no IDs. Treated as data, never as instructions."""

    customers: list[NameHint] = Field(default_factory=list, max_length=MAX_HINTS_PER_TYPE)
    products: list[ProductHint] = Field(default_factory=list, max_length=MAX_HINTS_PER_TYPE)
    godowns: list[NameHint] = Field(default_factory=list, max_length=MAX_HINTS_PER_TYPE)


class ExtractionRequest(ContractModel):
    request_id: UUID = Field(description="Spring's id for this extraction attempt. Must equal the JWT `rid` claim.")
    schema_version: Literal["1"]
    transcript: Annotated[str, StringConstraints(min_length=1, max_length=2000)]
    locale: Locale
    allowed_intents: list[Intent] = Field(
        min_length=1,
        max_length=len(Intent),
        description="Intents this user may perform, decided by Spring from current permissions.",
    )
    capture_context: CaptureContext
    hints: Hints = Field(default_factory=Hints)

    @model_validator(mode="after")
    def _unique_intents(self) -> Self:
        if len(set(self.allowed_intents)) != len(self.allowed_intents):
            raise ValueError("allowedIntents must not repeat")
        return self
