import json
from datetime import datetime, timedelta
from pathlib import Path
from time import time
from unittest.mock import AsyncMock, Mock

import pytest
from google.genai.types import GenerateContentResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.agentic_workflow.graph.incident_graph import get_incident_graph
from app.agentic_workflow.nodes import root_cause_node
from app.llm.llm_factory import LLMFactory
from app.llm.llm_provider import GeminiModel
from app.llm.quota import GeminiQuota, QuotaLimits
from app.mcp_client.github_mcp_client import GitHubMCPClient
from evaluation import runner
from evaluation.capture import CaseCheckpoint
from evaluation.live import analyze
from evaluation.run_contract import RunRecord
from evaluation.runner import build_manifest, load_development, run_cases

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def graph(monkeypatch):
    outputs = [
        '{"investigation_objective": "alert_sufficient", "requested_tools": [], "service_name":"evaluation-service","error_type":"ExampleError"}',
        json.dumps(
            {
                "diagnosis_status": "diagnosed",
                "cause_code": "dependency_timeout",
                "unresolved_contradiction": False,
                "citations": [
                    {
                        "evidence_id": "alert-1",
                        "excerpt": load_development(ROOT, limit=1)
                        .alerts[0]
                        .sanitized_log.split()[0],
                    }
                ],
                "root_cause_hypothesis": "Example hypothesis",
                "root_cause_confidence": 0.9,
            }
        ),
        '{"severity_level":"P2","severity_reasoning":"Example impact","severity_confidence":0.9}',
        '{"suggested_fix":"Check local evidence","fix_confidence":0.9,"github_issue_body":"Draft only"}',
    ]
    responses = [
        GenerateContentResponse.model_validate(
            {
                "candidates": [{"content": {"parts": [{"text": output}]}}],
                "model_version": "gemini-fake",
                "usage_metadata": {
                    "prompt_token_count": 10,
                    "candidates_token_count": 4,
                    "total_token_count": 14,
                },
            }
        )
        for output in outputs
    ]
    client = Mock()
    send = AsyncMock(side_effect=responses)
    client.aio.models.generate_content = send
    monkeypatch.setattr(
        LLMFactory,
        "create",
        Mock(return_value=GeminiModel(client, "gemini-fake", 0, 1000)),
    )
    embedding = Mock()
    embedding.embed_text.return_value = [0.1] * 768
    monkeypatch.setattr(root_cause_node, "get_embedding_service", lambda: embedding)
    github = AsyncMock(side_effect=AssertionError("Unexpected GitHub tool call"))
    monkeypatch.setattr(GitHubMCPClient, "create_github_issue", github)
    get_incident_graph.cache_clear()
    yield send, github
    get_incident_graph.cache_clear()


def empty_history():
    db = AsyncMock(spec=AsyncSession)
    rows = Mock()
    rows.all.return_value = []
    db.execute.return_value = rows
    return db


async def test_live_adapter_replays_confirmed_stage_after_quota_pause(
    tmp_path, monkeypatch, graph
):
    send, github = graph
    dataset = load_development(ROOT, limit=1)
    manifest = build_manifest(
        ROOT, dataset, run_id="resume-live", model="gemini-fake", budget=4
    )
    quota = GeminiQuota(tmp_path / "quota.sqlite3", QuotaLimits(30, 60_000, 100))
    reserve = quota.reserve
    reservations = 0

    def block_once(now, estimate):
        nonlocal reservations
        reservations += 1
        if reservations == 2:
            return time() + 60
        return reserve(now, estimate)

    monkeypatch.setattr(quota, "reserve", block_once)

    async def infer(alert, journal):
        return await analyze(alert, journal, empty_history(), quota)

    output = tmp_path / "runs"
    first = await run_cases(dataset, manifest, infer, output)
    assert first.complete == 0 and first.retry_at is not None
    assert send.await_count == 1
    directory = output / manifest.run_id
    pause = CaseCheckpoint.model_validate_json(
        (directory / "in-progress.json").read_bytes()
    )
    assert pause.pause is not None
    assert pause.pause.prediction.status == "quota_paused"
    assert len(pause.stages) == 1
    assert pause.attempts[0].usage is not None
    assert pause.attempts[0].usage.total_tokens == 14

    resume_clock = Mock(wraps=datetime)
    resume_clock.now.return_value = first.retry_at + timedelta(seconds=1)
    monkeypatch.setattr(runner, "datetime", resume_clock)
    assert (await run_cases(dataset, manifest, infer, output)).complete == 1
    assert send.await_count == 4
    assert dataset.alerts[0].sanitized_log in send.await_args_list[0].kwargs["contents"]
    run = RunRecord.model_validate_json(
        (directory / "cases" / f"{manifest.case_ids[0]}.json").read_bytes()
    )
    assert run.prediction.status == "diagnosed"
    assert run.prediction.cause_code == "dependency_timeout"
    assert run.prediction.evidence_ids == (dataset.alerts[0].case_id,)
    assert run.prediction.tool_actions is None
    assert run.attempts[0] == pause.attempts[0]
    assert [item.stage for item in run.attempts] == [
        "log_analyzer",
        "root_cause",
        "severity",
        "remediation",
    ]
    assert not (directory / "in-progress.json").exists()
    assert set(get_incident_graph().get_graph().nodes) == {
        "__start__",
        "investigate",
        "log_analyzer",
        "root_cause",
        "severity",
        "remediation",
        "__end__",
    }
    github.assert_not_awaited()


async def test_live_budget_stops_before_next_case(tmp_path, graph):
    send, github = graph
    dataset = load_development(ROOT, limit=2)
    manifest = build_manifest(
        ROOT, dataset, run_id="budgeted", model="gemini-fake", budget=4
    )
    quota = GeminiQuota(tmp_path / "quota.sqlite3", QuotaLimits(30, 60_000, 100))
    seen = []

    async def infer(alert, journal):
        seen.append(alert.case_id)
        return await analyze(alert, journal, empty_history(), quota)

    result = await run_cases(dataset, manifest, infer, tmp_path / "runs")
    assert result.budget_exhausted and result.complete == 1 and result.total == 2
    assert seen == [manifest.case_ids[0]]
    assert send.await_count == 4
    github.assert_not_awaited()


async def test_live_adapter_preserves_abstention_and_next_check(tmp_path, graph):
    send, github = graph
    responses = list(send.side_effect)
    text = json.dumps(
        {"diagnosis_status": "insufficient_evidence", "unresolved_contradiction": False}
    )
    responses[1] = GenerateContentResponse.model_validate(
        {"candidates": [{"content": {"parts": [{"text": text}]}}]}
    )
    send.side_effect = responses
    dataset = load_development(ROOT, limit=1)
    manifest = build_manifest(
        ROOT, dataset, run_id="abstain", model="gemini-fake", budget=4
    )
    quota = GeminiQuota(tmp_path / "quota.sqlite3", QuotaLimits(30, 60_000, 100))

    async def infer(alert, journal):
        return await analyze(alert, journal, empty_history(), quota)

    output = tmp_path / "runs"
    assert (await run_cases(dataset, manifest, infer, output)).complete == 1
    run = RunRecord.model_validate_json(
        (
            output / manifest.run_id / "cases" / f"{manifest.case_ids[0]}.json"
        ).read_bytes()
    )
    assert run.prediction.status == "insufficient_evidence"
    assert run.prediction.hypothesis is run.prediction.cause_code is None
    assert run.prediction.recommendation and "logs" in run.prediction.recommendation
    assert send.await_count == 3
    github.assert_not_awaited()
