import asyncio
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from app.investigation.contracts import (
    MAX_EXCERPT_CHARS,
    InvestigationScope,
    bind_tool_request,
)
from evaluation.case_contract import CaseTelemetry, DeploymentEvent, ServiceLog
from mcp_servers.investigation.deployments import list_deployments


@pytest.fixture
def call():
    scope = InvestigationScope(
        fixture_id="case-deployments",
        service="checkout",
        environment="test-us",
        incident_at=datetime(2026, 12, 1, 12, tzinfo=UTC),
    )
    return bind_tool_request(scope, {"tool": "list_deployments"})


@pytest.fixture
def make_deployment(call):
    def create(evidence_id, age, **overrides):
        return DeploymentEvent.model_validate(
            {
                "kind": "deployment",
                "evidence_id": evidence_id,
                "service": call.scope.service,
                "environment": call.scope.environment,
                "timestamp": call.scope.incident_at - age,
                "source": "release-observer",
                "deployment_version": "checkout-v2",
                "state": "succeeded",
                "summary": "Updated request handling.",
            }
            | overrides
        )

    return create


def make_fixture(call, *records):
    fixture_id = call.scope.fixture_id
    return {fixture_id: CaseTelemetry(case_id=fixture_id, records=records)}


def test_scope_includes_both_time_bounds_and_preserves_failed_rollout_and_rollback(
    call, make_deployment
):
    start = timedelta(hours=1)
    microsecond = timedelta(microseconds=1)
    records = (
        make_deployment("rollout", start, state="failed"),
        make_deployment(
            "rollback",
            timedelta(),
            state="rolled_back",
            deployment_version="checkout-v1",
            summary="Restored the prior release.",
        ),
        make_deployment("too-old", start + microsecond),
        make_deployment("future", -microsecond),
        make_deployment("wrong-service", timedelta(), service="billing"),
        make_deployment("wrong-environment", timedelta(), environment="other"),
        ServiceLog(
            kind="log",
            evidence_id="wrong-kind",
            timestamp=call.scope.incident_at,
            service=call.scope.service,
            environment=call.scope.environment,
            source="release-observer",
            level="warning",
            message="Release notes logged.",
        ),
    )
    neighbor = CaseTelemetry(
        case_id="case-neighbor",
        records=(make_deployment("wrong-fixture", timedelta()),),
    )
    result = list_deployments(
        call, make_fixture(call, *records) | {neighbor.case_id: neighbor}
    )

    assert result.status == "ok"
    assert result.truncated is False
    rollback, rollout = result.observations
    assert rollback.evidence_id == "rollback"
    assert rollback.timestamp == call.scope.incident_at
    assert rollout.evidence_id == "rollout"
    assert rollout.timestamp == call.window_start
    assert rollout.value.state == "failed"
    assert rollout.value.version == "checkout-v2"
    assert rollback.source == "release-observer"
    assert rollback.value.model_dump() == {
        "version": "checkout-v1",
        "state": "rolled_back",
        "summary": "Restored the prior release.",
    }
    assert call.validate_result(result.model_dump(mode="json")) == result


def test_orders_by_recency_then_event_id_before_limiting(call, make_deployment):
    records = (
        make_deployment("event-1", timedelta(minutes=30)),
        make_deployment("event-d", timedelta(minutes=1)),
        make_deployment("event-a", timedelta(minutes=1)),
        make_deployment("event-c", timedelta(minutes=1)),
        make_deployment("event-b", timedelta(minutes=1)),
    )
    fixtures = make_fixture(call, *records)
    result = list_deployments(call, fixtures)

    assert [item.evidence_id for item in result.observations] == [
        "event-a",
        "event-b",
        "event-c",
    ]
    assert result.truncated is True
    reversed_fixture = make_fixture(call, *reversed(records))
    assert list_deployments(call, reversed_fixture).model_dump_json() == (
        result.model_dump_json()
    )
    limited_call = bind_tool_request(
        call.scope, {"tool": "list_deployments", "limit": 1}
    )
    limited = list_deployments(limited_call, fixtures)
    assert limited.observations == result.observations[:1]
    assert limited.truncated is True


def test_redacts_free_text_before_clipping_and_returns_only_observed_fields(
    call, make_deployment
):
    prefix = "Updated configuration. " + "x" * (MAX_EXCERPT_CHARS - 50)
    summary = prefix + " password=sample-placeholder " + "y" * 40
    event = make_deployment(
        "event-1",
        timedelta(),
        summary=summary,
        deployment_version="version-for-dev@example.test",
    )
    result = list_deployments(call, make_fixture(call, event))
    value = result.observations[0].value.model_dump()

    expected_summary = prefix + " password=[REDACTED] " + "y" * 40
    assert value == {
        "version": "[REDACTED]",
        "state": "succeeded",
        "summary": expected_summary[: MAX_EXCERPT_CHARS - 1] + "…",
    }
    assert "sample-placeholder" not in result.model_dump_json()
    assert result.truncated is True


def test_empty_missing_and_mismatched_fixtures_are_distinct(call, make_deployment):
    old_event = make_deployment("too-old", timedelta(hours=2))
    empty = list_deployments(call, make_fixture(call, old_event))
    unavailable = list_deployments(call, {})
    invalid = list_deployments(
        call, {call.scope.fixture_id: CaseTelemetry(case_id="case-other", records=())}
    )

    assert [result.status for result in (empty, unavailable, invalid)] == [
        "empty",
        "unavailable",
        "invalid",
    ]
    assert all(not result.observations for result in (empty, unavailable, invalid))
    assert all(not result.truncated for result in (empty, unavailable, invalid))


def test_rejects_wrong_tool(call):
    wrong = bind_tool_request(call.scope, {"tool": "search_logs"})
    with pytest.raises(ValueError, match="bound list_deployments"):
        list_deployments(wrong, {})


def test_out_of_contract_event_returns_invalid(call, make_deployment):
    event = make_deployment("event-1", timedelta(), state="invalid state")
    result = list_deployments(call, make_fixture(call, event))
    assert result.status == "invalid"
    assert not result.observations


async def test_deployment_result_round_trips_over_real_stdio(
    call, make_deployment, tmp_path
):
    event = make_deployment("rollback", timedelta(), state="rolled_back")
    fixtures = make_fixture(call, event)
    code = """
import sys
from mcp.server.fastmcp import FastMCP
from app.investigation.contracts import InvestigationScope, ListDeploymentsResult, bind_tool_request
from evaluation.case_contract import CaseTelemetry
from mcp_servers.investigation.deployments import list_deployments

server = FastMCP("synthetic-deployment-probe")
scope = InvestigationScope.model_validate_json(sys.argv[1])
fixture = CaseTelemetry.model_validate_json(sys.argv[2])

@server.tool()
def fixture_probe(arguments: dict) -> ListDeploymentsResult:
    return list_deployments(bind_tool_request(scope, arguments), {fixture.case_id: fixture})

server.run(transport="stdio")
"""
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            "-c",
            code,
            call.scope.model_dump_json(),
            fixtures[call.scope.fixture_id].model_dump_json(),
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
                "fixture_probe", {"arguments": {"tool": "list_deployments"}}
            )

    assert not response.isError
    assert call.validate_result(response.structuredContent) == list_deployments(
        call, fixtures
    )
