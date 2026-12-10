"""P03 gate: provider-independent adapter, constrained output, timeouts, bounded retries,
classified errors, and invalid output never reaching Spring as a proposal."""

from __future__ import annotations

import asyncio
import copy
import json
import time
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

import app.main as main_module
from app.config import Settings
from app.contract.v1 import ExtractionResponse
from app.main import create_app
from app.providers.gemini import GeminiProvider
from app.providers.llm_schema import _FIELD_SCHEMAS, extraction_output_schema, superset_field_names
from app.providers.mock import load_fixtures
from tests.conftest import FIXTURES_DIR

FIXTURES = load_fixtures(FIXTURES_DIR)
API_KEY = "test-key-SHOULD-NEVER-BE-LOGGED"
TOP_KEYS = ["status", "intent", "fields", "detectedIntents", "missingFields", "ambiguities", "unsupportedReason"]


def gemini_reply(output: dict[str, Any] | str, finish: str = "STOP", **extra: Any) -> dict[str, Any]:
    text = output if isinstance(output, str) else json.dumps(output, ensure_ascii=False)
    return {
        "candidates": [{"content": {"role": "model", "parts": [{"text": text}]}, "finishReason": finish}],
        "usageMetadata": {"promptTokenCount": 900, "candidatesTokenCount": 120, "thoughtsTokenCount": 30},
        "modelVersion": "gemini-test-001",
        **extra,
    }


def as_gemini_would_say_it(provider_output: dict[str, Any]) -> dict[str, Any]:
    """Gemini fills every required top-level key, using explicit nulls."""
    out = {key: None for key in TOP_KEYS}
    out.update({"detectedIntents": [], "missingFields": [], "ambiguities": []})
    out.update(copy.deepcopy(provider_output))
    for amb in out["ambiguities"]:
        amb.setdefault("candidates", [])
    return out


class FakeGemini:
    """Scripted responses; each item is a dict (JSON 200), an int (status), an exception, or a callable."""

    def __init__(self) -> None:
        self.script: list[Any] = []
        self.requests: list[httpx.Request] = []

    async def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        step = self.script.pop(0) if self.script else 500
        if callable(step):
            step = await step(request)
        if isinstance(step, Exception):
            raise step
        if isinstance(step, int):
            return httpx.Response(step, json={"error": {"code": step, "message": "scripted"}})
        if isinstance(step, httpx.Response):
            return step
        return httpx.Response(200, json=step)


@pytest.fixture
def gemini_settings(settings: Settings) -> Settings:
    settings.llm_provider = "gemini"
    settings.gemini_api_key = API_KEY  # type: ignore[assignment]
    settings.gemini_model = "gemini-test"
    settings.gemini_total_budget_s = 5.0
    return Settings.model_validate(settings.model_dump())  # re-validate (SecretStr etc.)


@pytest.fixture
def fake() -> FakeGemini:
    return FakeGemini()


@pytest.fixture
def gclient(gemini_settings: Settings, fake: FakeGemini, monkeypatch) -> Iterator[TestClient]:
    transport = httpx.MockTransport(fake.handler)
    monkeypatch.setattr(main_module, "build_provider", lambda s: GeminiProvider(s, transport=transport))
    with TestClient(create_app(gemini_settings, environ={})) as c:
        yield c


@pytest.fixture
def gpost(gclient: TestClient, make_token) -> Callable[[dict[str, Any]], httpx.Response]:
    def _post(body: dict[str, Any]) -> httpx.Response:
        token = make_token(body["requestId"])
        return gclient.post("/internal/v1/extractions", json=body, headers={"Authorization": f"Bearer {token}"})

    return _post


def cash_request() -> dict[str, Any]:
    (f,) = [f for f in FIXTURES if f["_file"].startswith("01_")]
    return copy.deepcopy(f["request"])


CASH_OUTPUT = next(f for f in FIXTURES if f["_file"].startswith("01_"))["providerOutput"]


# ------------------------------------------------------------------ golden fixtures through the Gemini path


