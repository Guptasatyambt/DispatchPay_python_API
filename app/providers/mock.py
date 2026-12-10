"""Deterministic provider backed by the golden fixtures in contract/fixtures/v1.

Used by tests and by Spring during M11 development: a known transcript returns its
fixture's ``providerOutput``; anything else returns UNSUPPORTED / UNKNOWN_REQUEST.

P08 failure simulation, so Spring can test every error path without a real LLM. A transcript
that is exactly one of these makes the mock fail the way the real provider can:

    __mock:timeout__          504 PROVIDER_TIMEOUT       retryable
    __mock:rate_limited__     429 PROVIDER_RATE_LIMITED  retryable
    __mock:unavailable__      503 PROVIDER_UNAVAILABLE   retryable
    __mock:misconfigured__    503 PROVIDER_UNAVAILABLE   not retryable
    __mock:invalid_output__   502 INVALID_MODEL_OUTPUT   not retryable (output breaks contract v1)
    __mock:slow:<seconds>__   answers UNSUPPORTED after <seconds> (max 60), to test Spring's timeouts

The mock never runs in prod (startup refuses it), so these words cannot reach users.
"""

from __future__ import annotations

import asyncio
import json
import re
import unicodedata
from pathlib import Path
from typing import Any

from app.contract.v1 import ErrorCode, ExtractionRequest, ProviderName
from app.providers.base import ProviderError, ProviderResult

MOCK_MODEL_VERSION = "mock-fixtures-v1"

_UNKNOWN: dict[str, Any] = {"status": "UNSUPPORTED", "unsupportedReason": "UNKNOWN_REQUEST"}

_SIMULATED_ERRORS = {
    "__mock:timeout__": (ErrorCode.PROVIDER_TIMEOUT, 504, True, "Extraction provider timed out."),
    "__mock:rate_limited__": (ErrorCode.PROVIDER_RATE_LIMITED, 429, True, "Extraction provider is rate limited."),
    "__mock:unavailable__": (ErrorCode.PROVIDER_UNAVAILABLE, 503, True, "Extraction provider is unavailable."),
    "__mock:misconfigured__": (
        ErrorCode.PROVIDER_UNAVAILABLE, 503, False, "Extraction provider is not configured."
    ),
}  # fmt: skip
_INVALID_OUTPUT = "__mock:invalid_output__"
_SLOW = re.compile(r"^__mock:slow:(\d{1,2})__$")
MAX_SIMULATED_DELAY_S = 60


def normalize_transcript(text: str) -> str:
    return " ".join(unicodedata.normalize("NFC", text).casefold().split())


def load_fixtures(directory: Path) -> list[dict[str, Any]]:
    fixtures = []
    for path in sorted(directory.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        data["_file"] = path.name
        fixtures.append(data)
    return fixtures


class MockProvider:
    name = ProviderName.MOCK

    def __init__(self, fixtures_dir: Path) -> None:
        self._outputs: dict[str, dict[str, Any]] = {}
        self._error: str | None = None
        try:
            for fixture in load_fixtures(fixtures_dir):
                key = normalize_transcript(fixture["request"]["transcript"])
                output = fixture["providerOutput"]
                if key in self._outputs and self._outputs[key] != output:
                    raise ValueError(f"{fixture['_file']}: same transcript as another fixture, different output")
                self._outputs[key] = output
        except (OSError, KeyError, ValueError) as exc:
            self._error = f"fixtures not loadable: {exc}"
        if not self._outputs and self._error is None:
            self._error = f"no fixtures in {fixtures_dir}"

    def readiness(self) -> str | None:
        return self._error

    async def extract(self, request: ExtractionRequest) -> ProviderResult:
        transcript = request.transcript.strip()
        if transcript in _SIMULATED_ERRORS:
            raise ProviderError(*_SIMULATED_ERRORS[transcript])
        if transcript == _INVALID_OUTPUT:
            # A fabricated ID field: exactly what the strict contract must reject.
            bad = {"status": "OK", "intent": "RECORD_CASH_RECEIPT", "fields": {"customerId": 42, "amount": 5000}}
            return ProviderResult(output=bad, model_version=MOCK_MODEL_VERSION)
        if slow := _SLOW.match(transcript):
            await asyncio.sleep(min(int(slow.group(1)), MAX_SIMULATED_DELAY_S))
        output = self._outputs.get(normalize_transcript(request.transcript), _UNKNOWN)
        return ProviderResult(output=json.loads(json.dumps(output)), model_version=MOCK_MODEL_VERSION)
