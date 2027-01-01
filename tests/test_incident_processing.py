import json
from datetime import UTC, datetime
from typing import cast
from unittest.mock import AsyncMock, Mock

import pytest
from google.genai.types import GenerateContentResponse
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agentic_workflow.agents import severity_agent
from app.agentic_workflow.agents.log_analyzer_agent import LogAnalyzerAgent
from app.agentic_workflow.agents.root_cause_agent import RootCauseAgent
from app.agentic_workflow.graph.incident_graph import get_incident_graph
from app.agentic_workflow.nodes import root_cause_node
from app.agentic_workflow.nodes.github_action_node import GitHubActionNode
from app.agentic_workflow.state.incident_state import IncidentState
from app.core.exception import (
    DatabaseException,
    GitHubMCPClientError,
    LLMInvocationError,
    NodeExecutionError,
    RetrievalServiceError,
)
from app.core.settings import settings
from app.investigation.diagnosis import CurrentEvidence
from app.llm.invocation import get_gemini_invoker
from app.llm.llm_factory import LLMFactory
from app.mapper.incident_response_mapper import IncidentResponseMapper
from app.mcp_client.github_mcp_client import GitHubMCPClient
from app.models.agent_finding import AgentFinding
from app.models.parsed_incident import ParsedIncident
from app.models.raw_incident import RawIncident
from app.repository.incident_process_repository import IncidentProcessRepository
from app.schemas import Citation, LogAnalysisSchema, TriageSchema
from app.service.incident_process_service import IncidentProcessService
from app.utils import response_log


@pytest.fixture
def analysis(monkeypatch):
    get_incident_graph.cache_clear()
    github = AsyncMock(return_value={})
    monkeypatch.setattr(GitHubMCPClient, "create_github_issue", github)
    monkeypatch.setattr(LLMFactory, "create", Mock())
    embedding = Mock()
    embedding.embed_text.return_value = [0.0] * 768
    monkeypatch.setattr(root_cause_node, "get_embedding_service", lambda: embedding)

    async def analyze_logs(self, raw_payload):
        return LogAnalysisSchema(
            investigation_objective="alert_sufficient",
            requested_tools=[],
            service_name="checkout",
            error_type="Timeout",
        )

    invoker = Mock()
    invoker.invoke = AsyncMock(
        return_value=TriageSchema(
            impact="minor",
            severity_confidence=0.9,
            action="no_action",
            fix_confidence=0.8,
        )
    )
    monkeypatch.setattr(severity_agent, "get_gemini_invoker", lambda: invoker)
    monkeypatch.setattr(LogAnalyzerAgent, "analyze_logs", analyze_logs)
    yield github
    get_incident_graph.cache_clear()


@pytest.fixture
def processing():
    db = Mock(spec=AsyncSession)
    db.scalar.side_effect = [datetime.now(UTC), None]
    service = IncidentProcessService(IncidentProcessRepository(db), db)
    raw = RawIncident(id=1, raw_payload="Synthetic checkout timeout", status="pending")
    return db, service, raw


def mock_root_cause(monkeypatch, confidence):
    root_cause = AsyncMock(
        return_value={
            "diagnosis_status": "diagnosed",
            "cause_code": "pool_exhaustion",
            "next_check": None,
            "citations": [Citation(evidence_id="alert-1", excerpt="checkout timeout")],
            "cited_evidence_ids": ["alert-1"],
            "evidence_checks": ["excerpt_match"],
            "root_cause_hypothesis": "Connection pool saturated",
            "root_cause_confidence": confidence,
            "rag_grounded": False,
        }
    )
    monkeypatch.setattr(RootCauseAgent, "analyze_root_cause", root_cause)
    return root_cause


