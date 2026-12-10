"""Pure-ASGI middleware: correlation ID, body-size limit and access log."""

from __future__ import annotations

import logging
import re
import time
import uuid

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.contract.v1.errors import ErrorCode
from app.errors import error_response
from app.observability import correlation_id_var, log_fields

log = logging.getLogger("dispatchpay_ai.access")

CORRELATION_HEADER = "x-correlation-id"
_VALID_CORRELATION = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")


class RequestContextMiddleware:
    def __init__(self, app: ASGIApp, max_body_bytes: int) -> None:
        self.app = app
        self.max_body_bytes = max_body_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        incoming = headers.get(CORRELATION_HEADER, "")
        correlation_id = incoming if _VALID_CORRELATION.match(incoming) else str(uuid.uuid4())
        token = correlation_id_var.set(correlation_id)
        started = time.perf_counter()
        status = {"code": 500}

        async def send_with_header(message: Message) -> None:
            if message["type"] == "http.response.start":
                status["code"] = message["status"]
                message.setdefault("headers", [])
                message["headers"] = [
                    *message["headers"],
                    (CORRELATION_HEADER.encode(), correlation_id.encode()),
                ]
            await send(message)

        try:
            rejection = self._check_body_size(scope["method"], headers)
            if rejection is not None:
                await rejection(scope, receive, send_with_header)
            else:
                await self.app(scope, receive, send_with_header)
        finally:
            log.info(
                "request",
                extra=log_fields(
                    method=scope["method"],
                    path=scope["path"],
                    status=status["code"],
                    durationMs=round((time.perf_counter() - started) * 1000, 1),
                ),
            )
            correlation_id_var.reset(token)

    def _check_body_size(self, method: str, headers: dict[str, str]):  # noqa: ANN202
        if method not in {"POST", "PUT", "PATCH"}:
            return None
        length = headers.get("content-length")
        if length is None or not length.isdigit():
            # Spring always sends Content-Length; chunked bodies are refused to keep the limit exact.
            return error_response(ErrorCode.LENGTH_REQUIRED, 411, "Content-Length header is required.")
        if int(length) > self.max_body_bytes:
            return error_response(ErrorCode.PAYLOAD_TOO_LARGE, 413, "Request body is too large.")
        return None
