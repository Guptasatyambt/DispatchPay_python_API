"""Partial ("expectation") matching of an extraction response against a labelled case.

Rules, so labels only state what matters:
* dict: every key in the expectation must match; keys not mentioned are not checked.
* ``null`` in the expectation: the actual value must be absent or null.
* ``items`` / ``changes``: ordered, same length (paths like ``items[0]`` depend on order).
* ``detectedIntents``: same set.
* other lists (``missingFields``, ``ambiguities``, ``candidates``): an empty expected list means
  "must be empty"; otherwise every expected element must match a distinct actual element.
* ``text`` / ``raw`` / ``latin`` / ``mention`` and spoken references (UTR, cheque number, invoice):
  compared case-, punctuation- and whitespace-insensitively.
* ``quantity`` / ``amount`` / ``rate``: compared as decimals ("2" == "2.0").
"""

from __future__ import annotations

import json
import re
import unicodedata
from decimal import Decimal, InvalidOperation
from typing import Any

_ORDERED = {"items", "changes"}
_SET_EQUAL = {"detectedIntents"}
_FUZZY_TEXT = {
    "text",
    "raw",
    "latin",
    "mention",
    "referenceMention",
    "chequeNumberMention",
    "invoiceMention",
    "paymentReferenceMention",
}
_DECIMAL = {"quantity", "amount", "rate"}


def _show(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _norm_text(value: str) -> str:
    value = unicodedata.normalize("NFC", value).casefold()
    value = re.sub(r"[^\w\s]", "", value)
    return " ".join(value.split())


def _scalar_equal(key: str, expected: Any, actual: Any) -> bool:
    if key in _FUZZY_TEXT and isinstance(expected, str) and isinstance(actual, str):
        return _norm_text(expected) == _norm_text(actual)
    if key in _DECIMAL and isinstance(expected, str) and isinstance(actual, str):
        try:
            return Decimal(expected) == Decimal(actual)
        except InvalidOperation:
            return False
    return expected == actual


def match(expected: Any, actual: Any, path: str = "", key: str = "") -> list[str]:
    """Return human-readable differences; an empty list means the expectation holds."""
    where = path or "<root>"
    if expected is None:
        return [] if actual in (None, [], {}) else [f"{where}: expected absent, got {_show(actual)}"]
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            return [f"{where}: expected an object, got {_show(actual)}"]
        diffs: list[str] = []
        for k, v in expected.items():
            diffs += match(v, actual.get(k), f"{path}.{k}" if path else k, k)
        return diffs
    if isinstance(expected, list):
        return _match_list(expected, actual, path, key)
    if not _scalar_equal(key, expected, actual):
        return [f"{where}: expected {_show(expected)}, got {_show(actual)}"]
    return []


def _match_list(expected: list[Any], actual: Any, path: str, key: str) -> list[str]:
    where = path or "<root>"
    actual = actual or []
    if not isinstance(actual, list):
        return [f"{where}: expected a list, got {_show(actual)}"]
    if key in _ORDERED:
        if len(expected) != len(actual):
            return [f"{where}: expected {len(expected)} entries, got {len(actual)}"]
        return [d for i, (e, a) in enumerate(zip(expected, actual, strict=True)) for d in match(e, a, f"{path}[{i}]")]
    if key in _SET_EQUAL:
        return (
            [] if sorted(expected) == sorted(actual) else [f"{where}: expected {_show(expected)}, got {_show(actual)}"]
        )
    if not expected:
        return [] if not actual else [f"{where}: expected empty, got {_show(actual)}"]
    unused = list(range(len(actual)))
    diffs = []
    for e in expected:
        hit = next((i for i in unused if not match(e, actual[i], f"{path}[{i}]", key)), None)
        if hit is None:
            diffs.append(f"{where}: no entry matching {_show(e)} in {_show(actual)}")
        else:
            unused.remove(hit)
    return diffs
