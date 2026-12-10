"""P02 gate: strict v1 schema, decimal strings, no fabricated IDs, golden fixtures."""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest
from pydantic import ValidationError

from app.config import Settings
from app.contract.v1 import ExtractionBody, ExtractionRequest, ExtractionResponse
from app.providers.mock import load_fixtures
from tests.conftest import FIXTURES_DIR

FIXTURES = load_fixtures(FIXTURES_DIR)


def _without_latency(response: dict[str, Any]) -> dict[str, Any]:
    response = copy.deepcopy(response)
    response["metadata"].pop("latencyMs")
    return response


# ------------------------------------------------------------------ golden fixtures end to end


@pytest.mark.parametrize("fixture", FIXTURES, ids=[f["_file"] for f in FIXTURES])
def test_golden_fixture(post, fixture: dict[str, Any]) -> None:
    r = post(fixture["request"])
    assert r.status_code == 200, r.text

    expected_body = fixture.get("expectedBody", fixture["providerOutput"])
    expected = ExtractionResponse.model_validate(
        {
            **expected_body,
            "requestId": fixture["request"]["requestId"],
            "schemaVersion": "1",
            "metadata": {
                "provider": "mock",
                "modelVersion": "mock-fixtures-v1",
                "promptVersion": Settings(_env_file=None).prompt_version,
                "latencyMs": 0,
            },
        }
    ).model_dump(mode="json")
    assert _without_latency(r.json()) == _without_latency(expected)


def test_response_always_has_every_key(post, base_request) -> None:
    body = post(base_request).json()
    assert set(body) == {
        "status",
        "intent",
        "fields",
        "detectedIntents",
        "missingFields",
        "ambiguities",
        "unsupportedReason",
        "requestId",
        "schemaVersion",
        "metadata",
    }


def test_unknown_transcript_is_unsupported(post, base_request) -> None:
    base_request["transcript"] = "something the mock has never heard"
    body = post(base_request).json()
    assert body["status"] == "UNSUPPORTED" and body["unsupportedReason"] == "UNKNOWN_REQUEST"


# ------------------------------------------------------------------ request strictness (422)


def _mutate(base: dict[str, Any], path: str, value: Any) -> dict[str, Any]:
    body = copy.deepcopy(base)
    node = body
    *parents, last = path.split(".")
    for key in parents:
        node = node[key]
    if value is _DELETE:
        del node[last]
    else:
        node[last] = value
    return body


_DELETE = object()


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("unexpectedField", "x"),
        ("schemaVersion", "2"),
        ("schemaVersion", 1),
        ("locale", "xx-YY"),
        ("allowedIntents", []),
        ("allowedIntents", ["CREATE_ORDER", "CREATE_ORDER"]),
        ("allowedIntents", ["DROP_TABLE"]),
        ("transcript", ""),
        ("transcript", "x" * 2001),
        ("transcript", _DELETE),
        ("captureContext.capturedAt", "2026-12-10T04:00:00"),  # no offset
        ("captureContext.timezone", "Mars/Olympus"),
        ("captureContext.extra", 1),
        ("hints.customers", [{"name": "A", "id": "123"}]),  # IDs never go to the model
        ("hints.products", [{"name": "A", "unit": "PETI"}]),
        ("hints.customers", [{"name": f"c{i}"} for i in range(201)]),
    ],
)
def test_invalid_request_is_422(post, base_request, path: str, value: Any) -> None:
    r = post(_mutate(base_request, path, value))
    assert r.status_code == 422, r.text
    assert r.json()["code"] == "CONTRACT_VIOLATION"


def test_snake_case_keys_rejected(post, make_token, base_request) -> None:
    body = copy.deepcopy(base_request)
    body["capture_context"] = body.pop("captureContext")
    r = post(body, token=make_token(base_request["requestId"]))
    assert r.status_code == 422


def test_422_never_echoes_transcript(post, base_request) -> None:
    base_request["transcript"] = "SECRET-CUSTOMER-NAME " + "x" * 2000
    r = post(base_request)
    assert r.status_code == 422
    assert "SECRET-CUSTOMER-NAME" not in r.text


# ------------------------------------------------------------------ provider output strictness (502)

CASH_OK = {
    "status": "OK",
    "intent": "RECORD_CASH_RECEIPT",
    "fields": {"customerMention": {"text": "Ramesh"}, "amount": "5000", "currency": "INR", "method": "CASH"},
}


def _with(path: str, value: Any) -> dict[str, Any]:
    return _mutate(CASH_OK, path, value)


