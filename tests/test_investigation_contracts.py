import asyncio
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from pydantic import ValidationError

from app.investigation.contracts import (
    InvestigationScope,
    ListDeploymentsResult,
    SearchLogsResult,
    ServiceMetricsResult,
    bind_tool_request,
    metric_evidence_id,
    metric_window_bounds,
)


@pytest.fixture
def scope():
    return InvestigationScope(
        fixture_id="fixture-a",
        service="checkout",
        environment="test-us",
        incident_at=datetime(2026, 12, 1, 12, tzinfo=UTC),
    )


def test_model_cannot_supply_a_fixture_override(scope):
    with pytest.raises(ValidationError, match="extra_forbidden"):
        bind_tool_request(scope, {"tool": "search_logs", "fixture_id": "fixture-b"})


def test_bound_call_has_fixed_window_and_limit(scope):
    call = bind_tool_request(scope, {"tool": "search_logs"})
    assert call.window_start == scope.incident_at - timedelta(minutes=15)
    assert call.result_limit == 5


@pytest.fixture
def observation(scope):
    return {
        "fixture_id": scope.fixture_id,
        "service": scope.service,
        "environment": scope.environment,
        "evidence_id": "fixture-a-log-1",
        "timestamp": "2026-12-01T11:55:00Z",
        "source": "service-observer",
        "excerpt": "Synthetic connection pool warning",
    }


@pytest.mark.parametrize(
    ("tool", "minutes", "limit"),
    [
        ("search_logs", 15, 5),
        ("get_service_metrics", 15, 2),
        ("list_deployments", 60, 3),
    ],
)
def test_tool_specific_limits_and_fixed_lookbacks(scope, tool, minutes, limit):
    call = bind_tool_request(scope, {"tool": tool, "limit": limit})
    assert call.window_start == scope.incident_at - timedelta(minutes=minutes)
    assert call.result_limit == limit
    with pytest.raises(ValidationError):
        bind_tool_request(scope, {"tool": tool, "limit": limit + 1})


@pytest.mark.parametrize(
    "payload",
    [
        {"tool": "create_github_issue"},
        {"tool": "../search_logs"},
        {"tool": "search_logs", "path": "../test/telemetry.json"},
        {"tool": "search_logs", "url": "https://example.test/telemetry"},
        {"tool": "search_logs", "query": "select all"},
        {"tool": "search_logs", "lookback_minutes": 60},
        {"tool": "search_logs", "window_start": "2026-12-01T00:00:00Z"},
        {"tool": "search_logs", "service": "neighbor"},
        {"tool": "search_logs", "environment": "test-eu"},
        {"tool": "search_logs", "incident_at": "2026-12-01T12:30:00Z"},
        {"tool": "search_logs", "scope": {"fixture_id": "fixture-b"}},
        {"tool": "search_logs", "limit": 0},
        {"tool": "search_logs", "limit": True},
        {"tool": "search_logs", "limit": "2"},
        {"tool": "search_logs", "limit": 1.5},
    ],
)
def test_rejects_untrusted_tool_arguments(scope, payload):
    with pytest.raises(ValidationError):
        bind_tool_request(scope, payload)


@pytest.mark.parametrize("fixture_id", ["../fixture", "/tmp/fixture", "file://fixture"])
def test_scope_uses_symbolic_fixture_ids(scope, fixture_id):
    with pytest.raises(ValidationError):
        InvestigationScope.model_validate(
            scope.model_dump() | {"fixture_id": fixture_id}
        )


@pytest.mark.parametrize(
    ("patch", "message"),
    [
        ({"service": "neighbor"}, "outside the bound fixture, service or environment"),
        (
            {"environment": "test-eu"},
            "outside the bound fixture, service or environment",
        ),
        (
            {"fixture_id": "fixture-b"},
            "outside the bound fixture, service or environment",
        ),
        ({"timestamp": "2026-12-01T12:00:00.000001Z"}, "outside the bound time window"),
        ({"timestamp": "2026-12-01T11:44:59Z"}, "outside the bound time window"),
        ({"timestamp": "2026-12-01T11:55:00"}, "explicit offset"),
        ({"timestamp": "2026-02-30T12:00:00Z"}, "datetime_from_date_parsing"),
        ({"timestamp": "2026-12-01T12:00:00.0000001Z"}, "explicit offset"),
        ({"timestamp": 1796126100}, "explicit offset"),
        ({"excerpt": " " * 4}, "pattern"),
        ({"excerpt": "x" * 241}, "at most 240"),
        ({"diagnosis": "synthetic failure"}, "extra_forbidden"),
        ({"source": "../fixture"}, "pattern"),
    ],
)
def test_rejects_out_of_scope_or_malformed_observations(
    scope, observation, patch, message
):
    call = bind_tool_request(scope, {"tool": "search_logs"})
    with pytest.raises(ValueError, match=message):
        call.validate_result(
            {
                "tool": "search_logs",
                "status": "ok",
                "observations": [observation | patch],
            }
        )