@pytest.mark.parametrize("fixture", FIXTURES, ids=[f["_file"] for f in FIXTURES])
def test_golden_fixture_via_gemini(gpost, fake: FakeGemini, fixture: dict[str, Any]) -> None:
    fake.script = [gemini_reply(as_gemini_would_say_it(fixture["providerOutput"]))]
    r = gpost(fixture["request"])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["metadata"]["provider"] == "gemini"
    assert body["metadata"]["modelVersion"] == "gemini-test-001"

    expected = ExtractionResponse.model_validate(
        {
            **fixture.get("expectedBody", fixture["providerOutput"]),
            "requestId": fixture["request"]["requestId"],
            "schemaVersion": "1",
            "metadata": body["metadata"],
        }
    ).model_dump(mode="json")
    assert body == expected


# ------------------------------------------------------------------ request shape


def test_payload_shape(gpost, fake: FakeGemini) -> None:
    fake.script = [gemini_reply(as_gemini_would_say_it(CASH_OUTPUT))]
    gpost(cash_request())
    (req,) = fake.requests
    assert req.url.path.endswith("/models/gemini-test:generateContent")
    assert req.headers["x-goog-api-key"] == API_KEY
    payload = json.loads(req.content)
    gen = payload["generationConfig"]
    assert gen["responseMimeType"] == "application/json"
    assert gen["responseJsonSchema"] == extraction_output_schema()
    assert "temperature" not in gen
    assert gen["thinkingConfig"] == {"thinkingLevel": "medium"}
    assert "DispatchPay" in payload["systemInstruction"]["parts"][0]["text"]
    user = json.loads(payload["contents"][0]["parts"][0]["text"])
    assert user["transcript"] == "Ramesh se paanch hazaar cash mile"
    assert user["hints"]["customers"][0]["name"] == "Ramesh Traders"
    assert "allowedIntents" not in user  # the model classifies freely; the guard enforces permissions


