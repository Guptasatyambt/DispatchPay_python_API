"""Live smoke test: run the golden fixtures through the REAL Gemini provider.

    # needs DPAI_GEMINI_API_KEY and DPAI_GEMINI_MODEL in the environment or .env
    python scripts/smoke_gemini.py                 # all fixtures
    python scripts/smoke_gemini.py --only 06 09    # fixtures whose file name starts with these
    python scripts/smoke_gemini.py --delay 6       # seconds between calls (free-tier rate limits)

Sends the fixture transcripts and hints to Google. This is NOT the P07 evaluation (no held-out
set, no metrics), only a quick check that the prompt + schema + adapter work end to end.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import Settings  # noqa: E402
from app.contract.v1 import ExtractionRequest, ExtractionResponse  # noqa: E402
from app.errors import ApiError  # noqa: E402
from app.extraction.service import ExtractionService  # noqa: E402
from app.observability import configure_logging  # noqa: E402
from app.providers.gemini import GeminiProvider  # noqa: E402
from app.providers.mock import load_fixtures  # noqa: E402


def _diff(expected: Any, actual: Any, path: str = "") -> list[str]:
    if isinstance(expected, dict) and isinstance(actual, dict):
        out: list[str] = []
        for key in sorted(set(expected) | set(actual)):
            out += _diff(expected.get(key), actual.get(key), f"{path}.{key}" if path else key)
        return out
    if isinstance(expected, list) and isinstance(actual, list) and len(expected) == len(actual):
        return [d for i, (e, a) in enumerate(zip(expected, actual, strict=True)) for d in _diff(e, a, f"{path}[{i}]")]
    if expected != actual:
        want, got = json.dumps(expected, ensure_ascii=False), json.dumps(actual, ensure_ascii=False)
        return [f"{path}: expected {want} got {got}"]
    return []


async def run(only: list[str], delay: float) -> int:
    settings = Settings(llm_provider="gemini")
    configure_logging("WARNING")  # show provider errors (with Google's message), hide per-call info
    provider = GeminiProvider(settings)
    if reason := provider.readiness():
        print(f"Not configured: {reason}")
        return 2
    service = ExtractionService(provider, settings)
    fixtures = [f for f in load_fixtures(settings.mock_fixtures_dir) if not only or f["_file"][:2] in only]

    exact = 0
    for i, fixture in enumerate(fixtures):
        if i:
            await asyncio.sleep(delay)
        request = ExtractionRequest.model_validate(fixture["request"])
        try:
            response = await service.extract(request)
        except ApiError as exc:
            print(f"ERROR {fixture['_file']}: {exc.code} {exc.message}")
            continue
        got = response.model_dump(mode="json", exclude={"request_id", "schema_version", "metadata"})
        expected = ExtractionResponse.model_validate(
            {
                **fixture.get("expectedBody", fixture["providerOutput"]),
                "requestId": fixture["request"]["requestId"],
                "schemaVersion": "1",
                "metadata": response.metadata.model_dump(mode="json"),
            }
        ).model_dump(mode="json", exclude={"request_id", "schema_version", "metadata"})
        diffs = _diff(expected, got)
        label = "EXACT" if not diffs else "DIFF "
        exact += not diffs
        print(f"{label} {fixture['_file']}  ({response.metadata.latency_ms} ms, {response.metadata.model_version})")
        for d in diffs:
            print(f"        {d}")

    await provider.aclose()
    print(f"\n{exact}/{len(fixtures)} exact matches")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--only", nargs="*", default=[], help="fixture number prefixes, e.g. 01 06")
    parser.add_argument("--delay", type=float, default=4.0)
    args = parser.parse_args()
    return asyncio.run(run(args.only, args.delay))


if __name__ == "__main__":
    sys.exit(main())
