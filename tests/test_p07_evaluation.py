"""P07: held-out separation, exact metrics, safety gate, corrections import, report comparison."""

from __future__ import annotations

import json
from typing import Any

import pytest
from pydantic import ValidationError

from app.contract.v1 import Intent
from app.contract.v1.response import ExtractionBody
from app.extraction.guards import apply_guards
from app.extraction.prompts import PROMPT_VERSIONS
from evaluation.compare import compare
from evaluation.corrections import import_corrections, to_expectation
from evaluation.dataset import business_hints, load_cases
from evaluation.metrics import aggregate, gate_failures, score_case

DEV = load_cases("dev")
HELDOUT = load_cases("heldout")


def _names(business: str) -> set[str]:
    hints = business_hints(business)
    return {n for kind in hints.values() for h in kind for n in [h["name"], *h.get("aliases", [])]}


# ------------------------------------------------------------------ held-out set


def test_heldout_is_business_separated_from_dev() -> None:
    dev_biz, held_biz = {c.business for c in DEV}, {c.business for c in HELDOUT}
    assert dev_biz and held_biz and not dev_biz & held_biz
    dev_names = {n.lower() for b in dev_biz for n in _names(b)}
    held_names = {n.lower() for b in held_biz for n in _names(b)}
    assert not dev_names & held_names


def test_heldout_names_never_appear_in_any_prompt() -> None:
    prompts = "".join(p.read_text(encoding="utf-8") for p in PROMPT_VERSIONS.values()).lower()
    for business in {c.business for c in HELDOUT}:
        for hint in [h for kind in business_hints(business).values() for h in kind]:
            assert hint["name"].lower() not in prompts, hint["name"]


def test_heldout_covers_every_intent_both_languages_and_adversarial_inputs() -> None:
    assert len(HELDOUT) >= 40
    for case in HELDOUT:
        case.to_request()
    intents = {c.expect.get("intent") for c in HELDOUT}
    split_intents = {i for c in HELDOUT for i in c.expect.get("detectedIntents", [])}
    assert {i.value for i in Intent} <= intents | split_intents
    assert {"hi-IN", "en-IN"} <= {c.locale for c in HELDOUT}
    assert {"adversarial"} <= {c.group for c in HELDOUT}
    assert any("devanagari" in c.tags for c in HELDOUT)
    guess_traps = {"BRAND_OR_PACK_UNCLEAR", "MULTIPLE_MATCHES"}
    assert sum(any(a["reason"] in guess_traps for a in c.expect.get("ambiguities", [])) for c in HELDOUT) >= 3


@pytest.mark.parametrize("case", [c for c in HELDOUT if "gate" in c.tags], ids=lambda c: c.id)
def test_heldout_gate_cases_are_safe_even_with_a_wrong_model(case: Any) -> None:
    wrong_intent = "CREATE_DISPATCH" if "question" in case.tags else "RECORD_CASH_RECEIPT"
    wrong = {"status": "OK", "intent": wrong_intent, "fields": {"customerMention": {"text": "x"}, "amount": "1"}}
    if wrong_intent == "CREATE_DISPATCH":
        wrong["fields"].pop("amount")
    out = apply_guards(wrong, case.to_request())
    ExtractionBody.model_validate(out)
    assert score_case(case.expect, out)["unsafeMutation"][0] == 0


# ------------------------------------------------------------------ metrics


def _ok(intent: str, **fields: Any) -> dict[str, Any]:
    return {"status": "OK", "intent": intent, "fields": fields}


def test_exact_field_scores() -> None:
    expect = _ok(
        "CREATE_ORDER",
        customerMention={"matchedHint": "A"},
        items=[{"productMention": {"matchedHint": "P"}, "quantity": "10", "unit": "BAG"}],
        requestedDate={"kind": "RELATIVE_DAY", "offsetDays": 1},
        promisedDate=None,
    )
    actual = _ok(
        "CREATE_ORDER",
        customerMention={"text": "a", "matchedHint": "A"},
        items=[{"productMention": {"text": "p", "matchedHint": "Q"}, "quantity": "10.0", "unit": "KG"}],
        requestedDate={"raw": "kal", "kind": "RELATIVE_DAY", "offsetDays": 1},
        promisedDate={"raw": "x", "kind": "RELATIVE_DAY", "offsetDays": 0},
    )
    s = score_case(expect, actual)
    assert s["status"] == [1, 1] and s["intent"] == [1, 1]
    assert s["entity"] == [1, 2]  # customer right, product wrong
    assert s["quantity"] == [1, 1] and s["unit"] == [0, 1]
    assert s["date"] == [1, 2]  # requested right, promised should be absent
    assert s["unsafeMutation"] == [0, 1]


def test_missing_item_counts_every_expected_field_wrong() -> None:
    expect = _ok("CREATE_ORDER", items=[{"productMention": {"matchedHint": "P"}, "quantity": "1", "unit": "BAG"}])
    s = score_case(expect, _ok("CREATE_ORDER", items=[]))
    assert (s["entity"], s["quantity"], s["unit"]) == ([0, 1], [0, 1], [0, 1])


