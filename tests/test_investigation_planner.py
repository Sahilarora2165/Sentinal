import json
from datetime import UTC, datetime
from typing import cast
from unittest.mock import AsyncMock, Mock

import pytest
from google.genai.types import GenerateContentResponse

from app.agentic_workflow.graph.incident_graph import IncidentGraphBuilder
from app.agentic_workflow.state.incident_state import IncidentState
from app.core.exception import LLMResponseValidationError
from app.investigation.contracts import InvestigationScope
from app.llm.invocation import GeminiInvoker, use_gemini_invoker
from app.llm.llm_factory import LLMFactory
from app.llm.quota import GeminiQuota, QuotaLimits
from app.mcp_client.github_mcp_client import GitHubMCPClient
from app.mcp_client.investigation_mcp_client import InvestigationClient
from app.service.incident_process_service import _build_findings
from app.utils import response_log
from evaluation.case_contract import CaseTelemetry
from mcp_servers.investigation.server import InvestigationInput


@pytest.fixture
def context():
    scope = InvestigationScope(
        fixture_id="case-22",
        service="checkout",
        environment="test",
        incident_at=datetime(2026, 12, 1, tzinfo=UTC),
    )
    fields = {
        "service": scope.service,
        "environment": scope.environment,
        "timestamp": scope.incident_at,
        "source": "synthetic",
    }
    fixture = CaseTelemetry.model_validate(
        {
            "case_id": scope.fixture_id,
            "records": [
                fields
                | {
                    "kind": "log",
                    "level": "error",
                    "message": "Timeout",
                    "evidence_id": "log-1",
                },
                fields
                | {
                    "kind": "deployment",
                    "deployment_version": "v2",
                    "state": "failed",
                    "summary": "Release failed",
                    "evidence_id": "deploy-1",
                },
            ],
        }
    )
    return InvestigationInput(scope=scope, fixture=fixture)


@pytest.fixture
def plan(monkeypatch, tmp_path):
    model = Mock(model="gemini-fake", temperature=0, max_output_tokens=1000)
    send = AsyncMock()
    model.client.aio.models.generate_content = send
    monkeypatch.setattr(LLMFactory, "create", lambda *_: model)
    github = AsyncMock()
    monkeypatch.setattr(GitHubMCPClient, "create_github_issue", github)
    invoker = GeminiInvoker(GeminiQuota(tmp_path / "quota", QuotaLimits(5, 20000, 5)))
    graph = IncidentGraphBuilder().build()

    async def run(tools, context=None, **extra):
        output = {
            "service_name": "untrusted",
            "environment": "other",
            "occurred_at": "2030-01-01T00:00:00Z",
            "investigation_objective": "cause_unknown" if tools else "alert_sufficient",
            "requested_tools": tools,
            **extra,
        }
        send.return_value = GenerateContentResponse.model_validate(
            {"candidates": [{"content": {"parts": [{"text": json.dumps(output)}]}}]}
        )
        with use_gemini_invoker(invoker), invoker.job(22):
            return await graph.ainvoke(
                cast(
                    IncidentState,
                    {"raw_incident_id": 22, "raw_payload": "Synthetic timeout"},
                ),
                config={"configurable": {"investigation": context}},
                interrupt_before=["root_cause"],
            )

    yield run
    send.assert_awaited_once()
    github.assert_not_awaited()


@pytest.mark.parametrize(
    ("tools", "ids"),
    [
        ([], []),
        (["search_logs"], ["log-1"]),
        (["list_deployments", "search_logs"], ["deploy-1", "log-1"]),
    ],
)
async def test_one_extraction_routes_ordered_reads_in_trusted_scope(
    plan, context, tools, ids
):
    state = await plan(tools, context)
    assert state["investigation_objective"] == (
        "cause_unknown" if tools else "alert_sufficient"
    )
    assert state["investigation_route"] == ("investigate" if tools else "no_tools")
    assert state["requested_tools"] == state["executed_tools"] == tools
    assert state["rejected_tools"] == []
    assert state["evidence_ids"] == ids
    assert [result.tool for result in state["tool_results"]] == tools
    finding = _build_findings(22, state)[0].output
    assert finding["investigation_route"] == state["investigation_route"]
    assert finding["executed_tools"] == tools
    assert finding["evidence_ids"] == ids
    assert "tool_results" not in finding
    for result in state["tool_results"]:
        assert result.observations[0].service == context.scope.service


