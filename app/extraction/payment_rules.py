"""P05 payment gates: deterministic rules on the transcript, applied after the model.

The PRD's P05 acceptance gates must hold even when the model is wrong, so they are enforced
here rather than trusted to the prompt:

* Gate 1, money NOT received is never recorded as received. A receipt, cheque or verified-credit
  allocation proposal (and a payment claim without hearsay) whose transcript says the money did
  not come ("payment nahi aaya", "cheque nahi mila", "hasn't paid") becomes ``QUERY_OUTSTANDING``
  for the same customer. If the transcript only promises a future payment ("kal de dega",
  "will pay"), it becomes ``UNSUPPORTED`` / ``UNKNOWN_REQUEST``.
* Gate 2, a claim is never verified money. A cash receipt whose transcript names an electronic
  rail (UPI, GPay, NEFT, ...) becomes ``SUBMIT_PAYMENT_CLAIM``. If it names a cheque, it becomes
  ``RECORD_CHEQUE``. If it names cash plus another instrument, it becomes ``NEEDS_SPLIT``.
  A verified-credit allocation that rests on what the customer says ("bol raha hai", "screenshot
  bheja") becomes ``SUBMIT_PAYMENT_CLAIM``.

The rules work clause by clause, so "5000 cash diye, baaki kal dega" stays a cash receipt and
"cash nahi, UPI kiya" stays a claim. Without punctuation or a contrast word, a mixed sentence
falls to the safe side (the read-only query or a refusal): the user can say it again.

These are word lists, not language understanding: they block the listed phrasings in Hindi
(Latin and Devanagari) and English. Other languages rely on the prompt until their lists are added.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from app.contract.v1 import ExtractionStatus, Intent, UnsupportedReason
from app.contract.v1.intents import top_level_field_names
from app.observability import log_fields

log = logging.getLogger(__name__)

# ------------------------------------------------------------------ word lists

_NEGATIONS = frozenset(
    {"nahi", "nahin", "nahee", "nhi", "nai", "not", "never", "no", "didn't", "didnt", "hasn't", "hasnt",
     "haven't", "havent", "hadn't", "hadnt", "isn't", "wasn't", "नहीं", "नही", "नहि"}
)  # fmt: skip
# Completed or ongoing "money moved" verbs (not the future forms, see _FUTURE).
_RECEIPT_VERBS = frozenset(
    {"aaya", "aaye", "aayi", "aai", "aya", "aye", "aa", "mila", "mile", "mili", "diya", "diye", "di", "de",
     "kiya", "kiye", "kar", "kara", "karaya", "bheja", "bheje", "bheji", "jama", "dala", "dale", "daala",
     "daale", "hua", "hui", "hue", "huye", "chukaya", "bhara",
     "received", "receive", "got", "paid", "pay", "gave", "given", "give", "transferred", "transfer", "sent",
     "deposited", "credited", "cleared",
     "आया", "आए", "आये", "आई", "मिला", "मिले", "मिली", "दिया", "दिए", "दिये", "दी", "किया", "किए", "भेजा",
     "जमा", "हुआ", "हुई"}
)  # fmt: skip
_FUTURE = frozenset(
    {"dega", "degi", "denge", "dengi", "dunga", "dungi", "karega", "karegi", "karenge", "bhejega", "bhejegi",
     "bhejenge", "dalega", "daalega", "dalenge", "daalenge", "bharega", "bharenge", "chukayega", "chukayenge",
     "aayega", "aayegi", "aayenge", "aaega", "aaenge", "milega", "milegi", "milenge",
     "will", "shall", "gonna", "देगा", "देगी", "देंगे", "करेगा", "करेगी", "करेंगे", "भेजेगा", "भेजेंगे"}
)  # fmt: skip
_PAYMENT_NOUNS = frozenset(
    {"payment", "paisa", "paise", "paisay", "amount", "rakam", "bhugtan", "money", "dues", "udhaar", "udhar",
     "पेमेंट", "पैसा", "पैसे", "रकम", "भुगतान"}
)  # fmt: skip
_MONEY_WORDS = frozenset(
    {"rupaye", "rupaiye", "rupay", "rupiya", "rupees", "rupee", "rs", "inr", "hazaar", "hazar", "lakh", "lac",
     "thousand", "रुपये", "रुपए", "हज़ार", "हजार", "लाख"}
)  # fmt: skip
# Words that may sit between a negation and its verb or cue: "nahi aaya hi", "not yet received", "UPI se nahi".
_FILLERS = frozenset(
    {"yet", "been", "abhi", "tak", "bhi", "hi", "to", "toh", "se", "mein", "me", "via", "by", "through", "ka",
     "ke", "ki", "अभी", "तक", "भी", "ही", "से", "में"}
)  # fmt: skip
_CONTRAST = frozenset({"lekin", "magar", "but", "balki", "however", "parantu", "लेकिन", "मगर", "बल्कि", "परंतु"})

_CASH = frozenset({"cash", "kash", "nakad", "nakd", "naqad", "nagad", "कैश", "नकद", "नगद"})
_CHEQUE = frozenset({"cheque", "cheq", "check", "chek", "chq", "चेक"})
_UPI = frozenset({"upi", "gpay", "googlepay", "phonepe", "paytm", "bhim", "यूपीआई", "गूगलपे", "फोनपे", "पेटीएम"})
_BANK = frozenset({"neft", "rtgs", "imps", "netbanking", "नेफ्ट", "आरटीजीएस", "आईएमपीएस"})
_ELECTRONIC_OTHER = frozenset({"online", "transfer", "transferred", "screenshot", "ऑनलाइन", "ट्रांसफर", "स्क्रीनशॉट"})
_UPI_PHRASES = (("google", "pay"), ("phone", "pe"), ("phone", "pay"))
_BANK_PHRASES = (("bank", "transfer"), ("net", "banking"))
# Someone else's word, not the business's own knowledge.
_HEARSAY = frozenset(
    {"bol", "bola", "boli", "bole", "bolta", "bolti", "keh", "kah", "kaha", "kehta", "kehti", "bataya",
     "screenshot", "claim", "claims", "claimed", "says", "said", "saying", "told",
     "बोल", "बोला", "बोली", "कह", "कहा", "कहता", "बताया", "स्क्रीनशॉट"}
)  # fmt: skip

_RECEIPT_LIKE = {"RECORD_CASH_RECEIPT", "RECORD_CHEQUE", "ALLOCATE_VERIFIED_CREDIT", "SUBMIT_PAYMENT_CLAIM"}

# ------------------------------------------------------------------ tokenising

_TOKEN_SPLIT = re.compile(r"(?:[\s;:!?।|()\[\]\"“”/]|[.,](?!\d))+")
_CLAUSE_SPLIT = re.compile(r"[;!?।|\n]+|[.,](?!\d)")


def _tokens(text: str) -> list[str]:
    text = text.lower().replace("’", "'").replace("‘", "'")
    return [t for t in _TOKEN_SPLIT.split(text) if t]


def clauses(text: str) -> list[list[str]]:
    """Split on punctuation and on contrast words ("lekin", "but"); each clause is a token list."""
    out: list[list[str]] = []
    for part in _CLAUSE_SPLIT.split(text):
        current: list[str] = []
        for tok in _tokens(part):
            if tok in _CONTRAST:
                if current:
                    out.append(current)
                current = []
            else:
                current.append(tok)
        if current:
            out.append(current)
    return out


def _next_word(tokens: list[str], i: int, step: int) -> str | None:
    """The first non-filler word after (step=1) or before (step=-1) position i, at most one filler skipped."""
    j = i + step
    if 0 <= j < len(tokens) and tokens[j] in _FILLERS:
        j += step
    return tokens[j] if 0 <= j < len(tokens) else None


# ------------------------------------------------------------------ clause classification


def negates_receipt(clause: list[str]) -> bool:
    """'nahi aaya', 'aaya nahi', 'not yet received', "hasn't paid", 'no payment', 'payment abhi tak nahi'."""
    for i, tok in enumerate(clause):
        if tok not in _NEGATIONS:
            continue
        after, before = _next_word(clause, i, 1), _next_word(clause, i, -1)
        if after in _RECEIPT_VERBS or before in _RECEIPT_VERBS:
            return True
        if tok == "no" and after in _PAYMENT_NOUNS:
            return True
        if (
            i == len(clause) - 1
            and not any(t in _RECEIPT_VERBS for t in clause)
            and any(t in _PAYMENT_NOUNS for t in clause)
        ):
            return True
    return False


def promises_future(clause: list[str]) -> bool:
    return any(t in _FUTURE for t in clause)


def _mentions_money(clause: list[str]) -> bool:
    words = any(t in _PAYMENT_NOUNS or t in _MONEY_WORDS or t in _CASH or t in _CHEQUE for t in clause)
    upi = _instrument_hits(clause, _UPI, _UPI_PHRASES)
    return words or bool(upi or _instrument_hits(clause, _BANK | _ELECTRONIC_OTHER, _BANK_PHRASES))


def affirms_payment(clause: list[str]) -> bool:
    """A clause that plainly says money moved: a payment word, a receipt verb, no negation, no future."""
    return (
        _mentions_money(clause)
        and any(t in _RECEIPT_VERBS for t in clause)
        and not any(t in _NEGATIONS for t in clause)
        and not promises_future(clause)
    )


def _instrument_hits(clause: list[str], words: frozenset[str], phrases: tuple[tuple[str, ...], ...] = ()) -> list[int]:
    """Positions (last token) where an instrument word or phrase occurs."""
    hits = [i for i, t in enumerate(clause) if t in words]
    for phrase in phrases:
        n = len(phrase)
        hits += [i + n - 1 for i in range(len(clause) - n + 1) if tuple(clause[i : i + n]) == phrase]
    return hits


def _cue_is_negated(clause: list[str], i: int) -> bool:
    """'UPI nahi', 'UPI se nahi', 'not by cheque', 'bina cheque'."""
    after, before = _next_word(clause, i, 1), _next_word(clause, i, -1)
    return after in _NEGATIONS or before in {"not", "no", "bina", "without", "बिना"}


def _instrument_present(cls: list[list[str]], words: frozenset[str], phrases: tuple[tuple[str, ...], ...] = ()) -> bool:
    return any(
        not _cue_is_negated(clause, i) and not _is_verify_verb(clause, i)
        for clause in cls
        for i in _instrument_hits(clause, words, phrases)
    )


def _is_verify_verb(clause: list[str], i: int) -> bool:
    """'check kar lena' / 'please check it' is "verify", not a cheque."""
    nxt = clause[i + 1] if i + 1 < len(clause) else ""
    return clause[i] == "check" and (nxt.startswith("kar") or nxt in {"it", "this", "that", "kijiye", "karo"})


def instruments(transcript: str) -> dict[str, Any]:
    """Which payment instruments are positively named: cash, cheque, an electronic rail (+ claim method)."""
    cls = clauses(transcript)
    upi = _instrument_present(cls, _UPI, _UPI_PHRASES)
    bank = _instrument_present(cls, _BANK, _BANK_PHRASES)
    other = _instrument_present(cls, _ELECTRONIC_OTHER)
    return {
        "cash": _instrument_present(cls, _CASH),
        "cheque": _instrument_present(cls, _CHEQUE),
        "electronic": upi or bank or other,
        "method": "UPI" if upi and not bank else "BANK_TRANSFER" if bank and not upi else None,
    }


def is_hearsay(transcript: str) -> bool:
    return any(t in _HEARSAY for clause in clauses(transcript) for t in clause)


# ------------------------------------------------------------------ the gates


def apply_payment_gates(body: dict[str, Any], transcript: str) -> dict[str, Any]:
    """Return the (possibly re-classified) body. Only touches OK payment proposals."""
    intent = body.get("intent")
    if body.get("status") != ExtractionStatus.OK or intent not in _RECEIPT_LIKE:
        return body

    cls = clauses(transcript)
    hearsay = is_hearsay(transcript)

    # Gate 1: not received / only promised -> never a receipt.
    if intent != "SUBMIT_PAYMENT_CLAIM" or not hearsay:
        affirmed = any(affirms_payment(c) for c in cls)
        if not affirmed and any(negates_receipt(c) for c in cls):
            return _reclassify(body, "QUERY_OUTSTANDING", {"customerMention": "customerMention"}, "not_received")
        if not affirmed and any(promises_future(c) for c in cls):
            log.info("guard_payment_gate", extra=log_fields(rule="future_promise", from_intent=intent))
            return {"status": "UNSUPPORTED", "unsupportedReason": UnsupportedReason.UNKNOWN_REQUEST.value}

    # Gate 2: a claim never becomes cash or verified credit.
    if intent == "RECORD_CASH_RECEIPT":
        found = instruments(transcript)
        kinds = [
            k
            for k, present in (
                ("RECORD_CASH_RECEIPT", found["cash"]),
                ("SUBMIT_PAYMENT_CLAIM", found["electronic"]),
                ("RECORD_CHEQUE", found["cheque"]),
            )
            if present
        ]
        if len(kinds) >= 2:
            log.info("guard_payment_gate", extra=log_fields(rule="mixed_instruments", from_intent=intent))
            return {"status": "NEEDS_SPLIT", "detectedIntents": kinds}
        if kinds == ["SUBMIT_PAYMENT_CLAIM"]:
            new = _reclassify(body, "SUBMIT_PAYMENT_CLAIM", _CASH_TO_CLAIM, "electronic_not_cash")
            if found["method"]:
                new["fields"]["method"] = found["method"]
            return new
        if kinds == ["RECORD_CHEQUE"]:
            return _reclassify(body, "RECORD_CHEQUE", _CASH_TO_CHEQUE, "cheque_not_cash")
    if intent == "ALLOCATE_VERIFIED_CREDIT" and hearsay:
        new = _reclassify(body, "SUBMIT_PAYMENT_CLAIM", _ALLOCATION_TO_CLAIM, "hearsay_not_verified")
        method = instruments(transcript)["method"]
        if method:
            new["fields"]["method"] = method
        return new
    return body


_CASH_TO_CLAIM = {"customerMention": "customerMention", "amount": "amount", "currency": "currency",
                  "receivedDate": "claimedDate"}  # fmt: skip
_CASH_TO_CHEQUE = {"customerMention": "customerMention", "amount": "amount", "currency": "currency"}
_ALLOCATION_TO_CLAIM = {"customerMention": "customerMention", "amount": "amount", "currency": "currency",
                        "paymentReferenceMention": "referenceMention"}  # fmt: skip

_ROOT = re.compile(r"^([A-Za-z]+)(.*)$")


def _reclassify(body: dict[str, Any], intent: str, keep: dict[str, str], rule: str) -> dict[str, Any]:
    """Move to another intent, carrying only the fields that mean the same thing there."""
    allowed = top_level_field_names(Intent(intent))
    old = body.get("fields") or {}
    fields = {new: old[o] for o, new in keep.items() if old.get(o) is not None and new in allowed}

    def rename(path: str) -> str | None:
        m = _ROOT.match(path)
        if not m or m.group(1) not in keep or keep[m.group(1)] not in allowed:
            return None
        return keep[m.group(1)] + m.group(2)

    ambiguities = []
    for a in body.get("ambiguities", []):
        path = rename(a["field"])
        if path:
            ambiguities.append({**a, "field": path})
    missing = [p for p in (rename(m) for m in body.get("missingFields", [])) if p]

    log.info("guard_payment_gate", extra=log_fields(rule=rule, from_intent=body.get("intent"), to_intent=intent))
    return {"status": "OK", "intent": intent, "fields": fields, "missingFields": missing, "ambiguities": ambiguities}
