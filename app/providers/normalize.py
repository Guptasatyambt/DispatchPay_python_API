"""Cleanup of raw LLM JSON before it is validated against the strict v1 contract.

Only BENIGN rewrites live here: removing things that carry no meaning or that the declared
status/op makes irrelevant. Anything that could change what the user asked for is left in
place, so the contract rejects it (502) instead of it being silently "fixed".
"""

from __future__ import annotations

from typing import Any

_NULLISH_STRINGS = {"", "null", "none", "n/a"}
_DATE_OPS = {"CHANGE_REQUESTED_DATE", "CHANGE_PROMISED_DATE"}
_OK_ONLY_KEYS = ("intent", "fields", "missingFields", "ambiguities")


def strip_nulls(value: Any) -> Any:
    """Drop null values, and strings like "null" that models emit when a key cannot be null."""
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if item is None or (isinstance(item, str) and item.strip().lower() in _NULLISH_STRINGS):
                continue
            out[key] = strip_nulls(item)
        return out
    if isinstance(value, list):
        return [strip_nulls(v) for v in value]
    return value


def _drop_empty_containers(value: Any) -> Any:
    if isinstance(value, dict):
        cleaned = {k: _drop_empty_containers(v) for k, v in value.items()}
        return {k: v for k, v in cleaned.items() if v not in ({}, [])}
    if isinstance(value, list):
        return [_drop_empty_containers(v) for v in value]
    return value


def _drop_empty(output: dict[str, Any], *keys: str) -> None:
    for key in keys:
        if key in output and output[key] in ({}, []):
            output.pop(key)


def normalize_output(raw: dict[str, Any]) -> dict[str, Any]:
    output = strip_nulls(raw)
    status = output.get("status")

    # Parts that the declared status makes irrelevant: Spring never reads them, so dropping is benign.
    if status == "OK":
        output.pop("unsupportedReason", None)
        output.pop("detectedIntents", None)
    elif status in {"UNSUPPORTED", "NEEDS_SPLIT"}:
        for key in _OK_ONLY_KEYS:
            output.pop(key, None)
        if status == "UNSUPPORTED":
            output.pop("detectedIntents", None)
        else:
            output.pop("unsupportedReason", None)
    _drop_empty(output, "detectedIntents", "missingFields", "ambiguities")

    # Empty lists/objects inside fields carry no information (e.g. `changes: []` on a dispatch, leaked
    # from another intent's shape). Dropping them is benign: absent required fields are then reported
    # by the required-fields guard instead of failing the whole answer.
    fields = output.get("fields")
    if isinstance(fields, dict):
        output["fields"] = fields = _drop_empty_containers(fields)

    # "X ka order bana do": models sometimes file X as a reference to an existing order. A NEW order
    # has no order reference, so a reference that holds only a customer is that order's customer.
    # Anything more (an order number, a date) is left in place for the contract to reject.
    if output.get("intent") == "CREATE_ORDER" and isinstance(fields, dict):
        ref = fields.get("orderReference")
        if isinstance(ref, dict) and set(ref) == {"customerMention"} and "customerMention" not in fields:
            fields["customerMention"] = fields.pop("orderReference")["customerMention"]

    # A date change applies to the whole order: product/quantity/unit on it are noise.
    if isinstance(fields, dict) and isinstance(fields.get("changes"), list):
        for change in fields["changes"]:
            if isinstance(change, dict) and change.get("op") in _DATE_OPS:
                for key in ("productMention", "quantity", "unit"):
                    change.pop(key, None)
    return output