@pytest.mark.parametrize(
    "output",
    [
        _with("fields.amount", 5000),  # numbers must be decimal strings
        _with("fields.amount", 5000.5),
        _with("fields.amount", "5,000"),
        _with("fields.amount", "-5000"),
        _with("fields.amount", "0"),
        _with("fields.amount", "50.123"),  # paise precision only
        _with("fields.customerId", "a1b2"),  # fabricated ID
        _with("fields.customerMention", {"text": "Ramesh", "id": "a1b2"}),
        _with("fields.currency", "USD"),
        _with("fields.method", "UPI"),  # cash receipt is always CASH
        _with("intent", "CREATE_ORDER"),  # fields don't fit the declared intent
        _with("intent", "DELETE_EVERYTHING"),
        _with("status", "UNSUPPORTED"),  # UNSUPPORTED cannot carry fields
        _with("missingFields", ["customerId"]),  # path not in this intent
        _with("confirmed", True),  # model cannot inject a confirmation flag
        {"status": "NEEDS_SPLIT", "detectedIntents": ["CREATE_ORDER"]},
        {"status": "UNSUPPORTED"},
        {"status": "OK", "intent": "RECORD_CASH_RECEIPT"},
    ],
)
def test_invalid_model_output_rejected(output: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        ExtractionBody.model_validate(output)


@pytest.mark.parametrize(
    ("unit", "valid"),
    [("BAG", True), ("KG", True), ("SET", True), ("PETI", False), ("bag", False), ("KGS", False)],
)
def test_unit_enum_is_closed(unit: str, valid: bool) -> None:
    output = {
        "status": "OK",
        "intent": "CREATE_ORDER",
        "fields": {"items": [{"productMention": {"text": "cement"}, "quantity": "5", "unit": unit}]},
    }
    if valid:
        ExtractionBody.model_validate(output)
    else:
        with pytest.raises(ValidationError):
            ExtractionBody.model_validate(output)


@pytest.mark.parametrize(
    ("date", "valid"),
    [
        ({"raw": "kal", "kind": "RELATIVE_DAY", "offsetDays": 1}, True),
        ({"raw": "agle Monday", "kind": "WEEKDAY", "weekday": "MONDAY", "modifier": "NEXT"}, True),
        ({"raw": "15 tarikh", "kind": "ABSOLUTE", "day": 15}, True),
        ({"raw": "29 Feb", "kind": "ABSOLUTE", "day": 29, "month": 2}, True),
        ({"raw": "kal", "kind": "RELATIVE_DAY"}, False),
        ({"raw": "kal", "kind": "RELATIVE_DAY", "offsetDays": "1"}, False),
        ({"raw": "Monday", "kind": "WEEKDAY", "weekday": "MONDAY", "offsetDays": 4}, False),
        ({"raw": "30 Feb", "kind": "ABSOLUTE", "day": 30, "month": 2}, False),
        ({"raw": "2027", "kind": "ABSOLUTE", "day": 1, "year": 2027}, False),
        ({"raw": "x", "kind": "RESOLVED", "date": "2026-12-11"}, False),  # model may not resolve dates
    ],
)
def test_date_expressions(date: dict[str, Any], valid: bool) -> None:
    output = {"status": "OK", "intent": "CREATE_ORDER", "fields": {"requestedDate": date}}
    if valid:
        ExtractionBody.model_validate(output)
    else:
        with pytest.raises(ValidationError):
            ExtractionBody.model_validate(output)


def test_modify_order_change_ops_are_consistent() -> None:
    bad = {
        "status": "OK",
        "intent": "MODIFY_ORDER",
        "fields": {
            "orderReference": {"orderNumberMention": "1042"},
            "changes": [{"op": "CHANGE_PROMISED_DATE", "quantity": "5"}],
        },
    }
    with pytest.raises(ValidationError):
        ExtractionBody.model_validate(bad)
    bad["fields"]["orderReference"] = {}
    bad["fields"]["changes"] = []
    with pytest.raises(ValidationError):
        ExtractionBody.model_validate(bad)


def test_invalid_model_output_returns_502(post, base_request, client, monkeypatch) -> None:
    provider = client.app.state.provider

    async def broken(_request):
        from app.providers.base import ProviderResult

        return ProviderResult(output=_with("fields.amount", 5000), model_version="broken")

    monkeypatch.setattr(provider, "extract", broken)
    r = post(base_request)
    assert r.status_code == 502
    assert r.json()["code"] == "INVALID_MODEL_OUTPUT" and r.json()["retryable"] is False


def test_fixtures_are_valid_json_and_unique_request_ids() -> None:
    ids = [f["request"]["requestId"] for f in FIXTURES]
    assert len(ids) == len(set(ids))
    for f in FIXTURES:
        ExtractionRequest.model_validate(f["request"])
        ExtractionBody.model_validate(f["providerOutput"])
        json.dumps(f, ensure_ascii=False)
