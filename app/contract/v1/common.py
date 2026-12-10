"""Shared building blocks of the frozen v1 extraction contract.

Rules that apply everywhere in v1:
* JSON uses camelCase keys; unknown keys are rejected (``extra="forbid"``).
* Quantities and amounts are decimal *strings*, never JSON numbers.
* Python never returns business IDs. Mentions are text as spoken; ``matchedHint``
  may only echo a hint name that Spring sent in the request.
* Dates are structured expressions. Spring turns them into calendar dates using
  ``captureContext.capturedAt`` and the business timezone.
"""

from __future__ import annotations

import calendar
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, model_validator
from pydantic.alias_generators import to_camel

SCHEMA_VERSION = "1"


class ContractModel(BaseModel):
    """Base for every contract model: strict keys, camelCase JSON, no input echo in errors."""

    model_config = ConfigDict(
        extra="forbid",
        alias_generator=to_camel,
        validate_by_alias=True,
        validate_by_name=False,
        serialize_by_alias=True,
        str_strip_whitespace=True,
        hide_input_in_errors=True,
    )


ShortText = Annotated[str, StringConstraints(min_length=1, max_length=200)]
ReferenceText = Annotated[str, StringConstraints(min_length=1, max_length=100)]

# Path of a field inside ``fields``: ``customerMention``, ``items[0].unit``, ``changes[1].date``.
FieldPath = Annotated[
    str,
    StringConstraints(
        max_length=120,
        pattern=r"^[a-z][A-Za-z]*(\[[0-9]{1,2}\])?(\.[a-z][A-Za-z]*(\[[0-9]{1,2}\])?)*$",
    ),
]


def _positive(value: str) -> str:
    if Decimal(value) <= 0:
        raise ValueError("must be greater than zero")
    return value


Quantity = Annotated[
    str,
    StringConstraints(pattern=r"^(0|[1-9][0-9]{0,11})(\.[0-9]{1,3})?$"),
    AfterValidator(_positive),
]
"""Positive decimal string, up to 3 decimal places. Example: ``"50"``, ``"2.5"``."""

Amount = Annotated[
    str,
    StringConstraints(pattern=r"^(0|[1-9][0-9]{0,13})(\.[0-9]{1,2})?$"),
    AfterValidator(_positive),
]
"""Positive INR decimal string in rupees, up to 2 decimal places. Spring converts to paise."""


class Locale(StrEnum):
    """Primary language of the transcript. Code-mixed speech (e.g. Hinglish) uses the base language."""

    EN_IN = "en-IN"
    HI_IN = "hi-IN"
    AS_IN = "as-IN"
    BN_IN = "bn-IN"
    BRX_IN = "brx-IN"
    DOI_IN = "doi-IN"
    GU_IN = "gu-IN"
    KN_IN = "kn-IN"
    KS_IN = "ks-IN"
    KOK_IN = "kok-IN"
    MAI_IN = "mai-IN"
    ML_IN = "ml-IN"
    MNI_IN = "mni-IN"
    MR_IN = "mr-IN"
    NE_IN = "ne-IN"
    OR_IN = "or-IN"
    PA_IN = "pa-IN"
    SA_IN = "sa-IN"
    SAT_IN = "sat-IN"
    SD_IN = "sd-IN"
    TA_IN = "ta-IN"
    TE_IN = "te-IN"
    UR_IN = "ur-IN"


class Unit(StrEnum):
    """Closed unit list. Spoken synonyms (kilo, darjan, bori, nag...) are mapped to these."""

    PCS = "PCS"
    PAIR = "PAIR"
    DOZEN = "DOZEN"
    G = "G"
    KG = "KG"
    QUINTAL = "QUINTAL"
    TONNE = "TONNE"
    ML = "ML"
    L = "L"
    M = "M"
    BOX = "BOX"
    CARTON = "CARTON"
    PACK = "PACK"
    BAG = "BAG"
    BUNDLE = "BUNDLE"
    ROLL = "ROLL"
    BOTTLE = "BOTTLE"
    CAN = "CAN"
    SET = "SET"


class Intent(StrEnum):
    # Orders and dispatch (P04)
    CREATE_ORDER = "CREATE_ORDER"
    MODIFY_ORDER = "MODIFY_ORDER"
    CREATE_DISPATCH = "CREATE_DISPATCH"
    MARK_ORDER_COMPLETE = "MARK_ORDER_COMPLETE"
    # Payments (P05)
    RECORD_CASH_RECEIPT = "RECORD_CASH_RECEIPT"
    SUBMIT_PAYMENT_CLAIM = "SUBMIT_PAYMENT_CLAIM"
    RECORD_CHEQUE = "RECORD_CHEQUE"
    ALLOCATE_VERIFIED_CREDIT = "ALLOCATE_VERIFIED_CREDIT"
    QUERY_OUTSTANDING = "QUERY_OUTSTANDING"
    # Inventory and read-only (P06)
    RECORD_STOCK_INWARD = "RECORD_STOCK_INWARD"
    RECORD_RETURN = "RECORD_RETURN"
    QUERY_STOCK_BALANCE = "QUERY_STOCK_BALANCE"
    QUERY_ORDER_STATUS = "QUERY_ORDER_STATUS"


