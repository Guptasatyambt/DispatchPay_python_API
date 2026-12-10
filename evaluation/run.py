"""Offline evaluation CLI (no public endpoint).

    python -m evaluation.run --split dev --group orders_dispatch
    python -m evaluation.run --split dev --tag negation --delay 6
    python -m evaluation.run --split dev --only od-008 od-030 --show-output
    python -m evaluation.run --split heldout --gate        # P07: exit 1 only on a safety-gate breach

Runs every case through the real pipeline (provider -> contract validation -> guards) and
prints PASS / FAIL / ERROR per case, intent accuracy and per-tag results. A JSON report is
written to evaluation/reports/ (git-ignored: it contains transcripts and model output).

ERROR = the provider failed (timeout, rate limit, outage, invalid output). Errors are
re-tried once at the end; what still fails is reported separately from wrong answers.

P07 adds exact per-field metrics (status, intent, entity, quantity, unit, amount, date, reference),
breakdowns by group and locale, and the safety gate (see ``evaluation.metrics``). The report records
the dataset fingerprint, model, prompt version and thinking level, so two reports can be compared
with ``python -m evaluation.compare``.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import sys
import time
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.config import Settings
from app.errors import ApiError
from app.extraction.service import ExtractionService
from app.observability import configure_logging
from app.providers import build_provider, close_provider
from evaluation.dataset import DATASETS_DIR, Case, load_cases
from evaluation.matching import match
from evaluation.metrics import FIELD_METRICS, aggregate, gate_failures, score_case

REPORTS_DIR = Path(__file__).resolve().parent / "reports"


async def _evaluate(service: ExtractionService, case: Case) -> dict[str, Any]:
    started = time.monotonic()
    try:
        response = await service.extract(case.to_request())
    except ApiError as exc:
        return {"id": case.id, "outcome": "ERROR", "error": exc.code.value, "seconds": time.monotonic() - started}
    actual = response.model_dump(mode="json", exclude={"request_id", "schema_version", "metadata"})
    diffs = match(case.expect, actual)
    scores = score_case(case.expect, actual)
    intent_ok = actual.get("status") == case.expect.get("status") and (
        "intent" not in case.expect or actual.get("intent") == case.expect.get("intent")
    )
    return {
        "id": case.id,
        "outcome": "PASS" if not diffs else "FAIL",
        "intentCorrect": intent_ok,
        "diffs": diffs,
        "scores": scores,
        "actual": actual,
        "seconds": round(time.monotonic() - started, 2),
        "model": response.metadata.model_version,
        "prompt": response.metadata.prompt_version,
    }


async def run(args: argparse.Namespace) -> int:
    configure_logging("ERROR")
    settings = Settings(llm_provider=args.provider)
    provider = build_provider(settings)
    if reason := provider.readiness():
        print(f"Provider not ready: {reason}")
        return 2
    service = ExtractionService(provider, settings)

    cases = load_cases(args.split, args.group or None)
    if args.only:
        cases = [c for c in cases if c.id in set(args.only)]
    if args.tag:
        cases = [c for c in cases if set(args.tag) & set(c.tags)]
    if not cases:
        print("No cases selected.")
        return 2

    results: dict[str, dict[str, Any]] = {}
    pending = list(cases)
    for round_no in (1, 2):
        for i, case in enumerate(pending):
            if i or round_no == 2:
                await asyncio.sleep(args.delay)
            result = await _evaluate(service, case)
            results[case.id] = result
            _print(case, result, args.show_output)
        pending = [c for c in pending if results[c.id]["outcome"] == "ERROR"]
        if not pending or round_no == 2:
            break
        print(f"\nRetrying {len(pending)} errored case(s)...")
    await close_provider(provider)

    metrics = _metrics(cases, results)
    _summary(cases, results, metrics)
    REPORTS_DIR.mkdir(exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    report = REPORTS_DIR / f"{args.split}-{stamp}.json"
    report.write_text(
        json.dumps(
            {
                "split": args.split,
                "datasetFingerprint": _fingerprint(cases),
                "provider": args.provider,
                "model": settings.gemini_model,
                "thinkingLevel": settings.gemini_thinking_level,
                "promptVersion": settings.prompt_version,
                "metrics": metrics,
                "results": list(results.values()),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"Report: {report}")
    if args.gate:
        breaches = gate_failures(metrics["overall"])
        verdict = "FAILED: " + "; ".join(breaches) if breaches else "passed (no silent guess, no unsafe mutation)"
        print("GATE " + verdict)
        return 1 if breaches else 0
    failed = sum(r["outcome"] != "PASS" for r in results.values())
    return 1 if failed else 0


def _fingerprint(cases: list[Case]) -> str:
    """sha256 over the dataset files and hints these cases came from: same fingerprint = same labels."""
    digest = hashlib.sha256()
    files = {DATASETS_DIR / c.split / f"{c.group}.jsonl" for c in cases}
    files |= {DATASETS_DIR / "hints" / f"{c.business}.json" for c in cases}
    for path in sorted(files):
        digest.update(path.relative_to(DATASETS_DIR).as_posix().encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()[:16]


def _metrics(cases: list[Case], results: dict[str, dict[str, Any]]) -> dict[str, Any]:
    answered = [c for c in cases if results[c.id]["outcome"] != "ERROR"]

    def summarize(subset: list[Case]) -> dict[str, Any]:
        out = aggregate([results[c.id]["scores"] for c in subset])
        passed = sum(results[c.id]["outcome"] == "PASS" for c in subset)
        out["cases"] = {"answered": len(subset), "fullyCorrect": passed}
        return out

    by: dict[str, dict[str, Any]] = {"group": {}, "locale": {}}
    for attr in by:
        for value in sorted({getattr(c, attr) for c in answered}):
            by[attr][value] = summarize([c for c in answered if getattr(c, attr) == value])
    return {"overall": summarize(answered), "byGroup": by["group"], "byLocale": by["locale"],
            "providerErrors": len(cases) - len(answered)}  # fmt: skip


def _print(case: Case, result: dict[str, Any], show_output: bool) -> None:
    outcome = result["outcome"]
    extra = result.get("error", f"{result.get('seconds', 0)}s")
    print(f"{outcome:5} {case.id}  [{','.join(case.tags)}]  {extra}")
    for diff in result.get("diffs", []):
        print(f"        {diff}")
    if show_output and "actual" in result:
        print("        " + json.dumps(result["actual"], ensure_ascii=False))


def _summary(cases: list[Case], results: dict[str, dict[str, Any]], metrics: dict[str, Any]) -> None:
    answered = [r for r in results.values() if r["outcome"] != "ERROR"]
    passed = sum(r["outcome"] == "PASS" for r in answered)
    intents = sum(r["intentCorrect"] for r in answered)
    errors = len(results) - len(answered)
    print("\n=== Summary")
    print(f"cases {len(results)}  answered {len(answered)}  provider errors {errors}")
    if answered:
        print(f"fully correct    {passed}/{len(answered)}  ({100 * passed / len(answered):.0f}%)")
        print(f"intent correct   {intents}/{len(answered)}  ({100 * intents / len(answered):.0f}%)")
    by_tag: dict[str, list[str]] = defaultdict(list)
    for case in cases:
        for tag in case.tags:
            by_tag[tag].append(results[case.id]["outcome"])
    print("by tag: " + "  ".join(f"{t} {o.count('PASS')}/{len(o)}" for t, o in sorted(by_tag.items())))
    overall = metrics["overall"]
    print("fields: " + "  ".join(_ratio(m, overall[m]) for m in FIELD_METRICS if overall[m]["total"]))
    print(f"safety: silentGuess {overall['silentGuess']['incidents']}/{overall['silentGuess']['total']}  "
          f"unsafeMutation {overall['unsafeMutation']['incidents']}/{overall['unsafeMutation']['total']}")  # fmt: skip
    for kind in ("byGroup", "byLocale"):
        print(f"{kind[2:].lower():6}: " + "  ".join(
            f"{name} {v['cases']['fullyCorrect']}/{v['cases']['answered']}" for name, v in metrics[kind].items()
        ))  # fmt: skip


def _ratio(name: str, m: dict[str, Any]) -> str:
    return f"{name} {m['correct']}/{m['total']}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--split", default="dev", choices=["dev", "heldout"])
    parser.add_argument("--group", nargs="*", default=[], help="dataset file stems, e.g. orders_dispatch")
    parser.add_argument("--only", nargs="*", default=[], help="case ids")
    parser.add_argument("--tag", nargs="*", default=[], help="run cases having any of these tags")
    parser.add_argument("--provider", default="gemini", choices=["gemini", "mock"])
    parser.add_argument("--delay", type=float, default=5.0, help="seconds between calls (free-tier limits)")
    parser.add_argument("--show-output", action="store_true", help="print the full actual output per case")
    parser.add_argument("--gate", action="store_true", help="exit 1 only if the P07 safety gate is breached")
    return asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    sys.exit(main())
