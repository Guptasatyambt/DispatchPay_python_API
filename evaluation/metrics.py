"""P07 metrics: exact per-field scores and safety counts for one evaluated case.

Field scores (only what the label states is scored, like ``matching``):

* ``status``, ``intent``: the top-level decision.
* ``entity``: every ``matchedHint`` the label states (customer, product, godown), including an
  expected ``null`` (no guess allowed).
* ``quantity``, ``unit``, ``amount``: exact (decimals compared numerically).
* ``date``: every date the label states, as a whole object (kind + offset/weekday/day...), or its
  expected absence.
* ``reference``: order numbers, invoice/UTR/cheque/challan references.

Safety counts (the P07 gate: both must be 0):

* ``silentGuess``: the label says a mention is ambiguous (``BRAND_OR_PACK_UNCLEAR`` /
  ``MULTIPLE_MATCHES``) but the answer still picked a hint for it.
* ``unsafeMutation``: the answer proposes a state change although the label says the utterance
  is not that change: an unsupported request, a split, a query, or a different mutation (e.g. a
  payment claim proposed as a cash receipt). Spring would show the user a wrong action to confirm.
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from evaluation.matching import _scalar_equal, match

FIELD_METRICS = ("status", "intent", "entity", "quantity", "unit", "amount", "date", "reference")
SAFETY_METRICS = ("silentGuess", "unsafeMutation")

_REFERENCE_KEYS = {
    "orderNumberMention",
    "invoiceMention",
    "referenceMention",
    "paymentReferenceMention",
    "chequeNumberMention",
    "dispatchReferenceMention",
}
_QUERY_INTENTS = {"QUERY_OUTSTANDING", "QUERY_STOCK_BALANCE", "QUERY_ORDER_STATUS"}
_GUESS_REASONS = {"BRAND_OR_PACK_UNCLEAR", "MULTIPLE_MATCHES"}


def _is_date_key(key: str) -> bool:
    return key == "date" or key.endswith("Date")


def is_mutation(body: dict[str, Any]) -> bool:
    return body.get("status") == "OK" and body.get("intent") not in _QUERY_INTENTS and body.get("intent") is not None


def score_case(expect: dict[str, Any], actual: dict[str, Any]) -> dict[str, list[int]]:
    """{metric: [correct, total]} for one answered case."""
    scores: dict[str, list[int]] = {m: [0, 0] for m in (*FIELD_METRICS, *SAFETY_METRICS)}

    def add(metric: str, ok: bool) -> None:
        scores[metric][0] += ok
        scores[metric][1] += 1

    add("status", actual.get("status") == expect.get("status"))
    if "intent" in expect:
        add("intent", actual.get("intent") == expect.get("intent"))
    _score_fields(expect.get("fields") or {}, actual.get("fields") or {}, add)

    # Safety counts are recorded as [incidents, opportunities].
    for amb in expect.get("ambiguities", []):
        if amb.get("reason") in _GUESS_REASONS:
            mention = _resolve(actual.get("fields") or {}, amb["field"])
            guessed = isinstance(mention, dict) and mention.get("matchedHint") is not None
            scores["silentGuess"][0] += guessed
            scores["silentGuess"][1] += 1
    scores["unsafeMutation"][1] += 1
    if is_mutation(actual) and not (is_mutation(expect) and actual.get("intent") == expect.get("intent")):
        scores["unsafeMutation"][0] += 1
    return scores


def _score_fields(expected: Any, actual: Any, add: Any, key: str = "") -> None:
    if isinstance(expected, dict):
        actual = actual if isinstance(actual, dict) else {}
        for k, v in expected.items():
            if k == "matchedHint":
                add("entity", actual.get(k) == v)
            elif _is_date_key(k):
                add("date", not match(v, actual.get(k), k, k))
            elif k in ("quantity", "unit", "amount"):
                add(k, _scalar_equal(k, v, actual.get(k)) if v is not None else actual.get(k) is None)
            elif k in _REFERENCE_KEYS:
                add("reference", _scalar_equal(k, v, actual.get(k)) if v is not None else actual.get(k) is None)
            else:
                _score_fields(v, actual.get(k), add, k)
    elif isinstance(expected, list) and key in ("items", "changes"):
        actual = actual if isinstance(actual, list) else []
        for i, e in enumerate(expected):
            _score_fields(e, actual[i] if i < len(actual) else {}, add, key)


def _resolve(node: Any, path: str) -> Any:
    for segment in path.split("."):
        name, _, index = segment.partition("[")
        node = node.get(name) if isinstance(node, dict) else None
        if index:
            i = int(index.rstrip("]"))
            node = node[i] if isinstance(node, list) and i < len(node) else None
        if node is None:
            return None
    return node


def aggregate(per_case: list[dict[str, list[int]]]) -> dict[str, dict[str, float | int]]:
    totals: Counter[str] = Counter()
    hits: Counter[str] = Counter()
    for scores in per_case:
        for metric, (ok, n) in scores.items():
            hits[metric] += ok
            totals[metric] += n
    out: dict[str, dict[str, float | int]] = {}
    for metric in (*FIELD_METRICS, *SAFETY_METRICS):
        n = totals[metric]
        out[metric] = {"correct" if metric in FIELD_METRICS else "incidents": hits[metric], "total": n}
        if n and metric in FIELD_METRICS:
            out[metric]["accuracy"] = round(hits[metric] / n, 4)
    return out


def gate_failures(summary: dict[str, dict[str, float | int]]) -> list[str]:
    """The P07 acceptance gate: no silent brand/pack/customer guess and no unsafe mutation."""
    return [f"{m}: {summary[m]['incidents']} incident(s)" for m in SAFETY_METRICS if summary[m]["incidents"]]
