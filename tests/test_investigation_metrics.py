import asyncio
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from app.investigation.contracts import (
    InvestigationScope,
    bind_tool_request,
    metric_evidence_id,
)
from evaluation.case_contract import CaseTelemetry, RequestSample, ServiceLog
from mcp_servers.investigation.metrics import get_service_metrics


@pytest.fixture
def call():
    scope = InvestigationScope(
        fixture_id="case-metrics",
        service="checkout",
        environment="test-us",
        incident_at=datetime(2026, 12, 1, 12, tzinfo=UTC),
    )
    return bind_tool_request(scope, {"tool": "get_service_metrics"})


@pytest.fixture
def make_sample(call):
    def create(evidence_id, minutes, *, latency_ms=None, is_error=False, **overrides):
        return RequestSample.model_validate(
            {
                "kind": "request_sample",
                "evidence_id": evidence_id,
                "service": call.scope.service,
                "environment": call.scope.environment,
                "timestamp": call.scope.incident_at - timedelta(minutes=minutes),
                "source": "request-observer",
                "latency_ms": latency_ms,
                "is_error": is_error,
            }
            | overrides
        )

    return create


def make_fixture(call, *records):
    fixture_id = call.scope.fixture_id
    return {fixture_id: CaseTelemetry(case_id=fixture_id, records=records)}


def test_traffic_spike_counts_requests_and_uses_raw_nearest_rank(call, make_sample):
    records = [
        make_sample("baseline-error", 13, latency_ms=10, is_error=True),
        make_sample("baseline-success", 7, latency_ms=40),
        make_sample("recent-without-latency", 2, is_error=True),
    ]
    # One request in the busier window's first minute and 19 in its last.
    # Sorted observed durations have 420 ms at rank 19 and 900 ms at rank 20.
    records.extend(
        make_sample(f"recent-{index}", 5 if index == 0 else 1, latency_ms=duration)
        for index, duration in enumerate([900, 420, *range(100, 118)])
    )

    result = get_service_metrics(call, make_fixture(call, *records))
    assert result.status == "ok"
    assert result.truncated is False
    baseline, recent = result.observations
    assert baseline.value.model_dump() == {
        "window": "baseline",
        "window_start": call.scope.incident_at - timedelta(minutes=15),
        "request_count": 2,
        "error_count": 1,
        "error_fraction": 0.5,
        "latency_sample_count": 2,
        "p95_latency_ms": 40.0,
    }
    assert recent.value.model_dump() == {
        "window": "recent",
        "window_start": call.scope.incident_at - timedelta(minutes=5),
        "request_count": 21,
        "error_count": 1,
        "error_fraction": 1 / 21,
        "latency_sample_count": 20,
        "p95_latency_ms": 420.0,
    }
    assert baseline.timestamp == recent.value.window_start
    assert recent.timestamp == call.scope.incident_at
    assert baseline.evidence_id == metric_evidence_id(call.scope, "baseline")
    assert recent.evidence_id == metric_evidence_id(call.scope, "recent")
    assert baseline.evidence_id != recent.evidence_id
    assert baseline.source == recent.source == "synthetic-request-samples"
    assert call.validate_result(result.model_dump(mode="json")) == result
    replay = get_service_metrics(call, make_fixture(call, *reversed(records)))
    assert replay.model_dump_json() == result.model_dump_json()


def test_filters_late_samples_and_assigns_the_shared_boundary_once(call, make_sample):
    records = [
        make_sample("before", 15.000001, latency_ms=900, is_error=True),
        make_sample("start", 15, latency_ms=10),
        make_sample("just-before-split", 5.000001, latency_ms=12),
        make_sample("split", 5, latency_ms=40, is_error=True),
        make_sample("end", 0, latency_ms=50),
        make_sample("late", -0.000001, latency_ms=900, is_error=True),
        make_sample("wrong-service", 1, service="billing", is_error=True),
        make_sample("wrong-environment", 1, environment="other", is_error=True),
        ServiceLog(
            kind="log",
            evidence_id="unrelated-kind",
            timestamp=call.scope.incident_at,
            service=call.scope.service,
            environment=call.scope.environment,
            source="log-observer",
            level="warning",
            message="Synthetic warning",
        ),
    ]
    neighbor = CaseTelemetry(
        case_id="case-neighbor",
        records=(make_sample("wrong-fixture", 1, is_error=True),),
    )
    baseline, recent = get_service_metrics(
        call, make_fixture(call, *records) | {neighbor.case_id: neighbor}
    ).observations
    assert baseline.value.request_count == recent.value.request_count == 2
    assert baseline.value.error_count == 0
    assert baseline.value.error_fraction == 0.0
    assert baseline.value.p95_latency_ms == 12.0
    assert recent.value.error_count == 1
    assert recent.value.p95_latency_ms == 50.0