@pytest.mark.parametrize(
    ("severity", "confidence"),
    [
        ("P1", 0.9),
        ("P4", 0.2),
    ],
)
async def test_analysis_finishes_without_github(
    monkeypatch,
    analysis,
    processing,
    severity,
    confidence,
):
    root_cause = mock_root_cause(monkeypatch, confidence)
    db, service, raw = processing

    raw.raw_payload = json.dumps(
        {
            "sanitized_log": raw.raw_payload,
            "observed_impact": "Critical service unavailable to all users"
            if severity == "P1"
            else "Expected validation rejection",
        }
    )
    parsed, state = await service.process_incident(raw)

    analysis.assert_not_called()
    root_cause.assert_awaited_once_with(
        service_name="checkout",
        error_type="Timeout",
        stack_trace=None,
        endpoint=None,
        occurrence_count=None,
        recurrence_count=0,
        evidence=CurrentEvidence({"alert-1": raw.raw_payload}),
        objective="alert_sufficient",
    )
    parsed.id = 1
    parsed.parsed_at = datetime.now(UTC)
    response = IncidentResponseMapper.to_response(parsed, state)
    assert response.root_cause_retry_count == 0
    assert response.severity_level == severity
    assert response.recommendation and response.verification_step
    if severity == "P1":
        assert response.impact == "widespread_outage"
        assert response.recommendation.startswith("Escalate")
    else:
        assert response.impact == "minor"
    assert response.github_issue_body is response.github_issue_title is None
    assert response.github_issue_url is None
    assert response.github_issue_number is None
    added = [call.args[0] for call in db.add.call_args_list]
    assert type(added[0]) is ParsedIncident
    assert all(type(item) is AgentFinding for item in added[1:])
    assert [item.agent_name for item in added[1:]] == [
        "root_cause",
        "severity",
        "remediation",
    ]
    assert added[-1].output["github_issue_body"] == response.github_issue_body
    assert raw.status == "completed"
    db.commit.assert_awaited_once()
    db.rollback.assert_not_awaited()


async def test_retrieval_error_keeps_category_and_cause(analysis, processing):
    db, service, raw = processing
    db_error = OperationalError(None, None, RuntimeError("Synthetic retrieval failure"))
    db.execute.side_effect = db_error

    with pytest.raises(RetrievalServiceError) as caught:
        await service.process_incident(raw)

    assert caught.value.code == "RETRIEVAL_ERROR"
    assert caught.value.__cause__ is db_error
    db.rollback.assert_awaited_once()
    db.commit.assert_not_awaited()
    analysis.assert_not_called()


@pytest.mark.parametrize(
    "failure",
    [
        LLMInvocationError("Synthetic provider failure"),
        GitHubMCPClientError("Synthetic tool failure"),
    ],
)
async def test_typed_agent_error_reaches_caller(
    monkeypatch, analysis, processing, failure
):
    async def fail(raw_payload):
        raise failure

    monkeypatch.setattr(LogAnalyzerAgent, "analyze_logs", staticmethod(fail))
    db, service, raw = processing

    with pytest.raises(type(failure)) as caught:
        await service.process_incident(raw)

    assert caught.value is failure
    db.rollback.assert_awaited_once()
    db.commit.assert_not_awaited()
    analysis.assert_not_called()


async def test_unexpected_root_cause_error_names_the_node(
    monkeypatch, analysis, processing
):
    root_cause = mock_root_cause(monkeypatch, 0.9)
    failure = RuntimeError("Synthetic root-cause failure")
    root_cause.side_effect = failure
    db, service, raw = processing

    with pytest.raises(NodeExecutionError, match="root_cause_node failed") as caught:
        await service.process_incident(raw)

    assert caught.value.__cause__ is failure
    db.rollback.assert_awaited_once()
    db.commit.assert_not_awaited()
    analysis.assert_not_called()


@pytest.mark.parametrize("rollback_fails", [False, True])
async def test_commit_failure_rolls_back_without_github(
    monkeypatch, analysis, processing, rollback_fails
):
    mock_root_cause(monkeypatch, 0.9)
    db, service, raw = processing
    failure = OperationalError(None, None, RuntimeError("Synthetic commit failure"))
    db.commit.side_effect = failure
    if rollback_fails:
        db.rollback.side_effect = RuntimeError("Synthetic rollback failure")

    with pytest.raises(DatabaseException) as caught:
        await service.process_incident(raw)

    assert caught.value.__cause__ is failure
    calls = [call[0] for call in db.mock_calls]
    assert calls[-4:] == ["flush", "refresh", "commit", "rollback"]
    analysis.assert_not_called()


