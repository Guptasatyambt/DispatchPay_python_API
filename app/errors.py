"""Structured errors: every non-2xx response uses the ErrorResponse envelope."""

from __future__ import annotations

import logging

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.contract.v1.errors import ErrorCode, ErrorDetail, ErrorResponse
from app.observability import correlation_id_var, log_fields

log = logging.getLogger(__name__)


class ApiError(Exception):
    def __init__(
        self,
        code: ErrorCode,
        status_code: int,
        message: str,
        *,
        retryable: bool = False,
        details: list[ErrorDetail] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.message = message
        self.retryable = retryable
        self.details = details or []
        self.headers = headers


def unauthenticated() -> ApiError:
    # One generic message for every auth failure: the reason is logged, never returned.
    return ApiError(
        ErrorCode.UNAUTHENTICATED,
        401,
        "Missing or invalid service token.",
        headers={"WWW-Authenticate": "Bearer"},
    )


def error_response(
    code: ErrorCode,
    status_code: int,
    message: str,
    *,
    retryable: bool = False,
    details: list[ErrorDetail] | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    body = ErrorResponse.model_validate(
        {
            "code": code,
            "message": message,
            "correlationId": correlation_id_var.get(),
            "retryable": retryable,
            "details": [d.model_dump() for d in details or []],
        }
    )
    return JSONResponse(status_code=status_code, content=body.model_dump(mode="json"), headers=headers)


_HTTP_CODES = {
    404: (ErrorCode.NOT_FOUND, "Not found."),
    405: (ErrorCode.METHOD_NOT_ALLOWED, "Method not allowed."),
}


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def _api_error(_: Request, exc: ApiError) -> JSONResponse:
        return error_response(
            exc.code, exc.status_code, exc.message, retryable=exc.retryable, details=exc.details, headers=exc.headers
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        # Strip `input`/`ctx`: they could echo transcript text back into logs or responses.
        details = [
            ErrorDetail.model_validate(
                {"loc": [p for p in e.get("loc", ()) if isinstance(p, str | int)], "msg": e["msg"], "type": e["type"]}
            )
            for e in exc.errors()[:50]
        ]
        return error_response(ErrorCode.CONTRACT_VIOLATION, 422, "Request does not match schema v1.", details=details)

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        code, message = _HTTP_CODES.get(exc.status_code, (ErrorCode.INTERNAL_ERROR, "Request failed."))
        return error_response(code, exc.status_code, message)

    @app.exception_handler(Exception)
    async def _unexpected(_: Request, exc: Exception) -> JSONResponse:
        log.error("unhandled_error", exc_info=exc, extra=log_fields(errorType=type(exc).__name__))
        return error_response(ErrorCode.INTERNAL_ERROR, 500, "Internal error.", retryable=True)