class Mention(ContractModel):
    """A name as spoken. Spring resolves it to an entity; Python never does."""

    text: ShortText = Field(description="Exactly as it appears in the transcript (any script).")
    latin: ShortText | None = Field(default=None, description="Latin-script transliteration, if different.")
    matched_hint: ShortText | None = Field(
        default=None,
        description="Name of the request hint this mention most likely refers to. Only names sent in "
        "`hints` are allowed; anything else is dropped by the service.",
    )


class DateKind(StrEnum):
    RELATIVE_DAY = "RELATIVE_DAY"
    WEEKDAY = "WEEKDAY"
    ABSOLUTE = "ABSOLUTE"


class Weekday(StrEnum):
    MONDAY = "MONDAY"
    TUESDAY = "TUESDAY"
    WEDNESDAY = "WEDNESDAY"
    THURSDAY = "THURSDAY"
    FRIDAY = "FRIDAY"
    SATURDAY = "SATURDAY"
    SUNDAY = "SUNDAY"


class WeekdayModifier(StrEnum):
    THIS = "THIS"
    NEXT = "NEXT"


StrictDay = Annotated[int, Field(strict=True, ge=1, le=31)]
StrictMonth = Annotated[int, Field(strict=True, ge=1, le=12)]
StrictYear = Annotated[int, Field(strict=True, ge=2000, le=2100)]
StrictOffset = Annotated[int, Field(strict=True, ge=-366, le=366)]


class DateExpr(ContractModel):
    """A spoken date, structured but not resolved.

    Spring resolves against ``capturedAt`` in the business timezone:
    * ``RELATIVE_DAY``: capture date + ``offsetDays`` ("kal" future = +1, "kal" past = -1, "aaj" = 0).
    * ``WEEKDAY``: the coming occurrence strictly after the capture date, with or without
      ``modifier`` ("Monday ko" and "agle Monday" both mean the coming Monday).
    * ``ABSOLUTE``: ``day`` with optional ``month``/``year``; Spring fills missing parts with
      the nearest future date.
    """

    raw: ReferenceText = Field(description="The words as spoken, e.g. 'kal', 'agle Monday', '15 tarikh'.")
    kind: DateKind
    offset_days: StrictOffset | None = None
    weekday: Weekday | None = None
    modifier: WeekdayModifier | None = None
    day: StrictDay | None = None
    month: StrictMonth | None = None
    year: StrictYear | None = None

    @model_validator(mode="after")
    def _check_kind(self) -> Self:
        has_relative = self.offset_days is not None
        has_weekday = self.weekday is not None or self.modifier is not None
        has_absolute = any(v is not None for v in (self.day, self.month, self.year))
        if self.kind is DateKind.RELATIVE_DAY:
            if not has_relative or has_weekday or has_absolute:
                raise ValueError("RELATIVE_DAY needs offsetDays and nothing else")
        elif self.kind is DateKind.WEEKDAY:
            if self.weekday is None or has_relative or has_absolute:
                raise ValueError("WEEKDAY needs weekday (optional modifier) and nothing else")
        else:
            if self.day is None or has_relative or has_weekday:
                raise ValueError("ABSOLUTE needs day (optional month, year) and nothing else")
            if self.year is not None and self.month is None:
                raise ValueError("ABSOLUTE with year also needs month")
            if self.month is not None:
                year = self.year if self.year is not None else 2000  # leap year: allows 29 Feb
                if self.day > calendar.monthrange(year, self.month)[1]:
                    raise ValueError("day does not exist in that month")
        return self


class LineItem(ContractModel):
    product_mention: Mention | None = None
    quantity: Quantity | None = None
    unit: Unit | None = None
    rate: Amount | None = Field(default=None, description="Spoken price per unit in INR, if any.")


class OrderReference(ContractModel):
    """How the user pointed at an existing order: by number, by customer and date, or both."""

    order_number_mention: ReferenceText | None = None
    customer_mention: Mention | None = None
    date: DateExpr | None = Field(default=None, description="When the order was placed ('kal wala order').")

    @model_validator(mode="after")
    def _at_least_one(self) -> Self:
        if self.order_number_mention is None and self.customer_mention is None and self.date is None:
            raise ValueError("orderReference needs an order number, customer or date")
        return self


class AmbiguityReason(StrEnum):
    BRAND_OR_PACK_UNCLEAR = "BRAND_OR_PACK_UNCLEAR"
    MULTIPLE_MATCHES = "MULTIPLE_MATCHES"
    UNIT_UNCLEAR = "UNIT_UNCLEAR"
    UNIT_UNSUPPORTED = "UNIT_UNSUPPORTED"
    QUANTITY_UNCLEAR = "QUANTITY_UNCLEAR"
    AMOUNT_UNCLEAR = "AMOUNT_UNCLEAR"
    DATE_UNCLEAR = "DATE_UNCLEAR"
    ORDER_REFERENCE_UNCLEAR = "ORDER_REFERENCE_UNCLEAR"


class Ambiguity(ContractModel):
    field: FieldPath = Field(description="Path inside `fields`, e.g. `items[0].productMention`.")
    mention: ShortText = Field(description="The words that are ambiguous.")
    reason: AmbiguityReason
    candidates: list[ShortText] = Field(
        default_factory=list,
        max_length=10,
        description="Possible hint names. Only names sent in `hints` are kept.",
    )
