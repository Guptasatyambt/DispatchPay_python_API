"""Deterministic checks applied to (already schema-valid) model output.

The model proposes; these rules decide what may leave the service. They operate on the
camelCase JSON form and return a new dict.

P02 guards:
* intent must be in the request's allowedIntents, else UNSUPPORTED / INTENT_NOT_ALLOWED;
* matchedHint / ambiguity candidates may only name hints Spring actually sent;
* a mention flagged in ``ambiguities`` never keeps a matchedHint (no silent guess);
* a path flagged in ``ambiguities`` is not also listed in ``missingFields``.

P04 guards:
* a plain/THIS weekday that is the capture day itself ("Monday ko" said on a Monday) is
  ambiguous (today or next week): the date is removed and flagged DATE_UNCLEAR;
* every absent required field (per intent, per item, per change op) is listed in
  ``missingFields`` even if the model forgot to say so.

P05 guards (``payment_rules``), run first so that a re-classified intent is still permission-checked:
* money not received / only promised never becomes a receipt, cheque, allocation or claim;
* an electronic or cheque payment never becomes cash; a hearsay credit never becomes verified.

P06 guards (``query_rules``), run first of all:
* SQL in the transcript is always UNSUPPORTED / ARBITRARY_QUERY;
* a question never leaves as a mutation: it becomes the read-only query that answers it.
"""

from __future__ import annotations

import copy
import logging
from typing import Any
from zoneinfo import ZoneInfo

from app.contract.v1 import ExtractionRequest, ExtractionStatus, UnsupportedReason
from app.extraction.payment_rules import apply_payment_gates
from app.extraction.query_rules import apply_query_gates
from app.observability import log_fields

log = logging.getLogger(__name__)

# Which hint list each mention key may match. Mentions not listed here (supplier, bank) have no hints.
_HINT_TYPE_BY_KEY = {
    "customerMention": "customers",
    "productMention": "products",
    "godownMention": "godowns",
}


def apply_guards(body: dict[str, Any], request: ExtractionRequest) -> dict[str, Any]:
    body = copy.deepcopy(body)
    body = apply_query_gates(body, request.transcript)
    body = apply_payment_gates(body, request.transcript)
    body = _intent_must_be_allowed(body, request)
    if body.get("status") == ExtractionStatus.OK:
        _restrict_hint_references(body, request)
        _same_day_weekday_is_unclear(body, request)
        _ambiguous_mentions_have_no_match(body)
        _required_fields_are_present_or_missing(body)
        _ambiguous_paths_are_not_also_missing(body)
    return body


# Required fields per intent. A tuple means "any one of these". Kept in step with the prompt's
# "Required fields" section; this guard is the enforcement, the prompt is only guidance.
_REQUIRED: dict[str, list[str | tuple[str, ...]]] = {
    "CREATE_ORDER": ["customerMention", "items"],
    "CREATE_DISPATCH": [("customerMention", "orderReference"), ("items", "orderReference")],
    "MODIFY_ORDER": ["orderReference", "changes"],
    "MARK_ORDER_COMPLETE": ["orderReference"],
    "QUERY_ORDER_STATUS": ["orderReference"],
    "RECORD_CASH_RECEIPT": ["customerMention", "amount"],
    "SUBMIT_PAYMENT_CLAIM": ["customerMention", "amount"],
    "RECORD_CHEQUE": ["customerMention", "amount"],
    "ALLOCATE_VERIFIED_CREDIT": [("customerMention", "invoiceMention"), "amount"],
    "QUERY_OUTSTANDING": ["customerMention"],
    "RECORD_STOCK_INWARD": ["items"],
    "RECORD_RETURN": ["customerMention", "items"],
    "QUERY_STOCK_BALANCE": ["productMention"],
}
_ITEM_REQUIRED = ("productMention", "quantity", "unit")
_CHANGE_REQUIRED = {
    "ADD_ITEM": ("productMention", "quantity", "unit"),
    "REMOVE_ITEM": ("productMention",),
    "CHANGE_QUANTITY": ("productMention", "quantity"),
    "CHANGE_REQUESTED_DATE": ("date",),
    "CHANGE_PROMISED_DATE": ("date",),
}


def _required_fields_are_present_or_missing(body: dict[str, Any]) -> None:
    """An absent required field is always reported, so Spring can never treat an incomplete
    proposal as ready to confirm, whatever the model claimed."""
    fields = body.get("fields") or {}
    covered = set(body.get("missingFields", [])) | {a["field"] for a in body.get("ambiguities", [])}
    added: list[str] = []

    def require(path: str, value: Any) -> None:
        if value in (None, [], {}) and path not in covered:
            added.append(path)
            covered.add(path)

    for rule in _REQUIRED.get(body.get("intent", ""), []):
        options = rule if isinstance(rule, tuple) else (rule,)
        if all(fields.get(o) in (None, [], {}) for o in options):
            require(options[0], None)
    for i, item in enumerate(fields.get("items") or []):
        for key in _ITEM_REQUIRED:
            require(f"items[{i}].{key}", item.get(key))
    for i, change in enumerate(fields.get("changes") or []):
        for key in _CHANGE_REQUIRED.get(change.get("op", ""), ()):
            require(f"changes[{i}].{key}", change.get(key))

    if added:
        body["missingFields"] = [*body.get("missingFields", []), *added]
        log.info("guard_required_missing_added", extra=log_fields(paths=added))


