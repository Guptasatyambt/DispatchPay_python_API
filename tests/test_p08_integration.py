"""P08: the conformance kit Spring runs, the mock failure simulation, and the prod mock guard."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Environment, Settings
from app.providers import ProviderConfigError, build_provider
from tests.conftest import TokenFactory

_SPEC = importlib.util.spec_from_file_location(
    "conformance", Path(__file__).resolve().parent.parent / "scripts" / "conformance.py"
)
assert _SPEC and _SPEC.loader
conformance = importlib.util.module_from_spec(_SPEC)
sys.modules["conformance"] = conformance
_SPEC.loader.exec_module(conformance)


def test_service_is_conformant(client: TestClient, make_token: TokenFactory) -> None:
    """Golden transcripts give the same proposal contract; every failure is a classified error."""
    checks = conformance.run_checks(client, lambda rid: make_token(rid))
    failed = [f"{c.name}: {c.detail}" for c in checks if not c.ok]
    assert not failed, failed
    names = {c.name for c in checks}
    assert sum(n.startswith("golden ") for n in names) == len(list(conformance.EXAMPLES_DIR.glob("*.json")))
    assert {f"failure {t}" for t in conformance.SIMULATED_FAILURES} <= names


def test_conformance_detects_a_drifted_proposal(client: TestClient, make_token: TokenFactory) -> None:
    class Drift:
        """Wraps the client and changes one amount, as a broken deployment would."""

        def __getattr__(self, name: str) -> object:
            return getattr(client, name)

        def post(self, url: str, **kw: object) -> object:
            r = client.post(url, **kw)
            if r.status_code == 200 and (r.json().get("fields") or {}).get("amount") == "5000":
                body = r.json() | {"fields": {**r.json()["fields"], "amount": "500"}}
                return type(r)(200, json=body, headers=r.headers)
            return r

    checks = conformance.run_checks(Drift(), lambda rid: make_token(rid), failures=False)  # type: ignore[arg-type]
    failed = [c.name for c in checks if not c.ok]
    assert "golden 01_cash_receipt_hinglish" in failed  # every example with amount 5000 is caught
    assert all(name.startswith("golden ") for name in failed)


def test_mock_is_refused_in_prod(settings: Settings) -> None:
    settings.env = Environment.PROD
    with pytest.raises(ProviderConfigError):
        build_provider(settings)
    settings.env = Environment.STAGING
    build_provider(settings)  # staging may run the mock for Spring integration