def test_log_replay_preserves_source_ids_and_inclusive_boundaries(scope, observation):
    call = bind_tool_request(scope, {"tool": "search_logs"})
    result = call.validate_result(
        {
            "tool": "search_logs",
            "status": "ok",
            "observations": [
                observation | {"timestamp": "2026-12-01T12:45:00+01:00"},
                observation
                | {
                    "timestamp": scope.incident_at,
                    "evidence_id": "fixture-a-log-2",
                    "excerpt": "Synthetic recovery",
                },
            ],
            "truncated": True,
        }
    )
    assert isinstance(result, SearchLogsResult)
    replay = call.validate_result(result.model_dump(mode="json"))
    assert replay == result
    assert [item.evidence_id for item in result.observations] == [
        "fixture-a-log-1",
        "fixture-a-log-2",
    ]
    assert result.observations[0].timestamp == call.window_start
    assert result.observations[1].timestamp == scope.incident_at
    assert result.truncated is True


def test_empty_and_failed_results_remain_distinct(scope):
    call = bind_tool_request(scope, {"tool": "search_logs"})
    results = [
        call.validate_result({"tool": "search_logs", "status": status})
        for status in ("empty", "unavailable", "invalid")
    ]
    assert [result.status for result in results] == ["empty", "unavailable", "invalid"]
    assert all(result.observations == () and not result.truncated for result in results)


@pytest.mark.parametrize(
    "payload",
    [
        {"tool": "search_logs", "status": "ok"},
        {"tool": "search_logs", "status": "failed"},
        {"tool": "search_logs", "status": "empty", "truncated": True},
        {"tool": "search_logs", "status": "unavailable", "truncated": "false"},
        {"tool": "search_logs", "status": "invalid", "details": "unexpected query"},
        {"tool": "search_logs", "status": "empty", "source_path": "/tmp/fixture"},
        {"tool": "list_deployments", "status": "empty"},
        {"tool": "create_github_issue", "status": "empty"},
    ],
)
def test_rejects_inconsistent_result_envelopes(scope, payload):
    call = bind_tool_request(scope, {"tool": "search_logs"})
    with pytest.raises(ValueError):
        call.validate_result(payload)


def test_rejects_duplicate_evidence_and_exceeding_the_bound_limit(scope, observation):
    call = bind_tool_request(scope, {"tool": "search_logs", "limit": 1})
    result = {"tool": "search_logs", "status": "ok"}
    with pytest.raises(ValueError, match="Duplicate evidence ID"):
        call.validate_result(result | {"observations": [observation, observation]})
    with pytest.raises(ValueError, match="exceeds the requested limit"):
        call.validate_result(
            result
            | {
                "observations": [
                    observation,
                    observation | {"evidence_id": "fixture-a-log-2"},
                ],
            }
        )
    with pytest.raises(ValueError, match="Only successful results"):
        call.validate_result(
            {
                "tool": "search_logs",
                "status": "unavailable",
                "observations": [observation],
            }
        )


