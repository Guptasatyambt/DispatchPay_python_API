"""Output schema handed to the LLM for constrained decoding.

Gemini compiles ``responseJsonSchema`` into a state machine with a size limit ("too many
states" -> HTTP 400). Long array limits, nested nullable unions, integer ranges and long
descriptions all multiply states. So this schema is deliberately COMPACT:

* ``fields`` is an anyOf of one exact object per intent (a flat superset was accepted but made
  the model put values into unrelated fields);
* optional properties instead of nullable ones (absent == null in the v1 contract);
* no maxItems / minimum / maximum / descriptions (the prompt explains, the contract enforces);
* enums only where they matter most (status, intent, unit, reasons, date kinds).

It only steers generation. The real gate is still the strict v1 contract (ExtractionBody),
which the provider output must pass before anything leaves this service.
"""

from __future__ import annotations

from functools import cache
from typing import Any

from app.contract.v1.common import AmbiguityReason, DateKind, Intent, Unit, Weekday, WeekdayModifier
from app.contract.v1.intents import FIELDS_BY_INTENT, ClaimMethod, OrderChangeOp
from app.contract.v1.response import ExtractionStatus, UnsupportedReason


def _enum(values: Any) -> dict[str, Any]:
    return {"type": "string", "enum": [v.value if hasattr(v, "value") else v for v in values]}


def _obj(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "object", "properties": properties, "additionalProperties": False}
    if required:
        schema["required"] = required
    return schema


def _array(items: dict[str, Any]) -> dict[str, Any]:
    return {"type": "array", "items": items}


_STR = {"type": "string"}
_INT = {"type": "integer"}

MENTION = _obj({"text": _STR, "latin": _STR, "matchedHint": _STR}, ["text"])

DATE = _obj(
    {
        "raw": _STR,
        "kind": _enum(DateKind),
        "offsetDays": _INT,
        "weekday": _enum(Weekday),
        "modifier": _enum(WeekdayModifier),
        "day": _INT,
        "month": _INT,
        "year": _INT,
    },
    ["raw", "kind"],
)

LINE_ITEM = _obj({"productMention": MENTION, "quantity": _STR, "unit": _enum(Unit), "rate": _STR})

ORDER_REFERENCE = _obj({"orderNumberMention": _STR, "customerMention": MENTION, "date": DATE})

ORDER_CHANGE = _obj(
    {"op": _enum(OrderChangeOp), "productMention": MENTION, "quantity": _STR, "unit": _enum(Unit), "date": DATE},
    ["op"],
)

_FIELD_SCHEMAS: dict[str, dict[str, Any]] = {
    # mentions
    "customerMention": MENTION,
    "godownMention": MENTION,
    "supplierMention": MENTION,
    "bankMention": MENTION,
    "productMention": MENTION,
    # lists
    "items": _array(LINE_ITEM),
    "changes": _array(ORDER_CHANGE),
    # dates
    "requestedDate": DATE,
    "promisedDate": DATE,
    "dispatchDate": DATE,
    "receivedDate": DATE,
    "claimedDate": DATE,
    "chequeDate": DATE,
    "returnDate": DATE,
    # references
    "orderReference": ORDER_REFERENCE,
    "referenceMention": _STR,
    "chequeNumberMention": _STR,
    "invoiceMention": _STR,
    "paymentReferenceMention": _STR,
    "dispatchReferenceMention": _STR,
    # money
    "amount": _STR,
    "currency": _enum(["INR"]),
    "method": _enum(["CASH", *ClaimMethod]),
}


def superset_field_names() -> set[str]:
    from pydantic.alias_generators import to_camel

    return {to_camel(name) for model in FIELDS_BY_INTENT.values() for name in model.model_fields}


def intent_fields_schema(intent: Intent) -> dict[str, Any]:
    from pydantic.alias_generators import to_camel

    return _obj({to_camel(n): _FIELD_SCHEMAS[to_camel(n)] for n in FIELDS_BY_INTENT[intent].model_fields})


@cache
def extraction_output_schema() -> dict[str, Any]:
    missing = superset_field_names() - set(_FIELD_SCHEMAS)
    if missing:  # keep this schema in step with the contract
        raise RuntimeError(f"llm schema lacks fields: {sorted(missing)}")
    return _obj(
        {
            "status": _enum(ExtractionStatus),
            "intent": _enum(Intent),
            # One exact shape per intent. A single flat superset made small models scatter values into
            # unrelated fields (e.g. a quantity in paymentReferenceMention); anyOf keeps each shape coherent.
            "fields": {"anyOf": [intent_fields_schema(intent) for intent in FIELDS_BY_INTENT]},
            "detectedIntents": _array(_enum(Intent)),
            "missingFields": _array(_STR),
            "ambiguities": _array(
                _obj(
                    {"field": _STR, "mention": _STR, "reason": _enum(AmbiguityReason), "candidates": _array(_STR)},
                    ["field", "mention", "reason"],
                )
            ),
            "unsupportedReason": _enum(UnsupportedReason),
        },
        ["status"],
    )
