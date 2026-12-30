"""Search a bound synthetic fixture for relevant, redacted log excerpts."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import TYPE_CHECKING
from unicodedata import normalize

from pydantic import ValidationError

from app.core.redaction import redact_text
from app.investigation.contracts import (
    MAX_EXCERPT_CHARS,
    BoundToolCall,
    LogObservation,
    SearchLogsResult,
)

if TYPE_CHECKING:
    from evaluation.case_contract import CaseTelemetry, ServiceLog


_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_WORD = re.compile(r"[^\W_]+")
_SYMBOL = r"[\w$<>]+(?:\.[\w$<>]+)*"
_STACK_FRAME = re.compile(
    rf"(?:^[ \t]*at[ \t]+(?:async[ \t]+)?"
    r"|\b(?:stack_)?frame[ \t]*[:=][ \t]*"
    r"""|\bFile[ \t]+["'][^"'\r\n]+["'],[ \t]+line[ \t]+[0-9]+,[ \t]+in[ \t]+)"""
    rf"({_SYMBOL})",
    re.IGNORECASE | re.MULTILINE,
)
_QUALIFIED_SYMBOL = re.compile(r"[\w$<>]+(?:\.[\w$<>]+)+")


def _error_pattern(text: str) -> re.Pattern[str] | None:
    name = normalize("NFKC", text).rsplit(".", 1)[-1]
    words = _WORD.findall(_CAMEL_BOUNDARY.sub(" ", name).casefold())
    if not words:
        return None
    # Permit common spellings without splitting larger class names in log text.
    return re.compile(r"\b" + r"[\s_-]*".join(map(re.escape, words)) + r"\b")


def _matches_frame(message: str, frames: set[str]) -> bool:
    if not frames:
        return False
    normalized = normalize("NFKC", message).casefold()
    return not (
        frames.isdisjoint(_STACK_FRAME.findall(normalized))
        and frames.isdisjoint(_QUALIFIED_SYMBOL.findall(normalized))
    )


def search_logs(
    call: BoundToolCall,
    fixtures: Mapping[str, CaseTelemetry],
    *,
    error_type: str | None = None,
    stack_trace: str | None = None,
) -> SearchLogsResult:
    """Rank in-window logs using incident hints supplied by the server."""
    if call.request.tool != "search_logs":
        raise ValueError("Expected a bound search_logs request")
    scope = call.scope
    fixture = fixtures.get(scope.fixture_id)
    if fixture is None:
        return SearchLogsResult(tool="search_logs", status="unavailable")
    if fixture.case_id != scope.fixture_id:
        return SearchLogsResult(tool="search_logs", status="invalid")

    candidates: list[tuple[ServiceLog, str]] = [
        (record, redact_text(record.message))
        for record in fixture.records
        if record.kind == "log"
        and (record.service, record.environment) == (scope.service, scope.environment)
        and call.window_start <= record.timestamp <= scope.incident_at
    ]
    error = _error_pattern(redact_text(error_type or ""))
    frames = set(
        _STACK_FRAME.findall(
            normalize("NFKC", redact_text(stack_trace or "")).casefold()
        )
    )

    # Stable sorting keeps IDs ascending when relevance and timestamps tie.
    candidates.sort(key=lambda candidate: candidate[0].evidence_id)
    candidates.sort(
        key=lambda candidate: (
            bool(error and error.search(normalize("NFKC", candidate[1]).casefold())),
            _matches_frame(candidate[1], frames),
            candidate[0].timestamp,
        ),
        reverse=True,
    )

    unique: dict[tuple[str, str], tuple[ServiceLog, str]] = {}
    for record, message in candidates:
        unique.setdefault((record.source, message), (record, message))
    selected = list(unique.values())[: call.result_limit]
    truncated = len(unique) > len(selected)

    observations = []
    try:
        for record, excerpt in selected:
            if len(excerpt) > MAX_EXCERPT_CHARS:
                truncated = True
                excerpt = excerpt[: MAX_EXCERPT_CHARS - 1] + "…"
            observations.append(
                LogObservation(
                    fixture_id=scope.fixture_id,
                    service=record.service,
                    environment=record.environment,
                    evidence_id=record.evidence_id,
                    timestamp=record.timestamp,
                    source=record.source,
                    excerpt=excerpt,
                )
            )
    except ValidationError:
        return SearchLogsResult(tool="search_logs", status="invalid")

    return SearchLogsResult(
        tool="search_logs",
        status="ok" if observations else "empty",
        observations=tuple(observations),
        truncated=truncated,
    )
