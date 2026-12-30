"""Compare request samples in two windows of a bound synthetic fixture."""

from __future__ import annotations

from collections.abc import Mapping
from math import ceil
from typing import TYPE_CHECKING

from app.investigation.contracts import (
    BoundToolCall,
    InvestigationScope,
    MetricObservation,
    MetricValue,
    MetricWindow,
    ServiceMetricsResult,
    metric_evidence_id,
    metric_window_bounds,
)

if TYPE_CHECKING:
    from evaluation.case_contract import CaseTelemetry, RequestSample


def _summarize_window(
    scope: InvestigationScope, window: MetricWindow, samples: list[RequestSample]
) -> MetricObservation:
    start, end = metric_window_bounds(scope, window)
    request_count = len(samples)
    error_count = sum(sample.is_error for sample in samples)
    durations_ms = sorted(
        sample.latency_ms for sample in samples if sample.latency_ms is not None
    )
    latency_count = len(durations_ms)

    return MetricObservation(
        fixture_id=scope.fixture_id,
        service=scope.service,
        environment=scope.environment,
        evidence_id=metric_evidence_id(scope, window),
        timestamp=end,
        source="synthetic-request-samples",
        value=MetricValue(
            window=window,
            window_start=start,
            request_count=request_count,
            error_count=error_count,
            error_fraction=error_count / request_count if request_count else None,
            latency_sample_count=latency_count,
            p95_latency_ms=durations_ms[ceil(0.95 * latency_count) - 1]
            if latency_count
            else None,
        ),
    )


def get_service_metrics(
    call: BoundToolCall, fixtures: Mapping[str, CaseTelemetry]
) -> ServiceMetricsResult:
    """Compare the previous ten minutes with the five minutes ending at the incident."""
    if call.request.tool != "get_service_metrics":
        raise ValueError("Expected a bound get_service_metrics request")

    scope = call.scope
    fixture = fixtures.get(scope.fixture_id)
    if fixture is None:
        return ServiceMetricsResult(tool="get_service_metrics", status="unavailable")
    if fixture.case_id != scope.fixture_id:
        return ServiceMetricsResult(tool="get_service_metrics", status="invalid")

    recent_start, _ = metric_window_bounds(scope, "recent")
    baseline: list[RequestSample] = []
    recent: list[RequestSample] = []
    for record in fixture.records:
        if (
            record.kind == "request_sample"
            and (record.service, record.environment)
            == (scope.service, scope.environment)
            and call.window_start <= record.timestamp <= scope.incident_at
        ):
            # The split timestamp belongs to the recent window exactly once.
            window_samples = recent if record.timestamp >= recent_start else baseline
            window_samples.append(record)

    if not baseline and not recent:
        return ServiceMetricsResult(tool="get_service_metrics", status="empty")

    observations = (
        _summarize_window(scope, "baseline", baseline),
        _summarize_window(scope, "recent", recent),
    )
    return ServiceMetricsResult(
        tool="get_service_metrics",
        status="ok",
        observations=observations[-call.result_limit :],
        truncated=len(observations) > call.result_limit,
    )
