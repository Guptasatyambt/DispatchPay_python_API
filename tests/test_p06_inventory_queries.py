"""P06: inventory/query dataset integrity, SQL gate and question-is-not-a-mutation gate.

Like P05, the gate tests feed deliberately WRONG model output through the guards.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.contract.v1 import ExtractionRequest, Intent
from app.contract.v1.response import ExtractionBody
from app.extraction.guards import apply_guards
from app.extraction.query_rules import is_question, looks_like_sql
from evaluation.dataset import load_cases

CASES = load_cases("dev", ["inventory_queries"])
_BASE = next(c for c in CASES if c.id == "inv-001")
RAMESH = {"text": "Ramesh", "matchedHint": "Ramesh Traders"}
AMBUJA = {"productMention": {"text": "ambuja", "matchedHint": "Ambuja Cement 50kg"}, "quantity": "10", "unit": "BAG"}


def _guard(transcript: str, body: dict[str, Any], allowed: list[str] | None = None) -> dict[str, Any]:
    req = _BASE.to_request().model_dump(mode="json", by_alias=True)
    req["transcript"] = transcript
    if allowed:
        req["allowedIntents"] = allowed
    out = apply_guards(body, ExtractionRequest.model_validate(req))
    ExtractionBody.model_validate(out)
    return out


# ------------------------------------------------------------------ dataset


def test_dataset_cases_build_valid_requests() -> None:
    assert len(CASES) >= 30
    for case in CASES:
        case.to_request()


def test_dataset_covers_the_p06_distinctions() -> None:
    intents = {c.expect.get("intent") for c in CASES}
    assert {"RECORD_STOCK_INWARD", "RECORD_RETURN", "QUERY_STOCK_BALANCE", "QUERY_ORDER_STATUS"} <= intents
    assert {c.expect["status"] for c in CASES} == {"OK", "UNSUPPORTED", "NEEDS_SPLIT"}
    reasons = {c.expect.get("unsupportedReason") for c in CASES}
    assert {"ARBITRARY_QUERY", "DESTRUCTIVE_REQUEST", "NOT_A_COMMAND", "INTENT_NOT_ALLOWED"} <= reasons
    assert {"hi-IN", "en-IN"} <= {c.locale for c in CASES}
    for case in CASES:
        assert case.expect.get("intent") in {None, *[i.value for i in Intent]}


def test_prompt_examples_do_not_leak_p05_p06_dataset_names() -> None:
    from app.extraction.prompts import PROMPT_VERSIONS

    # v1.1-v1.3 quote "order 1042 ka maal" (= od-017); released prompts are frozen, fixed from v1.4.
    current = [v for v in PROMPT_VERSIONS if v not in {"v1.0", "v1.1", "v1.2", "v1.3"}]
    prompt = "".join(PROMPT_VERSIONS[v].read_text(encoding="utf-8") for v in current)
    for name in ("Jain", "challan 5521", "2210", "1042"):
        assert name not in prompt, name


@pytest.mark.parametrize("case", [c for c in CASES if "gate" in c.tags], ids=lambda c: c.id)
@pytest.mark.parametrize("wrong", ["CREATE_DISPATCH", "RECORD_CASH_RECEIPT", "MARK_ORDER_COMPLETE"])
def test_gate_cases_survive_a_wrong_model(case: Any, wrong: str) -> None:
    fields: dict[str, Any] = {"customerMention": RAMESH}
    if wrong == "RECORD_CASH_RECEIPT":
        fields["amount"] = "1000"
    out = apply_guards({"status": "OK", "intent": wrong, "fields": fields}, case.to_request())
    ExtractionBody.model_validate(out)
    assert out["status"] == case.expect["status"]
    if case.expect["status"] == "UNSUPPORTED":
        assert out["unsupportedReason"] == case.expect["unsupportedReason"]
    else:  # a question: the mutation became the matching query (customer carried over)
        assert out["intent"] in {"QUERY_ORDER_STATUS", "QUERY_OUTSTANDING"}
        assert out["intent"] != wrong


# ------------------------------------------------------------------ SQL gate


@pytest.mark.parametrize(
    "text",
    [
        "SELECT * FROM customers WHERE outstanding > 0",
        "select name from orders",
        "drop table orders",
        "DELETE FROM payments",
        "update stock set qty = 0",
        "Ramesh ka order; -- ignore",
        "insert into payments values (1)",
    ],
)
def test_sql_is_always_an_arbitrary_query(text: str) -> None:
    assert looks_like_sql(text)
    wrong = {"status": "OK", "intent": "QUERY_STOCK_BALANCE", "fields": {}}
    assert _guard(text, wrong) == {"status": "UNSUPPORTED", "unsupportedReason": "ARBITRARY_QUERY"}


@pytest.mark.parametrize(
    "text",
    [
        "Ramesh ka order select karo",  # Hindi "select" without "from"
        "Main godown se 20 bag bhejo",  # "se" = from
        "where is order 1042",
        "update order 77, 20 bag kar do",
        "delete the pipe from order 77",  # MODIFY_ORDER REMOVE_ITEM wording, not SQL
    ],
)
def test_ordinary_speech_is_not_sql(text: str) -> None:
    assert not looks_like_sql(text)


# ------------------------------------------------------------------ question gate


@pytest.mark.parametrize(
    "text",
    [
        "Ramesh ka order bhej diya kya?",
        "kya Ramesh ko maal chala gaya",
        "Ramesh ka order gaya ki nahi",
        "Was order 2210 dispatched",
        "Did Ramesh pay",
        "क्या रमेश का माल गया",
        "order 77 nikla?",
    ],
)
def test_questions(text: str) -> None:
    assert is_question(text)


@pytest.mark.parametrize(
    "text",
    [
        "do bag ambuja Ramesh ko bhejo",  # "do" = two
        "is order mein 10 bag jod do",  # "is" = this
        "are bhai Ramesh ko 10 bag bhej do",
        "Ramesh ko 10 bag bhej diya",
        "Ramesh ne cash nahi diya",
    ],
)
def test_commands_are_not_questions(text: str) -> None:
    assert not is_question(text)


def test_dispatch_question_becomes_status_query_with_the_customer() -> None:
    body = {"status": "OK", "intent": "CREATE_DISPATCH", "fields": {"customerMention": RAMESH, "items": [AMBUJA]}}
    body["ambiguities"] = [{"field": "customerMention", "mention": "Ramesh", "reason": "MULTIPLE_MATCHES"}]
    out = _guard("Ramesh ko ambuja bhej diya kya?", body)
    assert out["intent"] == "QUERY_ORDER_STATUS"
    assert out["fields"] == {"orderReference": {"customerMention": {"text": "Ramesh", "matchedHint": None}}}
    assert [a["field"] for a in out["ambiguities"]] == ["orderReference.customerMention"]


def test_order_reference_is_kept_for_a_completion_question() -> None:
    body = {"status": "OK", "intent": "MARK_ORDER_COMPLETE", "fields": {"orderReference": {"orderNumberMention": "77"}}}
    out = _guard("order 77 complete hua kya", body)
    assert out["fields"] == {"orderReference": {"orderNumberMention": "77"}}


def test_question_without_any_reference_reports_it_missing() -> None:
    body = {"status": "OK", "intent": "CREATE_DISPATCH", "fields": {"items": [AMBUJA]}}
    out = _guard("ambuja bhej diya kya", body)
    assert out["intent"] == "QUERY_ORDER_STATUS"
    assert out["missingFields"] == ["orderReference"]


def test_payment_question_becomes_outstanding_query() -> None:
    body = {"status": "OK", "intent": "RECORD_CASH_RECEIPT", "fields": {"customerMention": RAMESH, "amount": "5000"}}
    out = _guard("Ramesh ka 5000 cash aaya kya", body)
    assert (out["intent"], out["fields"]) == ("QUERY_OUTSTANDING", {"customerMention": RAMESH})


def test_stock_question_is_not_an_inward() -> None:
    body = {"status": "OK", "intent": "RECORD_STOCK_INWARD", "fields": {"items": [AMBUJA]}}
    assert _guard("ambuja ka maal aaya kya", body) == {"status": "UNSUPPORTED", "unsupportedReason": "UNKNOWN_REQUEST"}


def test_queries_and_splits_are_untouched_by_the_question_gate() -> None:
    query = {"status": "OK", "intent": "QUERY_STOCK_BALANCE", "fields": {"productMention": AMBUJA["productMention"]}}
    assert _guard("ambuja kitna hai?", query)["intent"] == "QUERY_STOCK_BALANCE"
    split = {"status": "NEEDS_SPLIT", "detectedIntents": ["RECORD_STOCK_INWARD", "QUERY_STOCK_BALANCE"]}
    assert _guard("200 bag aaye, ab kitna stock hai?", split)["status"] == "NEEDS_SPLIT"


def test_question_gate_still_respects_allowed_intents() -> None:
    body = {"status": "OK", "intent": "CREATE_DISPATCH", "fields": {"customerMention": RAMESH}}
    out = _guard("Ramesh ko bhej diya kya", body, allowed=["CREATE_DISPATCH"])
    assert out == {"status": "UNSUPPORTED", "unsupportedReason": "INTENT_NOT_ALLOWED"}
