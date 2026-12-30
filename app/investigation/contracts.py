"""Validate model requests and structured tool results against a trusted scope."""

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from re import fullmatch
from typing import Annotated, Generic, Literal, Self, TypeVar

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictBool,
    StringConstraints,
    TypeAdapter,
    model_validator,
)

ToolName = Literal["search_logs", "get_service_metrics", "list_deployments"]
ToolStatus = Literal["ok", "empty", "unavailable", "invalid"]
MetricWindow = Literal["baseline", "recent"]

MAX_EXCERPT_CHARS = 240
LOG_LIMIT = 5
METRIC_LIMIT = 2
DEPLOYMENT_LIMIT = 3
SHORT_LOOKBACK = timedelta(minutes=15)
DEPLOYMENT_LOOKBACK = timedelta(minutes=60)
RECENT_METRICS = timedelta(minutes=5)
_TOOL_LIMITS: dict[ToolName, int] = {
    "search_logs": LOG_LIMIT,
    "get_service_metrics": METRIC_LIMIT,
    "list_deployments": DEPLOYMENT_LIMIT,
}

_IDENTIFIER_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]*$"
_TIMESTAMP_PATTERN = (
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(\.[0-9]{1,6})?(Z|[+-]([01][0-9]|2[0-3]):[0-5][0-9])$"
)
Identifier = Annotated[
    str, StringConstraints(strict=True, max_length=128, pattern=_IDENTIFIER_PATTERN)
]
Excerpt = Annotated[
    str, StringConstraints(strict=True, max_length=MAX_EXCERPT_CHARS, pattern=r"\S")
]
Count = Annotated[int, Field(strict=True, ge=0)]
Fraction = Annotated[float, Field(strict=True, ge=0, le=1, allow_inf_nan=False)]
Milliseconds = Annotated[float, Field(strict=True, ge=0, allow_inf_nan=False)]


def _require_timestamp(value: object) -> datetime | str:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and fullmatch(_TIMESTAMP_PATTERN, value):
        return value
    raise ValueError("Expected an RFC 3339 timestamp with an explicit offset")


def _to_utc(value: datetime) -> datetime:
    try:
        return value.astimezone(UTC)
    except (OverflowError, ValueError) as error:
        raise ValueError("Timestamp cannot be represented in UTC") from error


UTCDateTime = Annotated[
    AwareDatetime,
    BeforeValidator(_require_timestamp),
    AfterValidator(_to_utc),
    Field(json_schema_extra={"pattern": _TIMESTAMP_PATTERN}),
]


class _Contract(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        hide_input_in_errors=True,
        revalidate_instances="always",
    )


class InvestigationScope(_Contract):
    """Server-owned fixture and incident identity. It is never parsed from tool arguments."""

    fixture_id: Identifier
    service: Identifier
    environment: Identifier
    incident_at: UTCDateTime

    @model_validator(mode="after")
    def require_lookback(self) -> Self:
        if self.incident_at < datetime.min.replace(tzinfo=UTC) + DEPLOYMENT_LOOKBACK:
            raise ValueError("Incident time must have a representable lookback")
        return self


class ToolRequest(_Contract):
    """The only fields a model may supply."""

    tool: ToolName
    limit: Annotated[int, Field(strict=True, ge=1, le=LOG_LIMIT)] | None = None

    @model_validator(mode="after")
    def check_limit(self) -> Self:
        if self.limit is not None and self.limit > _TOOL_LIMITS[self.tool]:
            raise ValueError("Result limit exceeds the tool maximum")
        return self


class Observation(_Contract):
    fixture_id: Identifier
    service: Identifier
    environment: Identifier
    evidence_id: Identifier
    timestamp: UTCDateTime
    source: Identifier


class LogObservation(Observation):
    excerpt: Excerpt


class MetricValue(_Contract):
    window: MetricWindow
    window_start: UTCDateTime
    request_count: Count
    error_count: Count
    error_fraction: Fraction | None
    latency_sample_count: Count
    p95_latency_ms: Milliseconds | None

    @model_validator(mode="after")
    def check_sample_counts(self) -> Self:
        if max(self.error_count, self.latency_sample_count) > self.request_count:
            raise ValueError("Metric sample counts exceed the request count")
        if (self.error_fraction is None) != (self.request_count == 0):
            raise ValueError(
                "Error fraction is unknown only when there are no requests"
            )
        if (self.p95_latency_ms is None) != (self.latency_sample_count == 0):
            raise ValueError("Latency percentile requires observed latency samples")
        return self


