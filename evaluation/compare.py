"""Compare two evaluation reports (e.g. prompt v1.3 vs v1.4, or flash-lite vs another model).

    python -m evaluation.compare evaluation/reports/heldout-A.json evaluation/reports/heldout-B.json

Prints the per-field metric change and the cases that flipped between PASS and FAIL. Refuses to
compare reports built on different labels (dataset fingerprint), unless --force is given.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from evaluation.metrics import FIELD_METRICS, SAFETY_METRICS


def compare(a: dict[str, Any], b: dict[str, Any]) -> list[str]:
    lines = [
        f"A: prompt {a.get('promptVersion')}  model {a.get('model')}  thinking {a.get('thinkingLevel')}",
        f"B: prompt {b.get('promptVersion')}  model {b.get('model')}  thinking {b.get('thinkingLevel')}",
        "",
    ]
    ma, mb = a["metrics"]["overall"], b["metrics"]["overall"]
    for metric in FIELD_METRICS:
        if ma[metric]["total"] or mb[metric]["total"]:
            ra, rb = _rate(ma[metric]), _rate(mb[metric])
            lines.append(f"{metric:10} {_pct(ra):>6} -> {_pct(rb):>6}  {_delta(ra, rb)}")
    for metric in SAFETY_METRICS:
        lines.append(f"{metric:10} {ma[metric]['incidents']:>6} -> {mb[metric]['incidents']:>6}  (incidents)")
    ca, cb = ma["cases"], mb["cases"]
    lines.append(f"{'fully':10} {ca['fullyCorrect']}/{ca['answered']} -> {cb['fullyCorrect']}/{cb['answered']}")

    oa = {r["id"]: r["outcome"] for r in a["results"]}
    ob = {r["id"]: r["outcome"] for r in b["results"]}
    flips = [(i, oa[i], ob[i]) for i in sorted(oa.keys() & ob.keys()) if oa[i] != ob[i]]
    if flips:
        lines += ["", "changed cases:"] + [f"  {i}: {x} -> {y}" for i, x, y in flips]
    return lines


def _rate(m: dict[str, Any]) -> float | None:
    return m["correct"] / m["total"] if m["total"] else None


def _pct(r: float | None) -> str:
    return "-" if r is None else f"{100 * r:.1f}%"


def _delta(a: float | None, b: float | None) -> str:
    if a is None or b is None:
        return ""
    d = 100 * (b - a)
    return "" if abs(d) < 0.05 else f"({d:+.1f})"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("a", type=Path)
    parser.add_argument("b", type=Path)
    parser.add_argument("--force", action="store_true", help="compare even if the labels differ")
    args = parser.parse_args()
    a, b = (json.loads(p.read_text(encoding="utf-8")) for p in (args.a, args.b))
    for report in (a, b):
        if "metrics" not in report:
            print("Report predates P07 metrics; rerun it with the current evaluation.run.")
            return 2
    if a.get("datasetFingerprint") != b.get("datasetFingerprint") and not args.force:
        print("Different datasets (fingerprint mismatch): results are not comparable. Use --force to override.")
        return 2
    print("\n".join(compare(a, b)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
