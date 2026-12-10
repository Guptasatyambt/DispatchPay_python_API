"""P05: payment dataset integrity and the deterministic payment gates.

The gate tests feed deliberately WRONG model output through the guards: the PRD's P05 gates
("payment not received" never a receipt; a bank claim never a verified payment) must hold
whatever the model says.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.contract.v1 import ExtractionRequest, Intent
from app.contract.v1.response import ExtractionBody
from app.extraction.guards import apply_guards
from app.extraction.payment_rules import clauses, instruments, negates_receipt
from evaluation.dataset import load_cases

CASES = load_cases("dev", ["payments"])
_BASE = next(c for c in CASES if c.id == "pay-001")


def _request(transcript: str, allowed: list[str] | None = None) -> ExtractionRequest:
    req = _BASE.to_request().model_dump(mode="json", by_alias=True)
    req["transcript"] = transcript
    if allowed:
        req["allowedIntents"] = allowed
    return ExtractionRequest.model_validate(req)


def _guard(transcript: str, body: dict[str, Any], allowed: list[str] | None = None) -> dict[str, Any]:
    out = apply_guards(body, _request(transcript, allowed))
    ExtractionBody.model_validate(out)  # whatever the gates produce is still a valid v1 body
    return out


RAMESH = {"text": "Ramesh", "matchedHint": "Ramesh Traders"}


def _ok(intent: str, **fields: Any) -> dict[str, Any]:
    return {"status": "OK", "intent": intent, "fields": {"customerMention": RAMESH, **fields}}


# ------------------------------------------------------------------ dataset


def test_dataset_cases_build_valid_requests() -> None:
    assert len(CASES) >= 30
    for case in CASES:
        case.to_request()


def test_dataset_covers_the_p05_distinctions() -> None:
    intents = {c.expect.get("intent") for c in CASES}
    payment = {"RECORD_CASH_RECEIPT", "SUBMIT_PAYMENT_CLAIM", "RECORD_CHEQUE", "ALLOCATE_VERIFIED_CREDIT"}
    assert payment | {"QUERY_OUTSTANDING"} <= intents
    assert {c.expect["status"] for c in CASES} == {"OK", "UNSUPPORTED", "NEEDS_SPLIT"}
    assert {"hi-IN", "en-IN"} <= {c.locale for c in CASES}
    assert any("devanagari" in c.tags for c in CASES)
    for case in CASES:
        assert case.expect.get("intent") in {None, *[i.value for i in Intent]}


@pytest.mark.parametrize("case", [c for c in CASES if "gate" in c.tags], ids=lambda c: c.id)
@pytest.mark.parametrize("wrong_intent", ["RECORD_CASH_RECEIPT", "RECORD_CHEQUE", "ALLOCATE_VERIFIED_CREDIT"])
def test_gate_cases_survive_a_wrong_model(case: Any, wrong_intent: str) -> None:
    """Even if the model calls 'payment nahi aaya' a receipt, it never leaves as one."""
    wrong = _ok(wrong_intent, amount="1000")
    out = apply_guards(wrong, case.to_request())
    ExtractionBody.model_validate(out)
    assert out["status"] == case.expect["status"]
    assert out.get("intent") == case.expect.get("intent")


# ------------------------------------------------------------------ gate 1: not received / future


@pytest.mark.parametrize(
    ("transcript", "wrong_intent"),
    [
        ("Ramesh ka payment abhi tak nahi aaya", "RECORD_CASH_RECEIPT"),
        ("Ramesh ka payment aaya hi nahi", "RECORD_CASH_RECEIPT"),
        ("गुप्ता जी का पैसा नहीं आया", "SUBMIT_PAYMENT_CLAIM"),
        ("Ramesh hasn't paid the 30000 yet", "ALLOCATE_VERIFIED_CREDIT"),
        ("Payment not received from Ramesh", "RECORD_CASH_RECEIPT"),
        ("No payment from Ramesh this week", "RECORD_CASH_RECEIPT"),
        ("Ramesh ka cheque nahi mila abhi tak", "RECORD_CHEQUE"),
        ("Ramesh ka payment abhi tak nahi", "RECORD_CASH_RECEIPT"),
        ("Ramesh nahi de raha paisa", "RECORD_CASH_RECEIPT"),
    ],
)
def test_money_not_received_becomes_an_outstanding_query(transcript: str, wrong_intent: str) -> None:
    out = _guard(transcript, _ok(wrong_intent, amount="5000"))
    assert out["intent"] == "QUERY_OUTSTANDING"
    assert out["fields"] == {"customerMention": RAMESH}


@pytest.mark.parametrize("transcript", ["Ramesh kal 10000 de dega", "Ramesh will pay 5000 tomorrow", "रमेश कल देगा"])
def test_future_promise_is_not_a_receipt(transcript: str) -> None:
    out = _guard(transcript, _ok("RECORD_CASH_RECEIPT", amount="5000"))
    assert out == {"status": "UNSUPPORTED", "unsupportedReason": "UNKNOWN_REQUEST"}


def test_not_received_still_respects_allowed_intents() -> None:
    out = _guard(
        "Ramesh ka payment nahi aaya", _ok("RECORD_CASH_RECEIPT", amount="5000"), allowed=["RECORD_CASH_RECEIPT"]
    )
    assert out == {"status": "UNSUPPORTED", "unsupportedReason": "INTENT_NOT_ALLOWED"}


@pytest.mark.parametrize(
    ("transcript", "intent"),
    [
        ("Ramesh ne 5000 cash diye, baaki kal dega", "RECORD_CASH_RECEIPT"),
        ("Ramesh ne 5000 cash diye lekin baaki ka nahi diya", "RECORD_CASH_RECEIPT"),
        ("cash nahi diya Ramesh ne, PhonePe kiya 7000", "SUBMIT_PAYMENT_CLAIM"),
        ("Ramesh 4000 ka UPI aaya bol raha tha lekin bank mein dikha nahi", "SUBMIT_PAYMENT_CLAIM"),
        ("Ramesh bol raha hai UPI kar diya abhi tak aaya nahi", "SUBMIT_PAYMENT_CLAIM"),  # hearsay claim
        ("Ramesh se paanch hazaar cash mile", "RECORD_CASH_RECEIPT"),
    ],
)
def test_real_payments_are_left_alone(transcript: str, intent: str) -> None:
    body = _ok(intent, amount="5000")
    out = _guard(transcript, body)
    assert (out["intent"], out["fields"]) == (intent, body["fields"])


def test_mixed_sentence_without_a_break_falls_to_the_safe_side() -> None:
    # No comma or contrast word: we cannot tell which part is negated, so the read-only query wins.
    out = _guard("Ramesh ne cash nahi diya UPI kiya", _ok("RECORD_CASH_RECEIPT", amount="5000"))
    assert out["intent"] == "QUERY_OUTSTANDING"


def test_non_payment_intents_are_untouched() -> None:
    body = {"status": "OK", "intent": "CREATE_DISPATCH", "fields": {"customerMention": RAMESH}}
    out = _guard("Ramesh ko maal bhej diya, payment nahi aaya", body)
    assert out["intent"] == "CREATE_DISPATCH"


# ------------------------------------------------------------------ gate 2: claims are not money in hand


@pytest.mark.parametrize(
    ("transcript", "method"),
    [
        ("Ramesh paid 6500 via PhonePe", "UPI"),
        ("Ramesh ne google pay se 6500 bheje", "UPI"),
        ("Ramesh ne 6500 NEFT kar diye", "BANK_TRANSFER"),
        ("रमेश ने 6500 यूपीआई किया", "UPI"),
        ("Ramesh ne 6500 online bhej diye", None),
    ],
)
def test_electronic_payment_is_a_claim_not_cash(transcript: str, method: str | None) -> None:
    today = {"raw": "aaj", "kind": "RELATIVE_DAY", "offsetDays": 0}
    body = _ok("RECORD_CASH_RECEIPT", amount="6500", receivedDate=today)
    body["ambiguities"] = [{"field": "amount", "mention": "6500", "reason": "AMOUNT_UNCLEAR", "candidates": []}]
    out = _guard(transcript, body)
    assert out["intent"] == "SUBMIT_PAYMENT_CLAIM"
    assert out["fields"]["amount"] == "6500"
    assert out["fields"]["claimedDate"]["offsetDays"] == 0
    assert out["fields"].get("method") == method
    assert "receivedDate" not in out["fields"]
    assert [a["field"] for a in out["ambiguities"]] == ["amount"]


def test_negated_rail_stays_cash() -> None:
    out = _guard("UPI nahi, Ramesh ne 3000 cash diya", _ok("RECORD_CASH_RECEIPT", amount="3000"))
    assert out["intent"] == "RECORD_CASH_RECEIPT"


def test_cheque_is_not_cash_and_check_kar_lena_is_not_a_cheque() -> None:
    assert _guard("Ramesh ka 9000 ka cheque mila", _ok("RECORD_CASH_RECEIPT", amount="9000"))["intent"] == (
        "RECORD_CHEQUE"
    )
    assert (
        _guard("Ramesh se 5000 cash mile, check kar lena", _ok("RECORD_CASH_RECEIPT", amount="5000"))["intent"]
        == "RECORD_CASH_RECEIPT"
    )


def test_two_instruments_need_a_split() -> None:
    out = _guard("Ramesh se 2000 cash aur 3000 UPI aaya", _ok("RECORD_CASH_RECEIPT", amount="5000"))
    assert out["status"] == "NEEDS_SPLIT"
    assert set(out["detectedIntents"]) == {"RECORD_CASH_RECEIPT", "SUBMIT_PAYMENT_CLAIM"}


def test_hearsay_credit_is_a_claim_not_a_verified_allocation() -> None:
    body = _ok("ALLOCATE_VERIFIED_CREDIT", amount="20000", invoiceMention="1023", paymentReferenceMention="UTR77")
    out = _guard("Ramesh bol raha hai 20000 NEFT kiya, bill 1023 mein adjust karo", body)
    assert out["intent"] == "SUBMIT_PAYMENT_CLAIM"
    assert out["fields"] == {
        "customerMention": RAMESH,
        "amount": "20000",
        "referenceMention": "UTR77",
        "method": "BANK_TRANSFER",
    }


def test_seen_credit_stays_an_allocation() -> None:
    body = _ok("ALLOCATE_VERIFIED_CREDIT", amount="20000", invoiceMention="1023")
    out = _guard("Ramesh ke jo 20000 NEFT se aaye the woh bill 1023 mein adjust karo", body)
    assert out["intent"] == "ALLOCATE_VERIFIED_CREDIT"


def test_reclassified_claim_reports_its_own_missing_fields() -> None:
    out = _guard("Ramesh ne PhonePe kiya", {"status": "OK", "intent": "RECORD_CASH_RECEIPT", "fields": {}})
    assert out["intent"] == "SUBMIT_PAYMENT_CLAIM"
    assert set(out["missingFields"]) == {"customerMention", "amount"}


# ------------------------------------------------------------------ helpers


def test_clauses_split_on_punctuation_and_contrast_but_not_numbers() -> None:
    assert clauses("5,000 cash mile. baaki lekin kal") == [["5,000", "cash", "mile"], ["baaki"], ["kal"]]
    assert clauses("Rs 2.5 lakh mile, but UPI nahi") == [["rs", "2.5", "lakh", "mile"], ["upi", "nahi"]]


def test_negation_needs_to_touch_a_receipt_verb() -> None:
    assert negates_receipt(["payment", "nahi", "aaya"])
    assert not negates_receipt(["cash", "nahi"])  # instrument negation, not "not received"
    assert not negates_receipt(["maal", "nahi", "liya"])


def test_instruments() -> None:
    assert instruments("Ramesh ne phone pe se diya")["method"] == "UPI"
    assert instruments("cash nahi, NEFT kiya") == {
        "cash": False,
        "cheque": False,
        "electronic": True,
        "method": "BANK_TRANSFER",
    }
