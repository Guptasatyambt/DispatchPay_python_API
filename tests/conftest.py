from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app

ISSUER = "dispatchpay-backend"
AUDIENCE = "dispatchpay-ai"
KID = "test-1"
FIXTURES_DIR = Path(__file__).resolve().parent.parent / "contract" / "fixtures" / "v1"


@pytest.fixture(scope="session")
def signing_key() -> ec.EllipticCurvePrivateKey:
    return ec.generate_private_key(ec.SECP256R1())


@pytest.fixture(scope="session")
def jwks_path(tmp_path_factory: pytest.TempPathFactory, signing_key: ec.EllipticCurvePrivateKey) -> Path:
    public_jwk = json.loads(jwt.algorithms.ECAlgorithm.to_jwk(signing_key.public_key()))
    public_jwk.update({"kid": KID, "alg": "ES256"})
    path = tmp_path_factory.mktemp("keys") / "jwks.json"
    path.write_text(json.dumps({"keys": [public_jwk]}), encoding="utf-8")
    return path


@pytest.fixture
def settings(jwks_path: Path) -> Settings:
    return Settings(_env_file=None, auth_jwks_path=jwks_path, mock_fixtures_dir=FIXTURES_DIR)


@pytest.fixture
def client(settings: Settings) -> Iterator[TestClient]:
    with TestClient(create_app(settings, environ={})) as c:
        yield c


TokenFactory = Callable[..., str]


@pytest.fixture
def make_token(signing_key: ec.EllipticCurvePrivateKey) -> TokenFactory:
    def factory(
        request_id: str, /, *, ttl: int = 120, kid: str = KID, key: Any = None, alg: str = "ES256", **overrides: Any
    ) -> str:
        now = int(time.time())
        claims = {
            "iss": ISSUER,
            "aud": AUDIENCE,
            "iat": now,
            "exp": now + ttl,
            "jti": str(uuid.uuid4()),
            "rid": request_id,
        }
        claims.update(overrides)
        claims = {k: v for k, v in claims.items() if v is not None}
        return jwt.encode(claims, key or signing_key, algorithm=alg, headers={"kid": kid})

    return factory


def load_fixture(name: str) -> dict[str, Any]:
    (path,) = FIXTURES_DIR.glob(f"*_{name}.json")
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture
def post(client: TestClient, make_token: TokenFactory) -> Callable[..., Any]:
    """POST a body with a valid token bound to its requestId."""

    def _post(body: dict[str, Any], token: str | None = None, **kwargs: Any) -> Any:
        token = token or make_token(body["requestId"])
        return client.post(
            "/internal/v1/extractions", json=body, headers={"Authorization": f"Bearer {token}"}, **kwargs
        )

    return _post


@pytest.fixture
def base_request() -> dict[str, Any]:
    return json.loads(json.dumps(load_fixture("cash_receipt_hinglish")["request"]))
