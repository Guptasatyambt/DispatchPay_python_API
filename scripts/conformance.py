"""P08 conformance check: does a running dispatchpay-ai behave exactly as contract v1 promises?

    python scripts/conformance.py --base-url http://localhost:8000 --private-key .dev-keys/private.pem

Spring's CI can run this against the service it integrates with (mock mode), before and after
switching the feature flag. It plays Spring's role: signs a fresh ES256 token per call with the
given private key (the service must have the matching public key in its JWKS).

Checks:
* health: live and ready answer 200;
* golden transcripts: every ``contract/examples/*.json`` request yields exactly the example's
  proposal (status, intent, fields, missingFields, ambiguities, ...). ``metadata`` is checked for
  shape only (provider, modelVersion, promptVersion, latencyMs), because it varies by deployment;
* correlation: ``X-Correlation-Id`` sent is echoed back;
* auth: no token, token bound to another requestId, and a replayed token are all 401 UNAUTHENTICATED;
* strict contract: an unknown field and a wrong schemaVersion are 422 CONTRACT_VIOLATION;
* failures (mock provider only): each simulated provider failure returns its documented status, code
  and ``retryable`` flag, and never a proposal.

Golden examples are only answered by the mock provider; against Gemini, run with ``--skip-golden``.
Exit code 0 = conformant.
"""

from __future__ import annotations

import argparse
import copy
import json
import sys
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

EXAMPLES_DIR = Path(__file__).resolve().parent.parent / "contract" / "examples"
URL = "/internal/v1/extractions"

# transcript -> (http status, error code, retryable); see app/providers/mock.py.
SIMULATED_FAILURES = {
    "__mock:timeout__": (504, "PROVIDER_TIMEOUT", True),
    "__mock:rate_limited__": (429, "PROVIDER_RATE_LIMITED", True),
    "__mock:unavailable__": (503, "PROVIDER_UNAVAILABLE", True),
    "__mock:misconfigured__": (503, "PROVIDER_UNAVAILABLE", False),
    "__mock:invalid_output__": (502, "INVALID_MODEL_OUTPUT", False),
}
_METADATA_KEYS = {"provider", "modelVersion", "promptVersion", "latencyMs"}


@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""


Signer = Callable[[str], str]


def run_checks(client: httpx.Client, sign: Signer, *, golden: bool = True, failures: bool = True) -> list[Check]:
    checks: list[Check] = []
    examples = [
        json.loads(p.read_text(encoding="utf-8")) | {"_name": p.stem} for p in sorted(EXAMPLES_DIR.glob("*.json"))
    ]
    base = examples[0]["request"]

    def post(body: dict[str, Any], token: str | None, **headers: str) -> httpx.Response:
        auth = {"Authorization": f"Bearer {token}"} if token else {}
        return client.post(URL, json=body, headers={**auth, **headers})

    def fresh(body: dict[str, Any], **changes: Any) -> dict[str, Any]:
        body = copy.deepcopy(body)
        body.update({"requestId": str(uuid.uuid4()), **changes})
        return body

    for path in ("/internal/health/live", "/internal/health/ready"):
        r = client.get(path)
        checks.append(Check(f"health {path}", r.status_code == 200, f"HTTP {r.status_code}"))

    if golden:
        for ex in examples:
            correlation = str(uuid.uuid4())
            r = post(ex["request"], sign(ex["request"]["requestId"]), **{"X-Correlation-Id": correlation})
            problems = _compare(ex["response"], r)
            if r.headers.get("X-Correlation-Id") != correlation:
                problems.append("X-Correlation-Id not echoed")
            checks.append(Check(f"golden {ex['_name']}", not problems, "; ".join(problems)))

    body = fresh(base)
    r = post(body, None)
    checks.append(_expect_error("auth: no token", r, 401, "UNAUTHENTICATED"))
    r = post(body, sign(str(uuid.uuid4())))
    checks.append(_expect_error("auth: token for another requestId", r, 401, "UNAUTHENTICATED"))
    token = sign(body["requestId"])
    first, replay = post(body, token), post(body, token)
    checks.append(Check("auth: first use of a token", first.status_code == 200, f"HTTP {first.status_code}"))
    checks.append(_expect_error("auth: replayed token", replay, 401, "UNAUTHENTICATED"))

    strict = fresh(base, surprise=True)
    checks.append(
        _expect_error("contract: unknown field", post(strict, sign(strict["requestId"])), 422, "CONTRACT_VIOLATION")
    )
    v2 = fresh(base, schemaVersion="2")
    checks.append(
        _expect_error("contract: schemaVersion 2", post(v2, sign(v2["requestId"])), 422, "CONTRACT_VIOLATION")
    )

    if failures:
        for transcript, (status, code, retryable) in SIMULATED_FAILURES.items():
            req = fresh(base, transcript=transcript)
            r = post(req, sign(req["requestId"]))
            check = _expect_error(f"failure {transcript}", r, status, code)
            if check.ok and r.json().get("retryable") is not retryable:
                check = Check(check.name, False, f"retryable should be {retryable}")
            checks.append(check)
        req = fresh(base, transcript="__mock:slow:2__")
        started = time.monotonic()
        r = post(req, sign(req["requestId"]))
        took = time.monotonic() - started
        ok = r.status_code == 200 and r.json().get("status") == "UNSUPPORTED" and took >= 2
        checks.append(Check("failure __mock:slow:2__", ok, f"HTTP {r.status_code} after {took:.1f}s"))
    return checks


