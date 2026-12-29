import uuid
from typing import Any

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request

from app.core.exception.exception_handler import unhandled_exception_handler


class RequestIDMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: Any):
        request_id = str(uuid.uuid4())
        request.state.request_id = request_id

        try:
            response = await call_next(request)
        except Exception as e:  # noqa: BLE001 - Keep failed request data out of ASGI logs.
            response = await unhandled_exception_handler(request, e)

        response.headers["X-Request-ID"] = request_id
        return response
