"""Cleanup of raw LLM output and the no-silent-guess guards, from real Gemini answers (2026-12-10)."""

from __future__ import annotations

import json

from app.contract.v1 import ExtractionBody, ExtractionRequest
from app.extraction.guards import apply_guards
from app.providers.llm_schema import extraction_output_schema
from app.providers.normalize import normalize_output
from tests.conftest import load_fixture


def _request(name: str) -> ExtractionRequest:
    return ExtractionRequest.model_validate(load_fixture(name)["request"])


def test_text_null_and_empty_strings_are_dropped() -> None:
    raw = {
        "status": "OK",
        "intent": "CREATE_ORDER",
        "fields": {
            "items": [{"productMention": {"text": "Apex", "matchedHint": "null"}, "quantity": "20", "rate": ""}]
        },
    }
    out = normalize_output(raw)
    assert out["fields"]["items"][0] == {"productMention": {"text": "Apex"}, "quantity": "20"}
    ExtractionBody.model_validate(out)


def test_status_irrelevant_parts_are_dropped() -> None:
    ok = normalize_output(
        {"status": "OK", "intent": "QUERY_OUTSTANDING", "fields": {}, "unsupportedReason": "UNKNOWN_REQUEST"}
    )
    assert "unsupportedReason" not in ok
    unsupported = normalize_output(
        {"status": "UNSUPPORTED", "unsupportedReason": "NOT_A_COMMAND", "intent": "CREATE_ORDER", "fields": {}}
    )
    assert unsupported == {"status": "UNSUPPORTED", "unsupportedReason": "NOT_A_COMMAND"}
    split = normalize_output({"status": "NEEDS_SPLIT", "detectedIntents": ["CREATE_ORDER", "RECORD_CASH_RECEIPT"],
                              "missingFields": [], "unsupportedReason": "UNKNOWN_REQUEST"})  # fmt: skip
    ExtractionBody.model_validate(split)


def test_date_change_drops_product_noise() -> None:
    raw = {  # real Gemini answer for fixture 09 with the per-intent schema
        "status": "OK",
        "intent": "MODIFY_ORDER",
        "fields": {
            "orderReference": {"orderNumberMention": "1042"},
            "changes": [
                {"op": "CHANGE_QUANTITY", "productMention": {"text": "Ambuja cement"}, "quantity": "80", "unit": "BAG"},
                {
                    "op": "CHANGE_PROMISED_DATE",
                    "productMention": {"text": "Ambuja cement"},
                    "date": {"raw": "15th", "kind": "ABSOLUTE", "day": 15},
                },
            ],
        },
    }
    out = normalize_output(raw)
    assert out["fields"]["changes"][1] == {
        "op": "CHANGE_PROMISED_DATE",
        "date": {"raw": "15th", "kind": "ABSOLUTE", "day": 15},
    }
    ExtractionBody.model_validate(out)


def test_meaningful_wrong_fields_are_not_silently_fixed() -> None:
    # Real Gemini answer with the old flat schema: quantity "40" landed in paymentReferenceMention.
    raw = {
        "status": "OK",
        "intent": "MODIFY_ORDER",
        "fields": {"orderReference": {"orderNumberMention": "7"}, "paymentReferenceMention": "40"},
    }
    out = normalize_output(raw)
    assert out["fields"]["paymentReferenceMention"] == "40"  # left in place -> contract rejects it (502)
    try:
        ExtractionBody.model_validate(out)
    except ValueError:
        return
    raise AssertionError("expected the contract to reject a field from another intent")


def test_ambiguous_mention_loses_its_match() -> None:
    body = {  # real Gemini answer for fixture 10: flagged ambiguous AND picked a brand
        "status": "OK",
        "intent": "MODIFY_ORDER",
        "fields": {
            "orderReference": {"customerMention": {"text": "Ramesh", "matchedHint": "Ramesh Traders"}},
            "changes": [
                {
                    "op": "CHANGE_QUANTITY",
                    "productMention": {"text": "cement", "matchedHint": "Ambuja Cement 50kg"},
                    "quantity": "40",
                    "unit": "BAG",
                }
            ],
        },
        "ambiguities": [
            {
                "field": "changes[0].productMention",
                "mention": "cement",
                "reason": "BRAND_OR_PACK_UNCLEAR",
                "candidates": ["Ambuja Cement 50kg", "UltraTech Cement 50kg"],
            }
        ],
    }
    out = apply_guards(body, _request("modify_order_by_customer_and_date"))
    assert out["fields"]["changes"][0]["productMention"]["matchedHint"] is None
    assert out["fields"]["orderReference"]["customerMention"]["matchedHint"] == "Ramesh Traders"  # untouched


def test_ambiguous_path_not_also_missing() -> None:
    body = {
        "status": "OK",
        "intent": "CREATE_ORDER",
        "fields": {"items": [{"productMention": {"text": "Bisleri"}, "quantity": "5"}]},
        "missingFields": ["items[0].unit", "customerMention"],
        "ambiguities": [{"field": "items[0].unit", "mention": "peti", "reason": "UNIT_UNSUPPORTED", "candidates": []}],
    }
    out = apply_guards(body, _request("create_order_unit_unsupported"))
    assert out["missingFields"] == ["customerMention"]


def test_schema_has_one_branch_per_intent() -> None:
    branches = extraction_output_schema()["properties"]["fields"]["anyOf"]
    assert len(branches) == 13
    assert len(json.dumps(extraction_output_schema())) < 20_000  # Gemini accepted ~17 KB


def test_empty_containers_from_other_intent_shapes_are_dropped() -> None:
    raw = {  # real Gemini answer for eval case od-017
        "status": "OK",
        "intent": "CREATE_DISPATCH",
        "fields": {"orderReference": {"orderNumberMention": "1042"}, "changes": [], "customerMention": {}},
    }
    out = normalize_output(raw)
    assert out["fields"] == {"orderReference": {"orderNumberMention": "1042"}}
    ExtractionBody.model_validate(out)


def test_new_order_customer_filed_as_order_reference_is_lifted() -> None:
    raw = {
        "status": "OK",
        "intent": "CREATE_ORDER",
        "fields": {"orderReference": {"customerMention": {"text": "Mohan"}}, "items": []},
    }
    assert normalize_output(raw)["fields"] == {"customerMention": {"text": "Mohan"}}
    # An order number on a new order is not a customer: left for the contract to reject.
    raw["fields"] = {"orderReference": {"orderNumberMention": "77", "customerMention": {"text": "Mohan"}}}
    assert "orderReference" in normalize_output(raw)["fields"]
