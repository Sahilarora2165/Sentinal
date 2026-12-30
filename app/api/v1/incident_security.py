from collections import deque
from math import ceil
from re import fullmatch
from secrets import compare_digest
from time import monotonic
from typing import Annotated, Literal

from fastapi import Depends, Header, HTTPException, Request
from fastapi.security import APIKeyHeader
from pydantic import ValidationError
from starlette.requests import ClientDisconnect

from app.core.redaction import redact_text
from app.core.settings import settings
from app.schemas import IncidentCreate

MAX_BODY_BYTES = 64 * 1024
REQUESTS_PER_MINUTE = 30
WINDOW_SECONDS = 60
Role = Literal["submitter", "reviewer"]
api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


class IncidentRateLimit:
    def __init__(self) -> None:
        self.requests: dict[Role, deque[float]] = {
            "submitter": deque(),
            "reviewer": deque(),
        }

    def check(self, role: Role) -> None:
        now = monotonic()
        requests = self.requests[role]
        while requests and requests[0] <= now - WINDOW_SECONDS:
            requests.popleft()
        if len(requests) >= REQUESTS_PER_MINUTE:
            raise HTTPException(
                429,
                "Incident API request limit exceeded",
                headers={"Retry-After": str(ceil(requests[0] + WINDOW_SECONDS - now))},
            )
        requests.append(now)


def _require_role(request: Request, key: str | None, role: Role) -> None:
    keys: dict[Role, str] = {
        "submitter": settings.sentinel_submitter_key,
        "reviewer": settings.sentinel_reviewer_key,
    }
    if keys["submitter"] == keys["reviewer"] or any(
        not value or any(not "!" <= char <= "~" for char in value)
        for value in keys.values()
    ):
        raise HTTPException(503, "Incident API keys are not configured")
    if key and len(request.headers.getlist("X-API-Key")) == 1:
        submitted = key.encode()
        if compare_digest(submitted, keys[role].encode()):
            # One async event loop updates the two buckets without awaiting.
            limiter = getattr(request.app.state, "incident_rate_limit", None)
            if limiter is None:
                limiter = request.app.state.incident_rate_limit = IncidentRateLimit()
            limiter.check(role)
            return
        if any(compare_digest(submitted, value.encode()) for value in keys.values()):
            raise HTTPException(403, "The API key does not have the required role")
    raise HTTPException(
        401, "A valid API key is required", headers={"WWW-Authenticate": "APIKey"}
    )


async def require_submitter(
    request: Request, key: str | None = Depends(api_key_header)
) -> None:
    _require_role(request, key, "submitter")


async def require_reviewer(
    request: Request, key: str | None = Depends(api_key_header)
) -> None:
    _require_role(request, key, "reviewer")


async def _read_body(request: Request) -> bytearray:
    length = request.headers.get("content-length")
    if length is not None:
        try:
            declared_length = int(length)
        except ValueError:
            raise HTTPException(400, "Invalid Content-Length") from None
        if declared_length < 0:
            raise HTTPException(400, "Invalid Content-Length")
        if declared_length > MAX_BODY_BYTES:
            raise HTTPException(413, "Incident request exceeds 64 KiB")

    body = bytearray()
    try:
        async for chunk in request.stream():
            if len(body) + len(chunk) > MAX_BODY_BYTES:
                raise HTTPException(413, "Incident request exceeds 64 KiB")
            body.extend(chunk)
    except ClientDisconnect:
        raise HTTPException(400, "Incident request body was interrupted") from None
    return body


async def read_incident(
    request: Request, _: None = Depends(require_submitter)
) -> IncidentCreate:
    body = await _read_body(request)
    content_type = (
        request.headers.get("content-type", "").partition(";")[0].strip().lower()
    )
    if content_type and not (
        content_type == "application/json"
        or (content_type.startswith("application/") and content_type.endswith("+json"))
    ):
        raise HTTPException(415, "Incident request must be JSON")
    try:
        return IncidentCreate.model_validate_json(body)
    except ValidationError:
        raise HTTPException(
            422, "Expected a nonblank raw_payload and a valid source label"
        ) from None


async def read_delivery_key(
    request: Request,
    key: Annotated[
        str | None,
        Header(
            alias="Idempotency-Key",
            description="Opaque delivery ID for retrying an incident submission.",
        ),
    ] = None,
) -> str | None:
    if key is not None and (
        len(request.headers.getlist("Idempotency-Key")) != 1
        or not fullmatch(r"[A-Za-z0-9._~-]{1,128}", key)
        or redact_text(key) != key
    ):
        raise HTTPException(422, "Invalid Idempotency-Key")
    return key


async def authorize_processing(
    request: Request, _: None = Depends(require_reviewer)
) -> None:
    await _read_body(request)