@pytest.mark.parametrize("sample_minutes,empty_index", [(2, 0), (8, 1)])
def test_zero_traffic_and_missing_latency_remain_unknown(
    call, make_sample, sample_minutes, empty_index
):
    result = get_service_metrics(
        call, make_fixture(call, make_sample("no-latency", sample_minutes))
    )
    assert result.status == "ok"
    no_traffic = result.observations[empty_index].value
    assert no_traffic.request_count == no_traffic.error_count == 0
    assert no_traffic.error_fraction is None
    assert no_traffic.latency_sample_count == 0
    assert no_traffic.p95_latency_ms is None
    no_latency = result.observations[1 - empty_index].value
    assert no_latency.request_count == 1
    assert no_latency.error_fraction == 0.0
    assert no_latency.latency_sample_count == 0
    assert no_latency.p95_latency_ms is None


def test_zero_millisecond_sample_is_observed(call, make_sample):
    result = get_service_metrics(
        call, make_fixture(call, make_sample("fast", 0, latency_ms=0))
    )
    recent = result.observations[1].value
    assert recent.latency_sample_count == 1
    assert recent.p95_latency_ms == 0.0


def test_empty_missing_and_mismatched_fixtures_are_distinct(call, make_sample):
    empty = get_service_metrics(call, make_fixture(call, make_sample("late", -1)))
    unavailable = get_service_metrics(call, {})
    invalid = get_service_metrics(
        call, {call.scope.fixture_id: CaseTelemetry(case_id="case-other", records=())}
    )
    assert [result.status for result in (empty, unavailable, invalid)] == [
        "empty",
        "unavailable",
        "invalid",
    ]
    assert all(not result.observations for result in (empty, unavailable, invalid))


def test_limit_one_returns_recent_with_stable_evidence_and_truncation(
    call, make_sample
):
    limited = bind_tool_request(call.scope, {"tool": "get_service_metrics", "limit": 1})
    fixtures = make_fixture(
        call, make_sample("older", 10), make_sample("newer", 0, latency_ms=20)
    )
    full = get_service_metrics(call, fixtures)
    result = get_service_metrics(limited, fixtures)
    assert result.observations == (full.observations[1],)
    assert result.truncated is True
    assert limited.validate_result(result.model_dump(mode="json")) == result


def test_rejects_wrong_tool_before_accessing_fixture(call):
    wrong = bind_tool_request(call.scope, {"tool": "search_logs"})
    with pytest.raises(ValueError, match="bound get_service_metrics"):
        get_service_metrics(wrong, {})


async def test_metrics_result_round_trips_over_real_stdio(call, make_sample, tmp_path):
    fixture = make_fixture(call, make_sample("recent", 0, latency_ms=25))
    code = """
import sys
from mcp.server.fastmcp import FastMCP
from app.investigation.contracts import InvestigationScope, ServiceMetricsResult, bind_tool_request
from evaluation.case_contract import CaseTelemetry
from mcp_servers.investigation.metrics import get_service_metrics

server = FastMCP("synthetic-metric-probe")
scope = InvestigationScope.model_validate_json(sys.argv[1])
fixture = CaseTelemetry.model_validate_json(sys.argv[2])

@server.tool()
def fixture_probe(arguments: dict) -> ServiceMetricsResult:
    return get_service_metrics(bind_tool_request(scope, arguments), {fixture.case_id: fixture})

server.run(transport="stdio")
"""
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            "-c",
            code,
            call.scope.model_dump_json(),
            fixture[call.scope.fixture_id].model_dump_json(),
        ],
        cwd=tmp_path,
        env={"PYTHONPATH": str(Path(__file__).resolve().parents[1])},
    )
    async with asyncio.timeout(10):
        async with (
            stdio_client(params) as (read, write),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            response = await session.call_tool(
                "fixture_probe", {"arguments": {"tool": "get_service_metrics"}}
            )

    assert not response.isError
    assert call.validate_result(response.structuredContent) == get_service_metrics(
        call, fixture
    )
