"""Service settings, read from environment variables prefixed with ``DPAI_`` (or a .env file)."""

from __future__ import annotations

import re
from collections.abc import Mapping
from enum import StrEnum
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parent.parent


class Environment(StrEnum):
    DEV = "dev"
    STAGING = "staging"
    PROD = "prod"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="DPAI_", env_file=".env", extra="ignore")

    env: Environment = Environment.DEV
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    # --- service-to-service auth (Spring signs, we verify with public keys only)
    auth_jwks_path: Path | None = Field(default=None, description="JWKS file with Spring's public signing keys.")
    auth_issuer: str = "dispatchpay-backend"
    auth_audience: str = "dispatchpay-ai"
    auth_algorithms: list[Literal["ES256", "RS256"]] = ["ES256"]
    auth_max_token_lifetime_s: int = Field(default=300, ge=10, le=3600)
    auth_leeway_s: int = Field(default=30, ge=0, le=120)

    # --- request limits
    max_body_bytes: int = Field(default=512 * 1024, ge=1024)

    # --- extraction provider
    llm_provider: Literal["mock", "gemini"] = "mock"
    prompt_version: str = "v1.4"
    mock_fixtures_dir: Path = REPO_ROOT / "contract" / "fixtures" / "v1"

    # --- Gemini (P03)
    gemini_api_key: SecretStr | None = None
    gemini_model: str | None = Field(default=None, description="e.g. gemini-3.5-flash-lite")
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta"
    gemini_thinking_level: Literal["minimal", "low", "medium", "high"] | None = Field(
        default="medium",
        description="Sent as generationConfig.thinkingConfig.thinkingLevel; omitted when unset. P05 dev eval: "
        "'medium' fixed word-order cases the model default got wrong, at similar latency.",
    )
    gemini_max_output_tokens: int = Field(default=2048, ge=256, le=65536)
    # Timeouts: Python must give up before Spring's HTTP read timeout (25 s).
    # Measured free-tier latency for gemini-3.5-flash-lite: ~2-15 s per call (2026-12-10).
    gemini_attempt_timeout_s: float = Field(default=12.0, gt=0, le=60)
    gemini_total_budget_s: float = Field(default=20.0, gt=0, le=60)
    gemini_max_retries: int = Field(default=1, ge=0, le=3)
    # Optional, for cost telemetry in logs (USD per 1M tokens). Output price applies to thinking tokens too.
    gemini_price_input_per_mtok: float | None = Field(default=None, ge=0)
    gemini_price_output_per_mtok: float | None = Field(default=None, ge=0)

    @property
    def docs_enabled(self) -> bool:
        return self.env is Environment.DEV


# This service must never hold business-database or payment credentials (PRD P01 gate).
_FORBIDDEN_ENV = re.compile(
    r"^(DATABASE_URL|DB_(URL|HOST|USER|PASSWORD)|POSTGRES_.*|PG(HOST|USER|PASSWORD|DATABASE)|"
    r"SPRING_DATASOURCE_.*|JDBC_.*|.*(RAZORPAY|CASHFREE|PAYU|PAYTM|PHONEPE|STRIPE).*)$",
    re.IGNORECASE,
)


class ForbiddenCredentialsError(RuntimeError):
    pass


def assert_no_business_credentials(environ: Mapping[str, str]) -> None:
    found = sorted(name for name in environ if _FORBIDDEN_ENV.match(name))
    if found:
        raise ForbiddenCredentialsError(
            "Refusing to start: business database / payment credentials must not be present: " + ", ".join(found)
        )
