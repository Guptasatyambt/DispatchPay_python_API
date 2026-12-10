"""Application factory. Run with: ``uvicorn app.main:app``."""

from __future__ import annotations

import logging
import os
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api import extractions, health
from app.config import Settings, assert_no_business_credentials
from app.errors import install_error_handlers
from app.extraction.service import ExtractionService
from app.middleware import RequestContextMiddleware
from app.observability import configure_logging, log_fields
from app.providers import build_provider, close_provider
from app.security import TokenVerifier

log = logging.getLogger("dispatchpay_ai")


def create_app(settings: Settings | None = None, environ: Mapping[str, str] | None = None) -> FastAPI:
    settings = settings or Settings()
    environ = os.environ if environ is None else environ

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        configure_logging(settings.log_level)
        # Misconfiguration stops startup instead of serving a half-working service.
        assert_no_business_credentials(environ)
        app.state.verifier = TokenVerifier(settings)
        app.state.provider = build_provider(settings)
        app.state.extraction_service = ExtractionService(app.state.provider, settings)
        log.info(
            "startup",
            extra=log_fields(
                env=settings.env, provider=settings.llm_provider, signingKeys=app.state.verifier.key_count
            ),
        )
        try:
            yield
        finally:
            await close_provider(app.state.provider)

    app = FastAPI(
        title="DispatchPay AI extraction service",
        version="1.0.0",
        summary="Private, stateless transcript-to-proposal extraction. Called only by the Spring backend.",
        lifespan=lifespan,
        docs_url="/internal/docs" if settings.docs_enabled else None,
        redoc_url=None,
        openapi_url="/internal/openapi.json" if settings.docs_enabled else None,
    )
    app.state.settings = settings
    install_error_handlers(app)
    app.add_middleware(RequestContextMiddleware, max_body_bytes=settings.max_body_bytes)
    app.include_router(health.router)
    app.include_router(extractions.router)
    return app


app = create_app()
