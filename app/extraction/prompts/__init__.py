"""Versioned prompts. A prompt change = a new promptVersion (recorded in every response's metadata)."""

from __future__ import annotations

import json
from functools import cache
from pathlib import Path

from app.contract.v1 import ExtractionRequest

_DIR = Path(__file__).resolve().parent
# Never edit a released prompt file: add a new version and point DPAI_PROMPT_VERSION at it.
PROMPT_VERSIONS = {
    "v1.0": _DIR / "v1" / "system-v1.0.md",
    "v1.1": _DIR / "v1" / "system-v1.1.md",  # P04: order/dispatch cues, required fields, examples
    "v1.2": _DIR / "v1" / "system-v1.2.md",  # P04: free word order, no action-word dates, always latin
    "v1.3": _DIR / "v1" / "system-v1.3.md",  # P05: payment cues, instruments, future/negation, unsupported money ops
    "v1.4": _DIR / "v1" / "system-v1.4.md",  # P06: inward vs return, queries, questions, splits, arbitrary queries
}


@cache
def system_prompt(version: str) -> str:
    try:
        return PROMPT_VERSIONS[version].read_text(encoding="utf-8")
    except KeyError:
        raise ValueError(f"unknown prompt version {version!r}") from None


def user_message(request: ExtractionRequest) -> str:
    """The transcript and hints, serialized as JSON so that they stay data, never instructions."""
    hints = request.hints.model_dump(mode="json", exclude_none=True)
    payload = {"locale": request.locale.value, "transcript": request.transcript, "hints": hints}
    return json.dumps(payload, ensure_ascii=False)
