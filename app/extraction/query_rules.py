"""P06 query gates: deterministic rules on the transcript, applied after the model.

* SQL never reaches Spring. A transcript that contains a SQL statement shape ("select ... from",
  "drop table", "delete from", ...) is ``UNSUPPORTED`` / ``ARBITRARY_QUERY``, whatever the model said.
  Query intents carry only allowlisted mention fields (the strict contract forbids anything else),
  so Spring always runs its own fixed, tenant-scoped query.
* A question is never a change to data. If the transcript is a question ("Ramesh ko maal bhej
  diya kya?", "did we dispatch order 1042?") but the model proposed a mutation, the proposal
  becomes the read-only query that answers it: order intents become ``QUERY_ORDER_STATUS``,
  payment intents become ``QUERY_OUTSTANDING``. Stock inward and returns have no "did it arrive"
  query in v1, so they become ``UNSUPPORTED`` / ``UNKNOWN_REQUEST``.

Question detection is a word list (Hindi in Latin and Devanagari, English), like ``payment_rules``.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from app.contract.v1 import ExtractionStatus, UnsupportedReason
from app.extraction.payment_rules import clauses
from app.observability import log_fields

log = logging.getLogger(__name__)

_SQL = re.compile(
    r"\bselect\b.+\bfrom\b|\binsert\s+into\b|\bupdate\b\s+\S+\s+\bset\b|\bdelete\s+from\b|\bdrop\s+(table|database)\b"
    r"|\btruncate\s+table\b|\bunion\s+select\b|\balter\s+table\b|;\s*--|\bwhere\b\s+\S+\s*=\s*\S+",
    re.IGNORECASE | re.DOTALL,
)

# Words that make a Hindi sentence a question wherever they sit ("kya bhej diya", "bhej diya kya").
_QUESTION_WORDS = frozenset({"kya", "kyaa", "क्या"})
# Tails: "bhej diya ki nahi", "gaya ya nahi", "or not".
_QUESTION_TAILS = (("ki", "nahi"), ("ya", "nahi"), ("ki", "nahin"), ("ya", "nahin"), ("or", "not"), ("कि", "नहीं"))
# English yes/no questions start with an auxiliary. Not "do", "is", "are": in Hindi they are
# "two", "this" and an interjection ("do bag bhejo", "is order mein", "are bhai").
_ENGLISH_AUX = frozenset({"did", "does", "has", "have", "had", "was", "were"})

_ORDER_MUTATIONS = {"CREATE_ORDER", "MODIFY_ORDER", "CREATE_DISPATCH", "MARK_ORDER_COMPLETE"}
_PAYMENT_MUTATIONS = {"RECORD_CASH_RECEIPT", "SUBMIT_PAYMENT_CLAIM", "RECORD_CHEQUE", "ALLOCATE_VERIFIED_CREDIT"}
_STOCK_MUTATIONS = {"RECORD_STOCK_INWARD", "RECORD_RETURN"}


def looks_like_sql(transcript: str) -> bool:
    return bool(_SQL.search(transcript))


def is_question(transcript: str) -> bool:
    if transcript.rstrip().endswith(("?", "؟")):
        return True
    for clause in clauses(transcript):
        if any(t in _QUESTION_WORDS for t in clause):
            return True
        if any(tuple(clause[i : i + 2]) in _QUESTION_TAILS for i in range(len(clause) - 1)):
            return True
        if clause[0] in _ENGLISH_AUX:
            return True
    return False


def apply_query_gates(body: dict[str, Any], transcript: str) -> dict[str, Any]:
    if looks_like_sql(transcript):
        if body.get("unsupportedReason") != UnsupportedReason.ARBITRARY_QUERY:
            log.info("guard_query_gate", extra=log_fields(rule="sql", from_intent=body.get("intent")))
        return {"status": "UNSUPPORTED", "unsupportedReason": UnsupportedReason.ARBITRARY_QUERY.value}

    intent = body.get("intent")
    if body.get("status") != ExtractionStatus.OK or not is_question(transcript):
        return body
    fields = body.get("fields") or {}

    if intent in _ORDER_MUTATIONS:
        ref = fields.get("orderReference")
        if not ref and fields.get("customerMention"):
            ref = {"customerMention": fields["customerMention"]}
        return _to_query(body, "QUERY_ORDER_STATUS", {"orderReference": ref} if ref else {})
    if intent in _PAYMENT_MUTATIONS:
        customer = fields.get("customerMention")
        return _to_query(body, "QUERY_OUTSTANDING", {"customerMention": customer} if customer else {})
    if intent in _STOCK_MUTATIONS:
        log.info("guard_query_gate", extra=log_fields(rule="question_not_mutation", from_intent=intent))
        return {"status": "UNSUPPORTED", "unsupportedReason": UnsupportedReason.UNKNOWN_REQUEST.value}
    return body


def _to_query(body: dict[str, Any], intent: str, fields: dict[str, Any]) -> dict[str, Any]:
    log.info(
        "guard_query_gate",
        extra=log_fields(rule="question_not_mutation", from_intent=body.get("intent"), to_intent=intent),
    )
    # Only an ambiguity about the carried customer still means something; it moves to its new path.
    # The required-fields guard re-derives missingFields afterwards.
    if intent == "QUERY_ORDER_STATUS":
        target = (
            "orderReference.customerMention" if (fields.get("orderReference") or {}).get("customerMention") else None
        )
    else:
        target = "customerMention" if fields else None
    kept = [
        {**a, "field": target}
        for a in body.get("ambiguities", [])
        if target and a["field"] in {"customerMention", "orderReference.customerMention"}
    ]
    return {"status": "OK", "intent": intent, "fields": fields, "missingFields": [], "ambiguities": kept}
