from datetime import UTC, datetime
from email.utils import formatdate
from typing import cast

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from app.core.exception.base_exception import SentinelException
from app.core.exception.llm_exception import LLMQuotaError
from app.core.logger import logger
from app.core.redaction import redact_text


def _request_id(request: Request) -> str:
    return request.state.request_id


def _error_response(
    request: Request, status: int, code: str, message: str
) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={
            "status": "error",
            "error": {"code": code, "message": message},
            "request_id": _request_id(request),
            "timestamp": datetime.now(UTC).isoformat(),
        },
    )


async def app_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, SentinelException):
        raise exc

    logger.warning(
        "SentinelException | request_id=%s | code=%s",
        _request_id(request),
        exc.code,
    )
    response = _error_response(
        request, exc.status_code, exc.code, redact_text(exc.message)
    )
    if isinstance(exc, LLMQuotaError):
        response.headers["Retry-After"] = formatdate(exc.retry_at, usegmt=True)
    return response


async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    logger.error(
        "UnhandledException | request_id=%s | type=%s",
        _request_id(request),
        type(exc).__name__,
    )
    return _error_response(
        request, 500, "INTERNAL_SERVER_ERROR", "An unexpected error occurred"
    )


async def http_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    http_error = cast(HTTPException, exc)
    logger.warning(
        "HTTPException | request_id=%s | status=%s",
        _request_id(request),
        http_error.status_code,
    )
    response = _error_response(
        request,
        http_error.status_code,
        "HTTP_ERROR",
        redact_text(str(http_error.detail)),
    )
    if http_error.headers:
        response.headers.update(http_error.headers)
    return response


async def validation_exception_handler(
    request: Request, exc: Exception
) -> JSONResponse:
    return _error_response(
        request, 422, "VALIDATION_ERROR", "Invalid request parameters"
    )