def test_metrics_preserve_identifiable_windows_and_unknown_values(scope, observation):
    call = bind_tool_request(scope, {"tool": "get_service_metrics"})
    record = {key: value for key, value in observation.items() if key != "excerpt"}
    baseline_start, baseline_end = metric_window_bounds(scope, "baseline")
    recent_start, recent_end = metric_window_bounds(scope, "recent")
    assert baseline_end == recent_start == scope.incident_at - timedelta(minutes=5)
    assert recent_end == scope.incident_at
    baseline_id = metric_evidence_id(scope, "baseline")
    recent_id = metric_evidence_id(scope, "recent")
    assert baseline_id != recent_id
    assert (
        metric_evidence_id(
            scope.model_copy(update={"fixture_id": "fixture-b"}), "baseline"
        )
        != baseline_id
    )

    baseline_value = {
        "window": "baseline",
        "window_start": baseline_start,
        "request_count": 0,
        "error_count": 0,
        "error_fraction": None,
        "latency_sample_count": 0,
        "p95_latency_ms": None,
    }
    recent_value = {
        "window": "recent",
        "window_start": recent_start,
        "request_count": 5,
        "error_count": 1,
        "error_fraction": 0.2,
        "latency_sample_count": 4,
        "p95_latency_ms": 300.5,
    }
    baseline = record | {
        "evidence_id": baseline_id,
        "timestamp": baseline_end,
        "value": baseline_value,
    }
    recent = record | {
        "evidence_id": recent_id,
        "timestamp": recent_end,
        "value": recent_value,
    }
    payload = {
        "tool": "get_service_metrics",
        "status": "ok",
        "observations": [baseline, recent],
    }
    result = call.validate_result(payload)
    assert isinstance(result, ServiceMetricsResult)
    assert call.validate_result(result.model_dump(mode="json")) == result
    assert result.observations[0].value.error_fraction is None
    assert result.observations[1].value.p95_latency_ms == 300.5

    with pytest.raises(ValueError, match="Metric evidence ID"):
        call.validate_result(
            payload | {"observations": [baseline | {"evidence_id": "invented-id"}]}
        )
    with pytest.raises(ValueError, match="Metric window"):
        call.validate_result(
            payload | {"observations": [baseline | {"timestamp": recent_end}]}
        )
    with pytest.raises(ValidationError):
        call.validate_result(
            payload
            | {
                "observations": [
                    recent | {"value": recent_value | {"p95_latency_ms": "300"}}
                ]
            }
        )
    with pytest.raises(ValidationError):
        call.validate_result(
            payload
            | {
                "observations": [
                    recent | {"value": recent_value | {"p95_latency_ms": float("inf")}}
                ]
            }
        )


def test_deployment_result_retains_typed_event_values(scope, observation):
    call = bind_tool_request(scope, {"tool": "list_deployments"})
    record = {key: value for key, value in observation.items() if key != "excerpt"}
    payload = {
        "tool": "list_deployments",
        "status": "ok",
        "observations": [
            record
            | {
                "evidence_id": "fixture-a-deployment-1",
                "timestamp": call.window_start,
                "source": "deployment-log",
                "value": {
                    "version": "2.1.0",
                    "state": "rolled_back",
                    "summary": "Synthetic rollback",
                },
            },
        ],
    }
    result = call.validate_result(payload)
    assert isinstance(result, ListDeploymentsResult)
    assert result.observations[0].value.state == "rolled_back"
    assert call.validate_result(result.model_dump(mode="json")) == result
    with pytest.raises(ValidationError):
        call.validate_result(payload | {"observations": [observation]})


async def test_structured_result_round_trip_over_mcp_stdio(scope):
    code = """
from mcp.server.fastmcp import FastMCP
from app.investigation.contracts import SearchLogsResult

server = FastMCP("synthetic-contract-probe")

@server.tool()
def fixture_probe() -> SearchLogsResult:
    return SearchLogsResult.model_validate({
        "tool": "search_logs",
        "status": "ok",
        "observations": [{
            "fixture_id": "fixture-a",
            "service": "checkout",
            "environment": "test-us",
            "evidence_id": "fixture-a-log-1",
            "timestamp": "2026-12-01T11:55:00Z",
            "source": "service-observer",
            "excerpt": "Synthetic connection pool warning",
        }],
    })

server.run(transport="stdio")
"""
    params = StdioServerParameters(
        command=sys.executable,
        args=["-c", code],
        cwd=Path(__file__).resolve().parents[1],
    )
    async with asyncio.timeout(10):
        async with (
            stdio_client(params) as (read, write),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            (probe,) = (await session.list_tools()).tools
            assert probe.name == "fixture_probe"
            assert probe.outputSchema is not None
            assert probe.outputSchema["type"] == "object"
            assert probe.outputSchema["additionalProperties"] is False
            reply = await session.call_tool(probe.name)
    assert not reply.isError
    result = bind_tool_request(scope, {"tool": "search_logs"}).validate_result(
        reply.structuredContent
    )
    assert result.status == "ok"
    assert result.observations[0].evidence_id == "fixture-a-log-1"
