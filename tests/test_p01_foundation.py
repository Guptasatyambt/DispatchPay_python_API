"""P01 gate: health probes, auth, structured errors, no business credentials."""

from __future__ import annotations

import json
import uuid

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from fastapi.testclient import TestClient

from app.config import Environment, ForbiddenCredentialsError, Settings, assert_no_business_credentials
from app.main import create_app
from app.security import AuthConfigError

URL = "/internal/v1/extractions"


# ------------------------------------------------------------------ health


def test_liveness(client: TestClient) -> None:
    r = client.get("/internal/health/live")
    assert r.status_code == 200 and r.json() == {"status": "live"}


def test_readiness_ok(client: TestClient) -> None:
    r = client.get("/internal/health/ready")
    assert r.status_code == 200 and r.json()["status"] == "ready"


def test_readiness_fails_when_provider_unavailable(settings: Settings, tmp_path) -> None:
    settings.mock_fixtures_dir = tmp_path  # empty: provider cannot serve
    with TestClient(create_app(settings, environ={})) as c:
        r = c.get("/internal/health/ready")
    assert r.status_code == 503
    assert r.json() == {"status": "not_ready", "checks": {"auth": "ok", "provider": "fail"}}


def test_correlation_id_is_propagated_and_generated(client: TestClient) -> None:
    assert (
        client.get("/internal/health/live", headers={"X-Correlation-Id": "abc-123"}).headers["x-correlation-id"]
        == "abc-123"
    )
    generated = client.get("/internal/health/live", headers={"X-Correlation-Id": "bad id!"}).headers["x-correlation-id"]
    assert uuid.UUID(generated)


# ------------------------------------------------------------------ startup refusals


@pytest.mark.parametrize("name", ["DATABASE_URL", "SPRING_DATASOURCE_PASSWORD", "PGPASSWORD", "RAZORPAY_KEY_SECRET"])
def test_refuses_business_or_payment_credentials(name: str) -> None:
    with pytest.raises(ForbiddenCredentialsError):
        assert_no_business_credentials({name: "x"})


def test_startup_fails_with_forbidden_env(settings: Settings) -> None:
    with pytest.raises(ForbiddenCredentialsError), TestClient(create_app(settings, environ={"DATABASE_URL": "x"})):
        pass


def test_startup_fails_without_jwks(settings: Settings) -> None:
    settings.auth_jwks_path = None
    with pytest.raises(AuthConfigError), TestClient(create_app(settings, environ={})):
        pass


def test_startup_refuses_private_key_in_jwks(settings: Settings, tmp_path) -> None:
    private_jwk = json.loads(jwt.algorithms.ECAlgorithm.to_jwk(ec.generate_private_key(ec.SECP256R1())))
    private_jwk.update({"kid": "k", "alg": "ES256"})
    path = tmp_path / "jwks.json"
    path.write_text(json.dumps({"keys": [private_jwk]}))
    settings.auth_jwks_path = path
    with pytest.raises(AuthConfigError, match="PRIVATE"), TestClient(create_app(settings, environ={})):
        pass


def test_settings_have_no_database_or_payment_fields() -> None:
    forbidden = ("database", "db_", "jdbc", "postgres", "payment", "razorpay")
    assert not [f for f in Settings.model_fields if any(word in f for word in forbidden)]


# ------------------------------------------------------------------ auth


def test_missing_token_is_401_even_with_invalid_body(client: TestClient) -> None:
    r = client.post(URL, json={"nonsense": True})
    assert r.status_code == 401
    assert r.json()["code"] == "UNAUTHENTICATED"
    assert r.headers["www-authenticate"] == "Bearer"


def test_valid_token_is_accepted(post, base_request) -> None:
    assert post(base_request).status_code == 200


@pytest.mark.parametrize(
    "overrides",
    [
        {"aud": "someone-else"},
        {"iss": "flutter-app"},
        {"exp": 1},  # long expired
        {"jti": None},  # required claim missing
        {"rid": None},
    ],
    ids=["wrong-aud", "wrong-iss", "expired", "no-jti", "no-rid"],
)
def test_bad_claims_rejected(post, make_token, base_request, overrides) -> None:
    token = make_token(base_request["requestId"], **overrides)
    assert post(base_request, token=token).status_code == 401


def test_token_bound_to_request_id(post, make_token, base_request) -> None:
    token = make_token(str(uuid.uuid4()))
    assert post(base_request, token=token).status_code == 401


def test_token_lifetime_capped(post, make_token, base_request) -> None:
    assert post(base_request, token=make_token(base_request["requestId"], ttl=3600)).status_code == 401


def test_replayed_token_rejected(post, make_token, base_request) -> None:
    token = make_token(base_request["requestId"])
    assert post(base_request, token=token).status_code == 200
    assert post(base_request, token=token).status_code == 401


def test_token_signed_by_unknown_key_rejected(post, make_token, base_request) -> None:
    other = ec.generate_private_key(ec.SECP256R1())
    assert post(base_request, token=make_token(base_request["requestId"], key=other)).status_code == 401


def test_unknown_kid_rejected(post, make_token, base_request) -> None:
    assert post(base_request, token=make_token(base_request["requestId"], kid="nope")).status_code == 401


def test_hs256_and_none_algorithms_rejected(post, base_request) -> None:
    claims = {
        "iss": "dispatchpay-backend",
        "aud": "dispatchpay-ai",
        "iat": 0,
        "exp": 9999999999,
        "jti": "x",
        "rid": base_request["requestId"],
    }
    hs = jwt.encode(claims, "a-shared-secret-that-is-long-enough!", algorithm="HS256", headers={"kid": "test-1"})
    none = jwt.encode(claims, None, algorithm="none", headers={"kid": "test-1"})
    assert post(base_request, token=hs).status_code == 401
    assert post(base_request, token=none).status_code == 401


def test_rs256_key_not_in_jwks_rejected(post, make_token, base_request) -> None:
    rsa_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    assert post(base_request, token=make_token(base_request["requestId"], key=rsa_key, alg="RS256")).status_code == 401


# ------------------------------------------------------------------ errors and limits


def test_error_envelope_shape(client: TestClient) -> None:
    r = client.get("/internal/nope", headers={"X-Correlation-Id": "c-1"})
    assert r.status_code == 404
    assert r.json() == {
        "code": "NOT_FOUND",
        "message": "Not found.",
        "correlationId": "c-1",
        "retryable": False,
        "details": [],
    }


def test_body_too_large(client: TestClient, settings: Settings) -> None:
    r = client.post(URL, content=b"x" * (settings.max_body_bytes + 1), headers={"Content-Type": "application/json"})
    assert r.status_code == 413 and r.json()["code"] == "PAYLOAD_TOO_LARGE"


def test_docs_hidden_outside_dev(settings: Settings) -> None:
    settings.env = Environment.STAGING
    with TestClient(create_app(settings, environ={})) as c:
        assert c.get("/internal/docs").status_code == 404
        assert c.get("/internal/openapi.json").status_code == 404
