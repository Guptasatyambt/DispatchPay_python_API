"""P04: order/dispatch dataset integrity, expectation matcher, same-day weekday guard."""

from __future__ import annotations

from typing import Any

import pytest

from app.contract.v1 import ExtractionRequest, Intent
from app.extraction.guards import apply_guards
from evaluation.dataset import load_cases
from evaluation.matching import match

CASES = load_cases("dev", ["orders_dispatch"])


# ------------------------------------------------------------------ dataset


def test_dataset_cases_build_valid_requests() -> None:
    assert len(CASES) >= 30
    for case in CASES:
        case.to_request()  # raises on invalid locale / timezone / hints


def test_dataset_covers_the_p04_distinctions() -> None:
    intents = {c.expect.get("intent") for c in CASES}
    assert {"CREATE_ORDER", "CREATE_DISPATCH", "MARK_ORDER_COMPLETE", "MODIFY_ORDER"} <= intents
    statuses = {c.expect["status"] for c in CASES}
    assert statuses == {"OK", "UNSUPPORTED", "NEEDS_SPLIT"}
    assert {"hi-IN", "en-IN"} <= {c.locale for c in CASES}
    for case in CASES:
        assert case.expect.get("intent") in {None, *[i.value for i in Intent]}


def test_prompt_examples_do_not_leak_dataset_names() -> None:  # all versions
    from app.extraction.prompts import PROMPT_VERSIONS

    prompt = "".join(PROMPT_VERSIONS[v].read_text(encoding="utf-8") for v in PROMPT_VERSIONS if v != "v1.0")
    for name in ("Ramesh", "Gupta", "Sharma", "Verma", "Khan", "Agarwal", "Ambuja", "UltraTech", "Bisleri"):
        assert name not in prompt, name


# ------------------------------------------------------------------ matcher


@pytest.mark.parametrize(
    ("expected", "actual", "ok"),
    [
        ({"a": 1}, {"a": 1, "b": 2}, True),  # unmentioned keys ignored
        ({"a": None}, {}, True),
        ({"a": None}, {"a": 1}, False),
        ({"items": [{"quantity": "2"}]}, {"items": [{"quantity": "2.0", "unit": "BAG"}]}, True),
        ({"items": [{"quantity": "2"}]}, {"items": [{"quantity": "2"}, {"quantity": "3"}]}, False),
        ({"text": "Gupta ji"}, {"text": "gupta  JI."}, True),
        ({"ambiguities": []}, {"ambiguities": [{"field": "x"}]}, False),
        ({"ambiguities": [{"field": "b"}]}, {"ambiguities": [{"field": "a"}, {"field": "b"}]}, True),
        ({"detectedIntents": ["A", "B"]}, {"detectedIntents": ["B", "A"]}, True),
        ({"detectedIntents": ["A", "B"]}, {"detectedIntents": ["A"]}, False),
        ({"unit": "BAG"}, {"unit": "bag"}, False),  # enums are exact
    ],
)
def test_matcher(expected: dict[str, Any], actual: dict[str, Any], ok: bool) -> None:
    assert (match(expected, actual) == []) is ok


# ------------------------------------------------------------------ same-day weekday guard


def _request(captured_at: str) -> ExtractionRequest:
    case = next(c for c in CASES if c.id == "od-030")
    req = case.to_request().model_dump(mode="json", by_alias=True)
    req["captureContext"]["capturedAt"] = captured_at
    return ExtractionRequest.model_validate(req)


def _order(date: dict[str, Any]) -> dict[str, Any]:
    return {"status": "OK", "intent": "CREATE_ORDER", "fields": {"requestedDate": date}}


MONDAY_IST = "2026-12-14T04:00:00Z"  # Monday 09:30 in Asia/Kolkata
SUNDAY_LATE_UTC = "2026-12-13T20:00:00Z"  # Sunday in UTC but already Monday 01:30 in India