_WEEKDAYS = ["MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY"]


def _same_day_weekday_is_unclear(body: dict[str, Any], request: ExtractionRequest) -> None:
    ctx = request.capture_context
    today = _WEEKDAYS[ctx.captured_at.astimezone(ZoneInfo(ctx.timezone)).weekday()]
    flagged: list[tuple[str, str]] = []

    def walk(node: Any, path: str) -> None:
        if isinstance(node, list):
            for i, item in enumerate(node):
                walk(item, f"{path}[{i}]")
            return
        if not isinstance(node, dict):
            return
        for key, value in list(node.items()):
            child = f"{path}.{key}" if path else key
            if (
                isinstance(value, dict)
                and value.get("kind") == "WEEKDAY"
                and value.get("weekday") == today
                and value.get("modifier") != "NEXT"
            ):
                node[key] = None
                flagged.append((child, value.get("raw", today)))
            else:
                walk(value, child)
        # An order reference whose only content was that date no longer points anywhere.
        ref = node.get("orderReference")
        if isinstance(ref, dict) and not any(ref.get(k) for k in ("orderNumberMention", "customerMention", "date")):
            node["orderReference"] = None

    walk(body.get("fields"), "")
    existing = {(a["field"], a["reason"]) for a in body.get("ambiguities", [])}
    for path, raw in flagged:
        if (path, "DATE_UNCLEAR") not in existing:
            body.setdefault("ambiguities", []).append(
                {"field": path, "mention": raw, "reason": "DATE_UNCLEAR", "candidates": []}
            )
    if flagged:
        log.info("guard_same_day_weekday", extra=log_fields(count=len(flagged)))


def _resolve(node: Any, path: str) -> Any:
    """Follow a FieldPath like ``items[0].productMention`` inside ``fields``; None if absent."""
    for segment in path.split("."):
        name, _, index = segment.partition("[")
        node = node.get(name) if isinstance(node, dict) else None
        if index:
            i = int(index.rstrip("]"))
            node = node[i] if isinstance(node, list) and i < len(node) else None
        if node is None:
            return None
    return node


def _ambiguous_mentions_have_no_match(body: dict[str, Any]) -> None:
    """No silent guess: a mention flagged as ambiguous must not also carry a chosen hint."""
    cleared = 0
    for ambiguity in body.get("ambiguities", []):
        mention = _resolve(body.get("fields"), ambiguity["field"])
        if isinstance(mention, dict) and mention.get("matchedHint") is not None:
            mention["matchedHint"] = None
            cleared += 1
    if cleared:
        log.info("guard_ambiguous_match_cleared", extra=log_fields(count=cleared))


def _ambiguous_paths_are_not_also_missing(body: dict[str, Any]) -> None:
    flagged = {a["field"] for a in body.get("ambiguities", [])}
    body["missingFields"] = [p for p in body.get("missingFields", []) if p not in flagged]


def _intent_must_be_allowed(body: dict[str, Any], request: ExtractionRequest) -> dict[str, Any]:
    if body.get("status") != ExtractionStatus.OK or body.get("intent") in request.allowed_intents:
        return body
    log.info("guard_intent_not_allowed", extra=log_fields(intent=body.get("intent")))
    return {
        "status": ExtractionStatus.UNSUPPORTED.value,
        "unsupportedReason": UnsupportedReason.INTENT_NOT_ALLOWED.value,
    }


def _restrict_hint_references(body: dict[str, Any], request: ExtractionRequest) -> None:
    names = {
        "customers": {h.name for h in request.hints.customers},
        "products": {h.name for h in request.hints.products},
        "godowns": {h.name for h in request.hints.godowns},
    }
    dropped = 0

    def walk(node: Any) -> None:
        nonlocal dropped
        if isinstance(node, list):
            for item in node:
                walk(item)
            return
        if not isinstance(node, dict):
            return
        for key, value in node.items():
            if isinstance(value, dict) and key.endswith("Mention") and value.get("matchedHint") is not None:
                allowed = names.get(_HINT_TYPE_BY_KEY.get(key, ""), set())
                if value["matchedHint"] not in allowed:
                    value["matchedHint"] = None
                    dropped += 1
            walk(value)

    walk(body.get("fields"))

    all_names = set().union(*names.values())
    for ambiguity in body.get("ambiguities", []):
        kept = [c for c in ambiguity.get("candidates", []) if c in all_names]
        dropped += len(ambiguity.get("candidates", [])) - len(kept)
        ambiguity["candidates"] = kept

    if dropped:
        log.warning("guard_unknown_hint_dropped", extra=log_fields(count=dropped))
