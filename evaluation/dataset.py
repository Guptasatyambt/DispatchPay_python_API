"""Labelled evaluation cases (JSONL) -> v1 extraction requests.

Layout::

    evaluation/datasets/v1/hints/<business>.json   tenant vocabulary sent as request hints
    evaluation/datasets/v1/<split>/<group>.jsonl   one case per line

Case fields: id, business, locale, transcript, tags, expect, and optionally capturedAt,
timezone, allowedIntents. Defaults: Thu 10 Dec 2026 09:30 IST, all intents allowed.
Splits: ``dev`` (tune prompts against it) and ``heldout`` (P07: other businesses, never tuned on).
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any

from app.contract.v1 import ExtractionRequest, Intent

DATASETS_DIR = Path(__file__).resolve().parent / "datasets" / "v1"
DEFAULT_CAPTURED_AT = "2026-12-10T04:00:00Z"
DEFAULT_TIMEZONE = "Asia/Kolkata"


@dataclass(frozen=True)
class Case:
    id: str
    group: str
    split: str
    business: str
    locale: str
    transcript: str
    expect: dict[str, Any]
    tags: list[str] = field(default_factory=list)
    captured_at: str = DEFAULT_CAPTURED_AT
    timezone: str = DEFAULT_TIMEZONE
    allowed_intents: list[str] | None = None

    def to_request(self) -> ExtractionRequest:
        return ExtractionRequest.model_validate(
            {
                "requestId": str(uuid.uuid5(uuid.NAMESPACE_URL, f"dispatchpay-eval/{self.split}/{self.id}")),
                "schemaVersion": "1",
                "transcript": self.transcript,
                "locale": self.locale,
                "allowedIntents": self.allowed_intents or [i.value for i in Intent],
                "captureContext": {
                    "capturedAt": self.captured_at,
                    "timezone": self.timezone,
                    "asrVersion": "eval",
                },
                "hints": business_hints(self.business),
            }
        )


@cache
def business_hints(business: str) -> dict[str, Any]:
    data = json.loads((DATASETS_DIR / "hints" / f"{business}.json").read_text(encoding="utf-8"))
    return data["hints"]


def load_cases(split: str, groups: list[str] | None = None) -> list[Case]:
    cases: list[Case] = []
    for path in sorted((DATASETS_DIR / split).glob("*.jsonl")):
        if groups and path.stem not in groups:
            continue
        for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip():
                continue
            row = json.loads(line)
            try:
                cases.append(
                    Case(
                        id=row["id"],
                        group=path.stem,
                        split=split,
                        business=row["business"],
                        locale=row["locale"],
                        transcript=row["transcript"],
                        expect=row["expect"],
                        tags=row.get("tags", []),
                        captured_at=row.get("capturedAt", DEFAULT_CAPTURED_AT),
                        timezone=row.get("timezone", DEFAULT_TIMEZONE),
                        allowed_intents=row.get("allowedIntents"),
                    )
                )
            except KeyError as exc:
                raise ValueError(f"{path.name}:{line_no}: missing {exc}") from None
    ids = [c.id for c in cases]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate case ids")
    return cases
