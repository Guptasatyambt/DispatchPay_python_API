"""Export the frozen v1 contract for the Spring team.

    python scripts/export_contract.py          # (re)write contract/openapi-v1.json and contract/examples/
    python scripts/export_contract.py --check  # CI: fail if the committed files are out of date

examples/ holds one real request/response pair per golden fixture, produced by running the
service with the mock provider. Spring's M11 mock extractor should replay these.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
import uuid
from pathlib import Path

import jwt
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402
from app.providers.mock import load_fixtures  # noqa: E402

CONTRACT_DIR = ROOT / "contract"
FIXTURES_DIR = CONTRACT_DIR / "fixtures" / "v1"


def _dump(data: object) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def build() -> dict[Path, str]:
    key = ec.generate_private_key(ec.SECP256R1())
    jwk = json.loads(jwt.algorithms.ECAlgorithm.to_jwk(key.public_key()))
    jwk.update({"kid": "export", "alg": "ES256"})
    files: dict[Path, str] = {}

    with tempfile.TemporaryDirectory() as tmp:
        jwks = Path(tmp) / "jwks.json"
        jwks.write_text(json.dumps({"keys": [jwk]}), encoding="utf-8")
        settings = Settings(_env_file=None, auth_jwks_path=jwks, mock_fixtures_dir=FIXTURES_DIR)
        app = create_app(settings, environ={})
        files[CONTRACT_DIR / "openapi-v1.json"] = _dump(app.openapi())

        with TestClient(app) as client:
            for fixture in load_fixtures(FIXTURES_DIR):
                request = fixture["request"]
                now = int(time.time())
                token = jwt.encode(
                    {
                        "iss": settings.auth_issuer,
                        "aud": settings.auth_audience,
                        "iat": now,
                        "exp": now + 60,
                        "jti": str(uuid.uuid4()),
                        "rid": request["requestId"],
                    },
                    key,
                    algorithm="ES256",
                    headers={"kid": "export"},
                )
                r = client.post("/internal/v1/extractions", json=request, headers={"Authorization": f"Bearer {token}"})
                if r.status_code != 200:
                    raise SystemExit(f"{fixture['_file']}: HTTP {r.status_code} {r.text}")
                response = r.json()
                response["metadata"]["latencyMs"] = 0  # keep files stable
                example = {"description": fixture["description"], "request": request, "response": response}
                files[CONTRACT_DIR / "examples" / fixture["_file"]] = _dump(example)
    return files


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="fail if committed contract files differ")
    args = parser.parse_args()

    files = build()
    stale = [p for p, text in files.items() if not p.exists() or p.read_text(encoding="utf-8") != text]
    if args.check:
        for p in stale:
            print(f"out of date: {p.relative_to(ROOT)}")
        return 1 if stale else 0
    for p, text in files.items():
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8", newline="\n")
    print(f"wrote {len(files)} files ({len(stale)} changed)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