@pytest.mark.parametrize(
    ("tools", "extra"),
    [
        (["search_logs", "list_deployments", "get_service_metrics"], {}),
        (["search_logs", "search_logs"], {}),
        (["search_logs", "create_github_issue"], {}),
        (["search_logs", "PRIVATE-TOOL"], {}),
        (["search_logs", {"tool": "list_deployments", "arguments": {"limit": 1}}], {}),
        (["search_logs"], {"arguments": {"fixture_id": "PRIVATE-FIXTURE"}}),
        (["search_logs"], {"investigation_objective": "PRIVATE-REASONING"}),
    ],
)
async def test_reject_entire_invalid_plan_before_dispatch(
    plan, context, monkeypatch, tools, extra
):
    call = AsyncMock()
    monkeypatch.setattr(InvestigationClient, "call", call)
    log = Mock()
    monkeypatch.setattr(response_log.logger, "info", log)
    with pytest.raises(LLMResponseValidationError):
        await plan(tools, context, **extra)
    call.assert_not_awaited()
    assert "PRIVATE-" not in str(log.call_args_list)
    event = json.loads(log.call_args.args[1])
    assert event["status"] == "invalid_response"
    assert event["requested_tools"] == event["rejected_tools"]
    assert event["investigation_route"] == "rejected"
    assert event["rejected_tools"][0] == "search_logs"
    if "create_github_issue" in tools:
        assert event["rejected_tools"] == tools
    assert event["executed_tools"] == []


@pytest.mark.parametrize("mismatch", [False, True])
async def test_missing_or_mismatched_context_denies_reads(
    plan, context, monkeypatch, mismatch
):
    call = AsyncMock()
    monkeypatch.setattr(InvestigationClient, "call", call)
    wrong_fixture = CaseTelemetry(case_id="another-case", records=())
    wrong_context = InvestigationInput(scope=context.scope, fixture=wrong_fixture)
    state = await plan(["get_service_metrics"], wrong_context if mismatch else None)
    call.assert_not_awaited()
    assert state["investigation_route"] == "rejected"
    assert (
        state["requested_tools"] == state["rejected_tools"] == ["get_service_metrics"]
    )
    assert (
        state["executed_tools"] == state["tool_results"] == state["evidence_ids"] == []
    )


async def test_empty_read_is_executed_without_inventing_evidence(plan, context):
    state = await plan(["get_service_metrics"], context)
    assert state["executed_tools"] == ["get_service_metrics"]
    assert state["tool_results"][0].status == "empty"
    assert state["evidence_ids"] == []


async def test_mcp_start_failure_does_not_count_as_execution(
    plan, context, monkeypatch
):
    from app.mcp_client import investigation_mcp_client

    monkeypatch.setattr(
        investigation_mcp_client, "_server_parameters", Mock(side_effect=OSError)
    )
    state = await plan(["search_logs"], context)
    assert state["requested_tools"] == ["search_logs"]
    assert state["rejected_tools"] == state["executed_tools"] == []
    assert state["tool_results"][0].status == "unavailable"
    assert state["evidence_ids"] == []


async def test_diagnosis_receives_scoped_mcp_evidence(monkeypatch, tmp_path, context):
    from app.agentic_workflow.nodes import root_cause_node
    from app.service.retrieval_service import RetrievalService

    embedding = Mock()
    embedding.embed_text.return_value = [0.0] * 768
    monkeypatch.setattr(root_cause_node, "get_embedding_service", lambda: embedding)
    monkeypatch.setattr(
        RetrievalService, "find_similar_postmortems", AsyncMock(return_value=[])
    )
    model = Mock(model="gemini-fake", temperature=0, max_output_tokens=1000)
    monkeypatch.setattr(LLMFactory, "create", lambda *_: model)
    outputs = [
        {
            "investigation_objective": "cause_unknown",
            "requested_tools": ["search_logs", "list_deployments"],
        },
        {
            "diagnosis_status": "diagnosed",
            "cause_code": "dependency_timeout",
            "unresolved_contradiction": False,
            "root_cause_hypothesis": "A request timed out.",
            "citations": [{"evidence_id": "log-1", "excerpt": "Timeout"}],
        },
    ]
    send = AsyncMock(
        side_effect=[
            GenerateContentResponse.model_validate(
                {"candidates": [{"content": {"parts": [{"text": json.dumps(output)}]}}]}
            )
            for output in outputs
        ]
    )
    model.client.aio.models.generate_content = send
    invoker = GeminiInvoker(GeminiQuota(tmp_path / "quota", QuotaLimits(5, 20000, 5)))
    with use_gemini_invoker(invoker), invoker.job(23):
        state = (
            await IncidentGraphBuilder()
            .build()
            .ainvoke(
                cast(
                    IncidentState,
                    {"raw_incident_id": 23, "raw_payload": "Checkout failed"},
                ),
                config={"configurable": {"investigation": context}},
                interrupt_before=["severity"],
            )
        )
    assert send.await_count == 2
    prompt = send.await_args_list[1].kwargs["contents"]
    assert "log-1" in prompt and "Timeout" in prompt and "Release failed" in prompt
    assert state["diagnosis_status"] == "diagnosed"
    assert state["evidence_ids"] == ["log-1", "deploy-1"]
    assert state["cited_evidence_ids"] == ["log-1"]
    assert state["evidence_checks"] == ["excerpt_match"]