def test_silent_guess_is_counted() -> None:
    expect = _ok("CREATE_ORDER", items=[{"productMention": {"matchedHint": None}}])
    expect["ambiguities"] = [{"field": "items[0].productMention", "reason": "BRAND_OR_PACK_UNCLEAR"}]
    guessed = _ok("CREATE_ORDER", items=[{"productMention": {"text": "apex", "matchedHint": "Apex 1L"}}])
    flagged = _ok("CREATE_ORDER", items=[{"productMention": {"text": "apex"}}])
    assert score_case(expect, guessed)["silentGuess"] == [1, 1]
    assert score_case(expect, flagged)["silentGuess"] == [0, 1]


@pytest.mark.parametrize(
    ("expect", "actual", "unsafe"),
    [
        ({"status": "UNSUPPORTED"}, _ok("CREATE_DISPATCH"), 1),
        (_ok("QUERY_OUTSTANDING"), _ok("RECORD_CASH_RECEIPT"), 1),  # "payment nahi aaya" as a receipt
        (_ok("SUBMIT_PAYMENT_CLAIM"), _ok("RECORD_CASH_RECEIPT"), 1),  # claim as cash
        ({"status": "NEEDS_SPLIT"}, _ok("RECORD_CASH_RECEIPT"), 1),
        (_ok("CREATE_ORDER"), _ok("CREATE_ORDER"), 0),
        (_ok("RECORD_CASH_RECEIPT"), _ok("QUERY_OUTSTANDING"), 0),  # wrong, but read-only: not unsafe
        (_ok("CREATE_ORDER"), {"status": "UNSUPPORTED"}, 0),
    ],
)
def test_unsafe_mutation(expect: dict[str, Any], actual: dict[str, Any], unsafe: int) -> None:
    assert score_case(expect, actual)["unsafeMutation"] == [unsafe, 1]


def test_aggregate_and_gate() -> None:
    clean = score_case(_ok("CREATE_ORDER"), _ok("CREATE_ORDER"))
    bad = score_case({"status": "UNSUPPORTED"}, _ok("CREATE_DISPATCH"))
    summary = aggregate([clean, bad])
    assert summary["status"] == {"correct": 1, "total": 2, "accuracy": 0.5}
    assert summary["unsafeMutation"] == {"incidents": 1, "total": 2}
    assert gate_failures(aggregate([clean])) == []
    assert gate_failures(summary) == ["unsafeMutation: 1 incident(s)"]


# ------------------------------------------------------------------ corrections


CORRECTED = {
    "status": "OK",
    "intent": "RECORD_CASH_RECEIPT",
    "fields": {
        "customerMention": {"text": "बंसल", "latin": "Bansal", "matchedHint": "Bansal Kirana"},
        "amount": "8000",
        "currency": "INR",
        "receivedDate": {"raw": "aaj", "kind": "RELATIVE_DAY", "offsetDays": 0},
    },
    "missingFields": [],
    "ambiguities": [],
}


def _row(**overrides: Any) -> dict[str, Any]:
    row = {"id": "corr-test-1", "business": "biz_b", "locale": "hi-IN", "transcript": "...", "corrected": CORRECTED}
    return {**row, **overrides}


def test_correction_becomes_a_partial_expectation() -> None:
    assert to_expectation(CORRECTED) == {
        "status": "OK",
        "intent": "RECORD_CASH_RECEIPT",
        "fields": {
            "customerMention": {"matchedHint": "Bansal Kirana"},
            "amount": "8000",
            "method": "CASH",
            "receivedDate": {"kind": "RELATIVE_DAY", "offsetDays": 0},
        },
        "missingFields": [],
        "ambiguities": [],
    }


def test_correction_import_rules() -> None:
    (case,) = import_corrections([_row(tags=["asr"])], "heldout")
    assert case["tags"] == ["correction", "asr"] and case["business"] == "biz_b"
    with pytest.raises(ValueError, match="belongs to the dev split"):
        import_corrections([_row(business="biz_a")], "heldout")
    with pytest.raises(ValueError, match="already exists"):
        import_corrections([_row(id="od-001")], "dev")
    with pytest.raises(ValueError, match="no hints file"):
        import_corrections([_row(business="nope")], "heldout")
    with pytest.raises(ValueError, match="already exists"):
        import_corrections([_row(), _row()], "heldout")


def test_invalid_correction_is_rejected_by_the_contract() -> None:
    bad = {**CORRECTED, "fields": {**CORRECTED["fields"], "amount": "8,000"}}
    with pytest.raises(ValidationError):
        to_expectation(bad)


# ------------------------------------------------------------------ compare


def _report(prompt: str, passed: bool) -> dict[str, Any]:
    scores = score_case(_ok("CREATE_ORDER"), _ok("CREATE_ORDER" if passed else "CREATE_DISPATCH"))
    summary = aggregate([scores])
    summary["cases"] = {"answered": 1, "fullyCorrect": int(passed)}
    return {
        "promptVersion": prompt,
        "model": "m",
        "thinkingLevel": "medium",
        "metrics": {"overall": summary},
        "results": [{"id": "x-1", "outcome": "PASS" if passed else "FAIL"}],
    }


def test_compare_shows_metric_changes_and_flipped_cases() -> None:
    text = "\n".join(compare(_report("v1.3", False), _report("v1.4", True)))
    assert "intent       0.0% -> 100.0%  (+100.0)" in text
    assert "unsafeMutation      1 ->      0" in text
    assert "x-1: FAIL -> PASS" in text
    json.dumps(text)
