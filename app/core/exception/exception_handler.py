import traceback
from datetime import UTC, datetime
from email.utils import formatdate
from typing import Any, Dict, cast

from fastapi import Request
from fastapi.exceptions import HTTPException as FastAPIHTTPException
from fastapi.responses import JSONResponse

from app.core.exception.base_exception import SentinelException
from app.core.exception.llm_exception import LLMQuotaError
from app.core.logger import logger
from app.core.settings import settings


def _now():
    return datetime.now(UTC).isoformat()


def _request_id(request: Request) -> str:
    return getattr(request.state, "request_id", "unknown")


def _with_request_id_header(response: JSONResponse, request: Request) -> JSONResponse:
    response.headers["X-Request-ID"] = _request_id(request)
    return response


def _error_body(
    code: str, message: str, request: Request, details: str | None = None
) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        "status": "error",
        "error": {"code": code, "message": message},
        "request_id": _request_id(request),
        "timestamp": _now(),
    }
    if settings.log_level == "DEBUG":
        body["error"]["details"] = details
    return body


async def app_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, SentinelException):
        raise exc

    logger.warning(
        "SentinelException | request_id=%s | code=%s | path=%s",
        _request_id(request),
        exc.code,
        request.url.path,
    )
    response = JSONResponse(
        status_code=exc.status_code,
        content=_error_body(exc.code, exc.message, request, exc.details),
    )
    if isinstance(exc, LLMQuotaError):
        response.headers["Retry-After"] = formatdate(exc.retry_at, usegmt=True)
    return _with_request_id_header(response, request)


async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    logger.critical(
        f"UnhandledException | request_id={_request_id(request)} | "
        f"path={request.url.path} | error={exc!s}\n{traceback.format_exc()}"
    )
    response = JSONResponse(
        status_code=500,
        content=_error_body(
            "INTERNAL_SERVER_ERROR", "An unexpected error occurred", request
        ),
    )
    return _with_request_id_header(response, request)


async def http_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    exc = cast(FastAPIHTTPException, exc)
    logger.warning(
        f"HTTPException | request_id={_request_id(request)} | "
        f"status={exc.status_code} | detail={exc.detail} | path={request.url.path}"
    )
    response = JSONResponse(
        status_code=exc.status_code,
        content=_error_body("HTTP_ERROR", str(exc.detail), request),
    )
    return _with_request_id_header(response, request)
