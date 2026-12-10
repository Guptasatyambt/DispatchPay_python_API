"""Service-to-service JWT verification.

Spring signs a short-lived token per extraction call with its PRIVATE key; this service
holds only the PUBLIC keys (JWKS file), so it can verify tokens but never mint them.

Required token shape:
    header: {"alg": "ES256", "kid": "<key id in JWKS>", "typ": "JWT"}
    claims: iss, aud, iat, exp (exp - iat <= max lifetime), jti (unique), rid (= body requestId)
"""

from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path

import jwt
from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.config import Settings
from app.errors import unauthenticated
from app.observability import log_fields

log = logging.getLogger(__name__)

REQUIRED_CLAIMS = ["iss", "aud", "iat", "exp", "jti", "rid"]


class AuthConfigError(RuntimeError):
    pass


class ReplayCache:
    """Remembers token IDs until they expire. Per instance: with several replicas a token could
    be replayed once per replica, which is acceptable because tokens are short-lived and bound
    to one requestId."""

    def __init__(self, max_entries: int = 100_000) -> None:
        self._seen: dict[str, float] = {}
        self._lock = threading.Lock()
        self._max = max_entries

    def check_and_add(self, jti: str, expires_at: float) -> bool:
        now = time.time()
        with self._lock:
            if len(self._seen) >= self._max:
                self._seen = {k: v for k, v in self._seen.items() if v > now}
                if len(self._seen) >= self._max:
                    return False  # fail closed rather than forget tokens
            if jti in self._seen and self._seen[jti] > now:
                return False
            self._seen[jti] = expires_at
            return True


class TokenVerifier:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._keys = _load_jwks(settings.auth_jwks_path, set(settings.auth_algorithms))
        self._replay = ReplayCache()

    @property
    def key_count(self) -> int:
        return len(self._keys)

    def verify(self, token: str) -> dict:
        s = self._settings
        try:
            header = jwt.get_unverified_header(token)
            alg, kid = header.get("alg"), header.get("kid")
            if alg not in s.auth_algorithms:
                raise jwt.InvalidAlgorithmError(f"algorithm {alg!r} not allowed")
            key = self._keys.get(kid) if isinstance(kid, str) else None
            if key is None:
                raise jwt.InvalidKeyError("unknown kid")
            if key.algorithm_name != alg:
                raise jwt.InvalidAlgorithmError("alg does not match key")
            claims = jwt.decode(
                token,
                key=key.key,
                algorithms=[alg],
                audience=s.auth_audience,
                issuer=s.auth_issuer,
                leeway=s.auth_leeway_s,
                options={"require": REQUIRED_CLAIMS},
            )
        except jwt.PyJWTError as exc:
            log.warning("auth_rejected", extra=log_fields(reason=type(exc).__name__))
            raise unauthenticated() from None

        iat, exp, jti = claims["iat"], claims["exp"], claims["jti"]
        if not isinstance(jti, str) or not jti or not isinstance(claims["rid"], str):
            reason = "bad_claim_type"
        elif exp - iat > s.auth_max_token_lifetime_s:
            reason = "lifetime_too_long"
        elif iat > time.time() + s.auth_leeway_s:
            reason = "issued_in_future"
        elif not self._replay.check_and_add(jti, exp + s.auth_leeway_s):
            reason = "replayed_jti"
        else:
            return claims
        log.warning("auth_rejected", extra=log_fields(reason=reason))
        raise unauthenticated()


def _load_jwks(path: Path | None, allowed_algorithms: set[str]) -> dict[str, jwt.PyJWK]:
    if path is None:
        raise AuthConfigError("DPAI_AUTH_JWKS_PATH is not set")
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        jwk_set = jwt.PyJWKSet.from_dict(data)
    except (OSError, ValueError, jwt.PyJWTError) as exc:
        raise AuthConfigError(f"cannot load JWKS from {path}: {exc}") from exc

    keys: dict[str, jwt.PyJWK] = {}
    for key in jwk_set.keys:
        if not key.key_id:
            raise AuthConfigError("every JWKS key needs a kid")
        if key.algorithm_name not in allowed_algorithms:
            raise AuthConfigError(f"key {key.key_id} uses algorithm {key.algorithm_name}, not allowed")
        if getattr(key.key, "private_numbers", None) is not None:
            raise AuthConfigError(f"key {key.key_id} is a PRIVATE key; this service must hold public keys only")
        keys[key.key_id] = key
    if not keys:
        raise AuthConfigError("JWKS has no keys")
    return keys


_bearer = HTTPBearer(auto_error=False)


def require_service_token(
    request: Request, credentials: HTTPAuthorizationCredentials | None = Depends(_bearer)
) -> dict:
    """FastAPI dependency. Runs before the body is validated, so bad callers always get 401."""
    if credentials is None or credentials.scheme.lower() != "bearer":
        log.warning("auth_rejected", extra=log_fields(reason="missing_bearer"))
        raise unauthenticated()
    verifier: TokenVerifier = request.app.state.verifier
    return verifier.verify(credentials.credentials)