def _compare(expected: dict[str, Any], r: httpx.Response) -> list[str]:
    if r.status_code != 200:
        return [f"HTTP {r.status_code}: {r.text[:200]}"]
    actual = r.json()
    problems = []
    for key, value in expected.items():
        if key == "metadata":
            continue
        if actual.get(key) != value:
            problems.append(f"{key}: expected {json.dumps(value, ensure_ascii=False)}, got "
                            f"{json.dumps(actual.get(key), ensure_ascii=False)}")  # fmt: skip
    extra = set(actual) - set(expected)
    if extra:
        problems.append(f"unexpected keys {sorted(extra)}")
    meta = actual.get("metadata") or {}
    if set(meta) != _METADATA_KEYS:
        problems.append(f"metadata keys {sorted(meta)}")
    return problems


def _expect_error(name: str, r: httpx.Response, status: int, code: str) -> Check:
    try:
        body = r.json()
    except ValueError:
        body = {}
    ok = r.status_code == status and body.get("code") == code and "correlationId" in body
    if ok and body.get("status") is not None:
        ok = False  # an error must never carry a proposal
    return Check(name, ok, f"HTTP {r.status_code} {body.get('code')}")


def _signer(private_key: Path, kid: str, issuer: str, audience: str) -> Signer:
    import jwt

    key = private_key.read_bytes()

    def sign(request_id: str) -> str:
        now = int(time.time())
        claims = {"iss": issuer, "aud": audience, "iat": now, "exp": now + 60, "jti": str(uuid.uuid4()),
                  "rid": request_id}  # fmt: skip
        return jwt.encode(claims, key, algorithm="ES256", headers={"kid": kid})

    return sign


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument("--private-key", type=Path, default=Path(".dev-keys/private.pem"))
    parser.add_argument("--kid", default="dev-1")
    parser.add_argument("--issuer", default="dispatchpay-backend")
    parser.add_argument("--audience", default="dispatchpay-ai")
    parser.add_argument("--skip-golden", action="store_true", help="for a real provider: golden answers are mock-only")
    parser.add_argument("--skip-failures", action="store_true", help="for a real provider: no failure simulation")
    args = parser.parse_args()
    sign = _signer(args.private_key, args.kid, args.issuer, args.audience)
    with httpx.Client(base_url=args.base_url, timeout=30) as client:
        checks = run_checks(client, sign, golden=not args.skip_golden, failures=not args.skip_failures)
    for c in checks:
        print(f"{'PASS' if c.ok else 'FAIL'}  {c.name}  {c.detail if not c.ok else ''}".rstrip())
    failed = [c for c in checks if not c.ok]
    print(f"\n{len(checks) - len(failed)}/{len(checks)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