class MetricObservation(Observation):
    """The observation timestamp is the end of the metric window."""

    value: MetricValue


class DeploymentValue(_Contract):
    version: Excerpt
    state: Identifier
    summary: Excerpt


class DeploymentObservation(Observation):
    value: DeploymentValue


_ObservationT = TypeVar("_ObservationT", bound=Observation)


class _ToolResult(_Contract, Generic[_ObservationT]):
    status: ToolStatus
    observations: tuple[_ObservationT, ...] = ()
    truncated: StrictBool = False

    @model_validator(mode="after")
    def check_evidence(self) -> Self:
        if (self.status == "ok") != bool(self.observations):
            raise ValueError("Only successful results contain observations")
        if self.status != "ok" and self.truncated:
            raise ValueError("A result without observations cannot be truncated")
        if len({item.evidence_id for item in self.observations}) != len(
            self.observations
        ):
            raise ValueError("Duplicate evidence ID")
        return self


class SearchLogsResult(_ToolResult[LogObservation]):
    tool: Literal["search_logs"]
    observations: tuple[LogObservation, ...] = Field(default=(), max_length=LOG_LIMIT)


class ServiceMetricsResult(_ToolResult[MetricObservation]):
    tool: Literal["get_service_metrics"]
    observations: tuple[MetricObservation, ...] = Field(
        default=(), max_length=METRIC_LIMIT
    )


class ListDeploymentsResult(_ToolResult[DeploymentObservation]):
    tool: Literal["list_deployments"]
    observations: tuple[DeploymentObservation, ...] = Field(
        default=(), max_length=DEPLOYMENT_LIMIT
    )


ToolResult = Annotated[
    SearchLogsResult | ServiceMetricsResult | ListDeploymentsResult,
    Field(discriminator="tool"),
]
_RESULT_ADAPTER = TypeAdapter(ToolResult, config=ConfigDict(hide_input_in_errors=True))


def metric_window_bounds(
    scope: InvestigationScope, window: MetricWindow
) -> tuple[datetime, datetime]:
    boundary = scope.incident_at - RECENT_METRICS
    if window == "recent":
        return boundary, scope.incident_at
    return scope.incident_at - SHORT_LOOKBACK, boundary


def metric_evidence_id(scope: InvestigationScope, window: MetricWindow) -> str:
    start, end = metric_window_bounds(scope, window)
    key = (
        scope.fixture_id,
        scope.service,
        scope.environment,
        window,
        start.isoformat(),
        end.isoformat(),
    )
    digest = sha256(json.dumps(key, separators=(",", ":")).encode()).hexdigest()
    return f"metric-{digest[:32]}"


@dataclass(frozen=True)
class BoundToolCall:
    scope: InvestigationScope
    request: ToolRequest

    @property
    def window_start(self) -> datetime:
        lookback = (
            DEPLOYMENT_LOOKBACK
            if self.request.tool == "list_deployments"
            else SHORT_LOOKBACK
        )
        return self.scope.incident_at - lookback

    @property
    def result_limit(self) -> int:
        return self.request.limit or _TOOL_LIMITS[self.request.tool]

    def validate_result(self, payload: object) -> ToolResult:
        result = _RESULT_ADAPTER.validate_python(payload)
        if result.tool != self.request.tool:
            raise ValueError("Result tool does not match the request")
        if len(result.observations) > self.result_limit:
            raise ValueError("Result exceeds the requested limit")

        scope = self.scope
        for item in result.observations:
            if (item.fixture_id, item.service, item.environment) != (
                scope.fixture_id,
                scope.service,
                scope.environment,
            ):
                raise ValueError(
                    "Observation is outside the bound fixture, service or environment"
                )
            if not self.window_start <= item.timestamp <= scope.incident_at:
                raise ValueError("Observation is outside the bound time window")
            if isinstance(item, MetricObservation):
                window = item.value.window
                if (item.value.window_start, item.timestamp) != metric_window_bounds(
                    scope, window
                ):
                    raise ValueError("Metric window does not match the bound window")
                if item.evidence_id != metric_evidence_id(scope, window):
                    raise ValueError(
                        "Metric evidence ID does not match the bound window"
                    )

        return result


def bind_tool_request(scope: InvestigationScope, payload: object) -> BoundToolCall:
    return BoundToolCall(scope=scope, request=ToolRequest.model_validate(payload))