def test_thinking_level_sent_when_configured(gemini_settings: Settings) -> None:
    gemini_settings.gemini_thinking_level = "minimal"
    provider = GeminiProvider(gemini_settings)
    from app.contract.v1 import ExtractionRequest

    payload = provider.build_payload(ExtractionRequest.model_validate(cash_request()))
    assert payload["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "minimal"}


# ------------------------------------------------------------------ schema for constrained decoding

# Verified live against Gemini on 2026-12-10. maxItems / minimum / maximum / description were removed after
# Gemini rejected the schema with "too many states"; keep them out.
_SUPPORTED_KEYWORDS = {"type", "properties", "required", "additionalProperties", "enum", "items", "anyOf"}


def _keywords(node: Any, found: set[str]) -> set[str]:
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "properties":
                for sub in value.values():
                    _keywords(sub, found)
            else:
                found.add(key)
                _keywords(value, found)
    elif isinstance(node, list):
        for item in node:
            _keywords(item, found)
    return found


def test_llm_schema_uses_only_gemini_supported_keywords() -> None:
    used = _keywords(extraction_output_schema(), set())
    assert used <= _SUPPORTED_KEYWORDS, used - _SUPPORTED_KEYWORDS


def test_llm_schema_covers_exactly_the_contract_fields() -> None:
    assert set(_FIELD_SCHEMAS) == superset_field_names()


# ------------------------------------------------------------------ retries and classification


def test_transient_error_is_retried_once(gpost, fake: FakeGemini) -> None:
    fake.script = [503, gemini_reply(as_gemini_would_say_it(CASH_OUTPUT))]
    r = gpost(cash_request())
    assert r.status_code == 200 and len(fake.requests) == 2


@pytest.mark.parametrize(
    ("script", "status", "code"),
    [
        ([429, 429], 429, "PROVIDER_RATE_LIMITED"),
        ([503, 500], 503, "PROVIDER_UNAVAILABLE"),
        ([httpx.ReadTimeout("t"), httpx.ReadTimeout("t")], 504, "PROVIDER_TIMEOUT"),
        ([httpx.ConnectError("c"), httpx.ConnectError("c")], 503, "PROVIDER_UNAVAILABLE"),
    ],
)
def test_transient_failures_are_classified_and_retryable(gpost, fake, script, status, code) -> None:
    fake.script = list(script)
    r = gpost(cash_request())
    assert r.status_code == status
    assert r.json()["code"] == code and r.json()["retryable"] is True
    assert len(fake.requests) == 2  # 1 attempt + 1 retry, never more


@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_config_errors_are_not_retried(gpost, fake, status) -> None:
    fake.script = [status]
    r = gpost(cash_request())
    assert r.status_code == 503
    assert r.json() == {**r.json(), "code": "PROVIDER_UNAVAILABLE", "retryable": False}
    assert len(fake.requests) == 1


@pytest.mark.parametrize(
    "reply",
    [
        gemini_reply(as_gemini_would_say_it(CASH_OUTPUT), finish="MAX_TOKENS"),
        gemini_reply(as_gemini_would_say_it(CASH_OUTPUT), finish="SAFETY"),
        {"promptFeedback": {"blockReason": "SAFETY"}},
        {"candidates": []},
        gemini_reply("this is not json"),
        gemini_reply("[1, 2]"),
        gemini_reply(as_gemini_would_say_it({**CASH_OUTPUT, "fields": {**CASH_OUTPUT["fields"], "amount": 5000}})),
        gemini_reply(as_gemini_would_say_it({**CASH_OUTPUT, "fields": {**CASH_OUTPUT["fields"], "customerId": "x"}})),
    ],
    ids=["max-tokens", "safety", "blocked", "no-candidates", "not-json", "not-object", "number-amount", "fake-id"],
)
def test_unusable_output_is_502_and_not_retried(gpost, fake, reply) -> None:
    fake.script = [reply]
    r = gpost(cash_request())
    assert r.status_code == 502
    assert r.json()["code"] == "INVALID_MODEL_OUTPUT" and r.json()["retryable"] is False
    assert len(fake.requests) == 1


def test_thought_parts_are_ignored(gpost, fake) -> None:
    reply = gemini_reply(as_gemini_would_say_it(CASH_OUTPUT))
    reply["candidates"][0]["content"]["parts"].insert(0, {"text": "thinking...", "thought": True})
    fake.script = [reply]
    assert gpost(cash_request()).status_code == 200


def test_total_budget_is_enforced(gemini_settings: Settings, fake, make_token, monkeypatch) -> None:
    gemini_settings.gemini_total_budget_s = 0.6

    async def slow(_request: httpx.Request) -> dict[str, Any]:
        await asyncio.sleep(3)
        return gemini_reply(as_gemini_would_say_it(CASH_OUTPUT))

    fake.script = [slow, slow]
    transport = httpx.MockTransport(fake.handler)
    monkeypatch.setattr(main_module, "build_provider", lambda s: GeminiProvider(s, transport=transport))
    with TestClient(create_app(gemini_settings, environ={})) as c:
        body = cash_request()
        started = time.monotonic()
        r = c.post(
            "/internal/v1/extractions",
            json=body,
            headers={"Authorization": f"Bearer {make_token(body['requestId'])}"},
        )
        elapsed = time.monotonic() - started
    assert r.status_code == 504 and r.json()["code"] == "PROVIDER_TIMEOUT"
    assert elapsed < 1.5


def test_retry_after_beyond_budget_gives_up_early(gpost, fake) -> None:
    fake.script = [httpx.Response(429, headers={"Retry-After": "9"}, json={})]
    started = time.monotonic()
    r = gpost(cash_request())
    assert r.status_code == 429 and len(fake.requests) == 1
    assert time.monotonic() - started < 1


# ------------------------------------------------------------------ readiness, secrets, privacy


def test_not_ready_without_key(settings: Settings) -> None:
    settings.llm_provider = "gemini"
    settings.gemini_model = "gemini-test"
    with TestClient(create_app(settings, environ={})) as c:
        r = c.get("/internal/health/ready")
    assert r.status_code == 503 and r.json()["checks"]["provider"] == "fail"


def test_logs_never_contain_key_or_transcript(gpost, fake, capsys) -> None:
    fake.script = [503, gemini_reply(as_gemini_would_say_it(CASH_OUTPUT))]
    assert gpost(cash_request()).status_code == 200
    out = capsys.readouterr().out
    assert '"gemini_call"' in out and '"promptTokens": 900' in out
    assert API_KEY not in out
    assert "paanch hazaar" not in out and "Ramesh" not in out