async def test_detached_github_node_preserves_tool_error(analysis):
    failure = GitHubMCPClientError("Synthetic tool failure")
    analysis.side_effect = failure
    state = cast(
        IncidentState,
        {
            "severity_level": "P1",
            "service_name": "checkout",
            "error_type": "Timeout",
            "github_issue_body": "Synthetic issue draft",
        },
    )

    with pytest.raises(GitHubMCPClientError) as caught:
        await GitHubActionNode(GitHubMCPClient())(state, {})

    assert caught.value is failure


async def test_processing_shares_one_gemini_budget_across_all_stages(
    monkeypatch, tmp_path, processing
):
    db, service, raw = processing
    db.execute.return_value = Mock()
    db.execute.return_value.all.return_value = []
    embedding = Mock()
    embedding.embed_text.return_value = [0.0] * 768
    monkeypatch.setattr(root_cause_node, "get_embedding_service", lambda: embedding)
    monkeypatch.setattr(settings, "gemini_budget_path", tmp_path / "quota.sqlite3")
    monkeypatch.setattr(settings, "gemini_requests_per_minute", 10)
    monkeypatch.setattr(settings, "gemini_input_tokens_per_minute", 20000)
    monkeypatch.setattr(settings, "gemini_requests_per_day", 10)
    low_confidence = {
        "diagnosis_status": "diagnosed",
        "cause_code": "dependency_timeout",
        "citations": [{"evidence_id": "alert-1", "excerpt": "checkout timeout"}],
        "unresolved_contradiction": False,
        "root_cause_hypothesis": "Synthetic cause",
        "root_cause_confidence": 0.2,
    }
    responses = [
        {
            "investigation_objective": "alert_sufficient",
            "requested_tools": [],
            "service_name": "synthetic-checkout",
            "error_type": "Timeout",
        },
        low_confidence,
        {
            "impact": "widespread_outage",
            "severity_confidence": 0.9,
            "action": "check_dependency",
            "fix_confidence": 0.8,
        },
    ]
    send = AsyncMock(
        side_effect=[
            GenerateContentResponse.model_validate(
                {
                    "candidates": [
                        {"content": {"parts": [{"text": json.dumps(response)}]}}
                    ]
                }
            )
            for response in responses
        ]
    )
    model = Mock(model="gemini-3.1-flash-lite", temperature=0.0, max_output_tokens=1000)
    model.client.aio.models.generate_content = send
    monkeypatch.setattr(LLMFactory, "create", lambda *_args: model)
    log = Mock()
    monkeypatch.setattr(response_log.logger, "info", log)

    get_gemini_invoker.cache_clear()
    get_incident_graph.cache_clear()
    try:
        parsed, state = await service.process_incident(raw)
    finally:
        get_gemini_invoker.cache_clear()
        get_incident_graph.cache_clear()

    assert state["root_cause_retry_count"] == 0
    assert state["historical_postmortems"] == []
    parsed.id = 1
    parsed.parsed_at = datetime.now(UTC)
    mapped = IncidentResponseMapper.to_response(parsed, state)
    assert mapped.diagnosis_status == "diagnosed"
    assert mapped.cited_evidence_ids == ["alert-1"]
    assert mapped.evidence_checks == ["excerpt_match"]
    assert mapped.citations[0].excerpt == "checkout timeout"
    assert mapped.cause_code == "dependency_timeout"
    assert mapped.next_check is None
    assert mapped.impact == "unknown"
    assert mapped.severity_level == "P3"
    assert mapped.github_issue_title is mapped.github_issue_body is None
    logged = [json.loads(call.args[1]) for call in log.call_args_list]
    assert [entry["stage"] for entry in logged] == [
        "log_analyzer",
        "root_cause",
        "severity",
    ]
    assert [entry["attempt"] for entry in logged] == [1, 2, 3]
    assert len({entry["run_id"] for entry in logged}) == 1
    assert all(entry["incident_id"] == raw.id for entry in logged)
    assert raw.raw_payload not in str(log.call_args_list)
    assert mapped.recommendation not in str(log.call_args_list)
