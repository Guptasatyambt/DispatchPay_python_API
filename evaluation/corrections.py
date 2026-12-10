"""Turn user corrections into labelled evaluation cases.

    python -m evaluation.corrections corrections.jsonl --split heldout [--group corrections] [--dry-run]

Input: one JSON object per line, exported by Spring (P08) when a user edits a proposal before
confirming it, or written by hand while reviewing reports::

    {"id": "corr-0001", "business": "biz_b", "locale": "hi-IN", "transcript": "...",
     "capturedAt": "2026-12-10T04:00:00Z", "timezone": "Asia/Kolkata",
     "corrected": { ...a v1 response body: status, intent, fields, missingFields, ambiguities... },
     "tags": ["optional"]}

``corrected`` must be the FINAL truth, written with hint NAMES (``matchedHint``), never Spring entity
IDs. It is validated against contract v1, then reduced to a partial expectation: for mentions only
``matchedHint`` is kept (spoken text varies), dates lose their ``raw`` words, and everything else
(intent, amounts, quantities, units, references, ambiguities, missing fields) is kept.

Rules:
* The business must have a hints file, and a business belongs to exactly one split: a correction
  from a dev business can never land in the held-out set (or the reverse).
* Case ids must be new. Re-importing the same id is refused, so labels never silently change.
* Output goes to ``datasets/v1/<split>/<group>.jsonl``. Files named ``corrections*.jsonl`` are
  git-ignored: they hold real users' transcripts. Commit one only with the business's consent.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from app.contract.v1.response import ExtractionBody
from evaluation.dataset import DATASETS_DIR, load_cases

SPLITS = ("dev", "heldout")


def to_expectation(corrected: dict[str, Any]) -> dict[str, Any]:
    """Validated v1 body -> partial expectation for ``evaluation.matching``."""
    body = ExtractionBody.model_validate(corrected).model_dump(mode="json", by_alias=True, exclude_none=True)
    expect: dict[str, Any] = {"status": body["status"]}
    for key in ("intent", "unsupportedReason", "detectedIntents"):
        if body.get(key):
            expect[key] = body[key]
    if body["status"] == "OK":
        expect["fields"] = _reduce(body.get("fields") or {})
        expect["missingFields"] = body.get("missingFields", [])
        expect["ambiguities"] = [{"field": a["field"], "reason": a["reason"]} for a in body.get("ambiguities", [])]
    return expect


def _reduce(node: Any, key: str = "") -> Any:
    if isinstance(node, list):
        return [_reduce(v, key) for v in node]
    if not isinstance(node, dict):
        return node
    if key.endswith("Mention") and "text" in node:  # a Mention object
        return {"matchedHint": node.get("matchedHint")}
    if "kind" in node and "raw" in node:  # a DateExpr
        return {k: v for k, v in node.items() if k != "raw"}
    # currency is always INR in v1: nothing to score.
    return {k: _reduce(v, k) for k, v in node.items() if k != "currency" and v not in ([], {})}


def import_corrections(rows: list[dict[str, Any]], split: str) -> list[dict[str, Any]]:
    other = SPLITS[1 - SPLITS.index(split)]
    other_businesses = {c.business for c in load_cases(other)}
    existing_ids = {c.id for s in SPLITS for c in load_cases(s)}
    cases = []
    for n, row in enumerate(rows, 1):
        where = f"line {n} ({row.get('id', '?')})"
        for key in ("id", "business", "locale", "transcript", "corrected"):
            if key not in row:
                raise ValueError(f"{where}: missing {key!r}")
        if row["id"] in existing_ids:
            raise ValueError(f"{where}: case id already exists; labels are never overwritten")
        if not (DATASETS_DIR / "hints" / f"{row['business']}.json").exists():
            raise ValueError(f"{where}: no hints file for business {row['business']!r}")
        if row["business"] in other_businesses:
            raise ValueError(f"{where}: business {row['business']!r} belongs to the {other} split")
        case = {
            "id": row["id"],
            "business": row["business"],
            "locale": row["locale"],
            "transcript": row["transcript"],
            "tags": ["correction", *row.get("tags", [])],
            "expect": to_expectation(row["corrected"]),
        }
        for key in ("capturedAt", "timezone", "allowedIntents"):
            if key in row:
                case[key] = row[key]
        existing_ids.add(row["id"])
        cases.append(case)
    return cases


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("input", type=Path)
    parser.add_argument("--split", required=True, choices=SPLITS)
    parser.add_argument("--group", default="corrections", help="output file stem (default: corrections)")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    rows = [json.loads(line) for line in args.input.read_text(encoding="utf-8").splitlines() if line.strip()]
    try:
        cases = import_corrections(rows, args.split)
    except ValueError as exc:
        print(f"Refused: {exc}")
        return 2
    out = DATASETS_DIR / args.split / f"{args.group}.jsonl"
    text = "".join(json.dumps(c, ensure_ascii=False) + "\n" for c in cases)
    if args.dry_run:
        print(text, end="")
    else:
        with out.open("a", encoding="utf-8") as fh:
            fh.write(text)
        print(f"Added {len(cases)} case(s) to {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
