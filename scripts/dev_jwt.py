"""Dev helper that plays Spring's role for service auth, until Spring exists.

    python scripts/dev_jwt.py keygen                 # writes .dev-keys/private.pem + jwks.json
    python scripts/dev_jwt.py sign --rid <requestId>  # prints a token for that request

Never use these keys outside local development. In staging/prod, Spring owns the private
key (secret store) and this service receives only the public JWKS.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import uuid
from pathlib import Path

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

DEFAULT_DIR = Path(".dev-keys")


def keygen(directory: Path, kid: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    private_key = ec.generate_private_key(ec.SECP256R1())
    (directory / "private.pem").write_bytes(
        private_key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    public_jwk = json.loads(jwt.algorithms.ECAlgorithm.to_jwk(private_key.public_key()))
    public_jwk.update({"kid": kid, "alg": "ES256", "use": "sig"})
    (directory / "jwks.json").write_text(json.dumps({"keys": [public_jwk]}, indent=2), encoding="utf-8")
    print(f"Wrote {directory / 'private.pem'} and {directory / 'jwks.json'} (kid={kid})")
    print(f"Set DPAI_AUTH_JWKS_PATH={directory / 'jwks.json'}")


def sign(directory: Path, kid: str, rid: str, ttl: int, issuer: str, audience: str) -> str:
    private_key = (directory / "private.pem").read_bytes()
    now = int(time.time())
    claims = {"iss": issuer, "aud": audience, "iat": now, "exp": now + ttl, "jti": str(uuid.uuid4()), "rid": rid}
    return jwt.encode(claims, private_key, algorithm="ES256", headers={"kid": kid})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dir", type=Path, default=DEFAULT_DIR)
    parser.add_argument("--kid", default="dev-1")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("keygen")
    s = sub.add_parser("sign")
    s.add_argument("--rid", required=True, help="requestId of the body this token is for")
    s.add_argument("--ttl", type=int, default=120)
    s.add_argument("--issuer", default="dispatchpay-backend")
    s.add_argument("--audience", default="dispatchpay-ai")
    args = parser.parse_args(argv)

    if args.command == "keygen":
        keygen(args.dir, args.kid)
    else:
        print(sign(args.dir, args.kid, args.rid, args.ttl, args.issuer, args.audience))
    return 0


if __name__ == "__main__":
    sys.exit(main())
