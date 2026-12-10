"""Gemini adapter over plain HTTP (httpx, no SDK).

Timing: each attempt is capped at ``gemini_attempt_timeout_s``, and the whole call
(attempts + backoff) at ``gemini_total_budget_s``, which stays below Spring's HTTP read
timeout so Spring always gets a classified error, never a cut connection.

Retries: only transient failures (timeouts, connection errors, 408/429/5xx), at most
``gemini_max_retries`` extra attempts. Invalid or blocked output is never retried here.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from typing import Any

import httpx

from app.config import Settings
from app.contract.v1 import ErrorCode, ExtractionRequest, ProviderName
from app.extraction.prompts import system_prompt, user_message
from app.observability import log_fields
from app.providers.base import ProviderError, ProviderResult
from app.providers.llm_schema import extraction_output_schema
from app.providers.normalize import normalize_output

log = logging.getLogger(__name__)

_TRANSIENT_STATUS = {408, 429, 500, 502, 503, 504}


class _Transient(Exception):
    def __init__(self, kind: str, retry_after: float | None = None) -> None:
        super().__init__(kind)
        self.kind = kind  # "timeout" | "rate_limited" | "unavailable"
        self.retry_after = retry_after


def invalid_output(reason: str) -> ProviderError:
    log.warning("gemini_invalid_output", extra=log_fields(reason=reason))
    return ProviderError(
        ErrorCode.INVALID_MODEL_OUTPUT, 502, False, "The model returned no usable proposal. Use manual entry."
    )


class GeminiProvider:
    name = ProviderName.GEMINI

    def __init__(self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._s = settings
        self._client = httpx.AsyncClient(
            base_url=settings.gemini_base_url.rstrip("/") + "/",
            transport=transport,
            timeout=httpx.Timeout(settings.gemini_attempt_timeout_s),
            limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
        )
        self._system_prompt = system_prompt(settings.prompt_version)

    async def aclose(self) -> None:
        await self._client.aclose()

    def readiness(self) -> str | None:
        if self._s.gemini_api_key is None or not self._s.gemini_api_key.get_secret_value():
            return "DPAI_GEMINI_API_KEY is not set"
        if not self._s.gemini_model:
            return "DPAI_GEMINI_MODEL is not set"
        return None

    def build_payload(self, request: ExtractionRequest) -> dict[str, Any]:
        generation_config: dict[str, Any] = {
            "responseMimeType": "application/json",
            "responseJsonSchema": extraction_output_schema(),
            "maxOutputTokens": self._s.gemini_max_output_tokens,
        }
        if self._s.gemini_thinking_level:
            generation_config["thinkingConfig"] = {"thinkingLevel": self._s.gemini_thinking_level}
        # No temperature/topP/topK: newer Gemini models ignore them and may reject them.
        return {
            "systemInstruction": {"parts": [{"text": self._system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_message(request)}]}],
            "generationConfig": generation_config,
        }

    async def extract(self, request: ExtractionRequest) -> ProviderResult:
        not_ready = self.readiness()
        if not_ready:
            log.error("gemini_not_configured", extra=log_fields(reason=not_ready))
            raise ProviderError(ErrorCode.PROVIDER_UNAVAILABLE, 503, False, "Extraction provider is not configured.")

        payload = self.build_payload(request)
        deadline = time.monotonic() + self._s.gemini_total_budget_s
        attempts = self._s.gemini_max_retries + 1
        last: _Transient | None = None

        for attempt in range(1, attempts + 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0.2:
                break
            try:
                async with asyncio.timeout(remaining):
                    data = await self._call(payload, attempt)
                return self._parse(data)
            except _Transient as exc:
                last = exc
            except TimeoutError:
                last = _Transient("timeout")  # total budget hit mid-attempt
                break

            if attempt < attempts:
                delay = last.retry_after if last.retry_after is not None else random.uniform(0.3, 1.0) * attempt  # noqa: S311
                if time.monotonic() + delay >= deadline - 0.5:
                    break
                await asyncio.sleep(delay)

        kind = last.kind if last else "timeout"
        log.warning("gemini_gave_up", extra=log_fields(reason=kind, attempts=attempts))
        if kind == "rate_limited":
            raise ProviderError(ErrorCode.PROVIDER_RATE_LIMITED, 429, True, "Extraction provider is rate limited.")
        if kind == "timeout":
            raise ProviderError(ErrorCode.PROVIDER_TIMEOUT, 504, True, "Extraction provider timed out.")
        raise ProviderError(ErrorCode.PROVIDER_UNAVAILABLE, 503, True, "Extraction provider is unavailable.")

    async def _call(self, payload: dict[str, Any], attempt: int) -> dict[str, Any]:
        started = time.perf_counter()
        api_key = self._s.gemini_api_key.get_secret_value() if self._s.gemini_api_key else ""
        try:
            response = await self._client.post(
                f"models/{self._s.gemini_model}:generateContent",
                json=payload,
                headers={"x-goog-api-key": api_key},
            )
        except httpx.TimeoutException:
            self._log_call(attempt, "timeout", started)
            raise _Transient("timeout") from None
        except httpx.TransportError as exc:
            self._log_call(attempt, f"transport:{type(exc).__name__}", started)
            raise _Transient("unavailable") from None

        self._log_call(attempt, response.status_code, started, response)
        if response.status_code == 200:
            try:
                return response.json()
            except ValueError:
                raise invalid_output("response_not_json") from None
        if response.status_code in _TRANSIENT_STATUS:
            kind = "rate_limited" if response.status_code == 429 else "unavailable"
            if response.status_code in {408, 504}:
                kind = "timeout"
            raise _Transient(kind, _retry_after(response))

        # 400/401/403/404...: our configuration or request is wrong. Retrying will not help.
        log.error(
            "gemini_rejected_request",
            extra=log_fields(status=response.status_code, error=_error_message(response)),
        )
        raise ProviderError(ErrorCode.PROVIDER_UNAVAILABLE, 503, False, "Extraction provider rejected the request.")

    def _parse(self, data: dict[str, Any]) -> ProviderResult:
        block = (data.get("promptFeedback") or {}).get("blockReason")
        if block:
            raise invalid_output(f"prompt_blocked:{block}")
        candidates = data.get("candidates") or []
        if not candidates:
            raise invalid_output("no_candidates")
        candidate = candidates[0]
        finish = candidate.get("finishReason")
        if finish != "STOP":
            raise invalid_output(f"finish_reason:{finish}")
        parts = (candidate.get("content") or {}).get("parts") or []
        text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
        try:
            output = json.loads(text)
        except ValueError:
            raise invalid_output("text_not_json") from None
        if not isinstance(output, dict):
            raise invalid_output("json_not_object")
        model_version = str(data.get("modelVersion") or self._s.gemini_model)[:100]
        return ProviderResult(output=normalize_output(output), model_version=model_version)

    def _log_call(
        self, attempt: int, outcome: int | str, started: float, response: httpx.Response | None = None
    ) -> None:
        fields: dict[str, Any] = {
            "provider": "gemini",
            "model": self._s.gemini_model,
            "attempt": attempt,
            "outcome": outcome,
            "latencyMs": round((time.perf_counter() - started) * 1000, 1),
        }
        if response is not None and response.status_code == 200:
            try:
                usage = response.json().get("usageMetadata") or {}
            except ValueError:
                usage = {}
            prompt_t = usage.get("promptTokenCount", 0)
            output_t = usage.get("candidatesTokenCount", 0)
            thoughts_t = usage.get("thoughtsTokenCount", 0)
            fields.update(promptTokens=prompt_t, outputTokens=output_t, thoughtsTokens=thoughts_t)
            if self._s.gemini_price_input_per_mtok is not None and self._s.gemini_price_output_per_mtok is not None:
                cost = (
                    prompt_t * self._s.gemini_price_input_per_mtok
                    + (output_t + thoughts_t) * self._s.gemini_price_output_per_mtok
                ) / 1_000_000
                fields["estCostUsd"] = round(cost, 8)
        log.info("gemini_call", extra=log_fields(**fields))


def _retry_after(response: httpx.Response) -> float | None:
    value = response.headers.get("retry-after")
    if value and value.replace(".", "", 1).isdigit():
        return min(float(value), 10.0)
    return None


def _error_message(response: httpx.Response) -> str:
    try:
        return str(response.json().get("error", {}).get("message", ""))[:300]
    except ValueError:
        return response.text[:300]