@pytest.mark.parametrize("captured_at", [MONDAY_IST, SUNDAY_LATE_UTC])
@pytest.mark.parametrize("modifier", [None, "THIS"])
def test_same_day_weekday_is_flagged(captured_at: str, modifier: str | None) -> None:
    date = {"raw": "Monday ko", "kind": "WEEKDAY", "weekday": "MONDAY", "modifier": modifier}
    out = apply_guards(_order(date), _request(captured_at))
    assert out["fields"]["requestedDate"] is None
    assert out["ambiguities"] == [
        {"field": "requestedDate", "mention": "Monday ko", "reason": "DATE_UNCLEAR", "candidates": []}
    ]


def test_next_weekday_on_same_day_is_kept() -> None:
    date = {"raw": "agle Monday", "kind": "WEEKDAY", "weekday": "MONDAY", "modifier": "NEXT"}
    out = apply_guards(_order(date), _request(MONDAY_IST))
    assert out["fields"]["requestedDate"] == date


def test_other_weekday_is_kept() -> None:
    date = {"raw": "Friday", "kind": "WEEKDAY", "weekday": "FRIDAY"}
    out = apply_guards(_order(date), _request(MONDAY_IST))
    assert out["fields"]["requestedDate"] == date


def test_same_day_in_order_reference_and_change() -> None:
    body = {
        "status": "OK",
        "intent": "MODIFY_ORDER",
        "fields": {
            "orderReference": {"date": {"raw": "Monday wala", "kind": "WEEKDAY", "weekday": "MONDAY"}},
            "changes": [
                {"op": "CHANGE_REQUESTED_DATE", "date": {"raw": "Monday", "kind": "WEEKDAY", "weekday": "MONDAY"}}
            ],
        },
    }
    out = apply_guards(body, _request(MONDAY_IST))
    assert out["fields"]["orderReference"] is None  # only content was the unclear date
    assert out["fields"]["changes"][0]["date"] is None
    assert {a["field"] for a in out["ambiguities"]} == {"orderReference.date", "changes[0].date"}


# ------------------------------------------------------------------ required-fields guard


def test_incomplete_order_is_reported_missing() -> None:
    body = {  # real Gemini answer for od-007 (customer and items dropped, nothing reported)
        "status": "OK",
        "intent": "CREATE_ORDER",
        "fields": {"godownMention": {"text": "Chhote godown", "matchedHint": "Godown 2"}, "items": []},
    }
    out = apply_guards(body, _request(MONDAY_IST))
    assert out["missingFields"] == ["customerMention", "items"]


def test_item_and_change_level_requirements() -> None:
    body = {
        "status": "OK",
        "intent": "CREATE_ORDER",
        "fields": {
            "customerMention": {"text": "Ramesh"},
            "items": [{"productMention": {"text": "Bisleri"}, "quantity": "5"}, {"quantity": "2", "unit": "BAG"}],
        },
        "ambiguities": [{"field": "items[0].unit", "mention": "peti", "reason": "UNIT_UNSUPPORTED", "candidates": []}],
    }
    out = apply_guards(body, _request(MONDAY_IST))
    assert out["missingFields"] == ["items[1].productMention"]  # items[0].unit is already an ambiguity

    modify = {
        "status": "OK",
        "intent": "MODIFY_ORDER",
        "fields": {"orderReference": {"orderNumberMention": "7"}, "changes": [{"op": "ADD_ITEM", "quantity": "3"}]},
    }
    out = apply_guards(modify, _request(MONDAY_IST))
    assert out["missingFields"] == ["changes[0].productMention", "changes[0].unit"]


def test_dispatch_linked_to_order_needs_no_customer_or_items() -> None:
    body = {"status": "OK", "intent": "CREATE_DISPATCH", "fields": {"orderReference": {"orderNumberMention": "1042"}}}
    assert apply_guards(body, _request(MONDAY_IST)).get("missingFields", []) == []
    body = {"status": "OK", "intent": "CREATE_DISPATCH", "fields": {}}
    assert apply_guards(body, _request(MONDAY_IST))["missingFields"] == ["customerMention", "items"]
