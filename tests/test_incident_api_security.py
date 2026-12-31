import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from google.genai.types import GenerateContentResponse
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agentic_workflow.graph.incident_graph import get_incident_graph
from app.agentic_workflow.nodes import root_cause_node
from app.api.v1 import incident_security
from app.api.v1.incident_router import (
    get_incident_process_service,
    get_incident_service,
)
from app.core.logger import logger
from app.core.redaction import redact_text
from app.core.settings import settings
from app.llm.invocation import get_gemini_invoker
from app.llm.llm_factory import LLMFactory
from app.mapper.incident_response_mapper import IncidentResponseMapper
from app.models.postmortem import Postmortem
from app.service.incident_process_service import IncidentProcessService
from app.service.incident_service import IncidentService
from main import app
from tests.fakes.fake_incident_repository import FakeIncidentRepository

SUBMIT = "synthetic-submit-key-7da4"
REVIEW = "synthetic-review-key-49fe"
INCIDENT = "/api/v1/incident"
PROCESS = f"{INCIDENT}/1/process"
STATUS = f"{INCIDENT}/1/status"
SUBMIT_HEADER = {"X-API-Key": SUBMIT}
REVIEW_HEADER = {"X-API-Key": REVIEW}
EMAIL = "oncall-canary@example.test"
PASSWORD = "synthetic password canary"
TOKEN = "synthetic-auth-canary-token"
PHONE = "+1 (555) 010-0199"
CANARY = f'Synthetic checkout timeout\npassword="{PASSWORD}" Authorization: Bearer {TOKEN}\n{EMAIL} {PHONE} {SUBMIT}'


@pytest.fixture
async def api(monkeypatch):
    monkeypatch.setattr(settings, "sentinel_submitter_key", SUBMIT)
    monkeypatch.setattr(settings, "sentinel_reviewer_key", REVIEW)
    monkeypatch.setattr(app.state, "incident_rate_limit", None, raising=False)
    repo = FakeIncidentRepository()
    process_repo = AsyncMock()
    process_repo.get_job_status.return_value = None
    monkeypatch.setitem(
        app.dependency_overrides, get_incident_service, lambda: IncidentService(repo)
    )
    monkeypatch.setitem(
        app.dependency_overrides,
        get_incident_process_service,
        lambda: IncidentProcessService(process_repo, Mock(spec=AsyncSession)),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        yield client, repo, process_repo


@pytest.mark.parametrize(
    ("method", "path", "key", "status"),
    [
        ("POST", INCIDENT, None, 401),
        ("POST", INCIDENT, "wrong", 401),
        ("POST", INCIDENT, REVIEW, 403),
        ("POST", PROCESS, None, 401),
        ("POST", PROCESS, "wrong", 401),
        ("POST", PROCESS, SUBMIT, 403),
        ("GET", STATUS, None, 401),
        ("GET", STATUS, "wrong", 401),
        ("GET", STATUS, SUBMIT, 403),
    ],
)
async def test_roles_reject_unauthorized_requests(api, method, path, key, status):
    client, repo, process_repo = api
    response = await client.request(
        method,
        path,
        headers={"X-API-Key": key} if key else {},
        json={"raw_payload": "Synthetic timeout", "source": "reviewer"},
    )
    assert response.status_code == status
    assert repo.delivery_call_count == 0
    process_repo.get_job_status.assert_not_called()


async def test_blank_payload_cannot_reach_storage(api):
    client, repo, _ = api
    response = await client.post(
        INCIDENT, headers={"X-API-Key": SUBMIT}, json={"raw_payload": "\t \n"}
    )
    assert response.status_code == 422
    assert repo.delivery_call_count == 0


@pytest.mark.parametrize("reviewer", ["", SUBMIT, " "])
async def test_key_configuration_fails_closed_but_health_is_public(
    api, monkeypatch, reviewer
):
    client, repo, process_repo = api
    monkeypatch.setattr(settings, "sentinel_reviewer_key", reviewer)
    response = await client.post(
        INCIDENT, headers=SUBMIT_HEADER, json={"raw_payload": "timeout"}
    )
    assert response.status_code == 503
    assert repo.delivery_call_count == 0
    process_repo.get_job_status.assert_not_called()
    for path in ["/health", "/health/live", "/health/ready"]:
        health = await client.get(path, headers={"X-Request-ID": SUBMIT})
        assert health.status_code == 200
        assert health.json() in ({"status": "ok"}, {"status": "ok", "checks": {}})
        assert SUBMIT not in str(health.headers)


async def test_duplicate_keys_are_denied_before_the_body_is_read(api):
    client, repo, _ = api
    chunks_read = 0

    async def body():
        nonlocal chunks_read
        chunks_read += 1
        yield b'{"raw_payload":"test"}'

    response = await client.post(
        INCIDENT,
        headers=[("X-API-Key", SUBMIT), ("X-API-Key", REVIEW)],
        content=body(),
    )
    assert response.status_code == 401
    assert chunks_read == 0
    assert repo.delivery_call_count == 0


@pytest.mark.parametrize(
    ("path", "headers"), [(INCIDENT, SUBMIT_HEADER), (PROCESS, REVIEW_HEADER)]
)
async def test_oversized_chunked_body_stops_at_limit(api, path, headers):
    client, repo, process_repo = api
    chunks_read = 0

    async def body():
        nonlocal chunks_read
        for chunk in (b"A" * 32768, b"B" * 32768, b"C", b"not read"):
            chunks_read += 1
            yield chunk

    response = await client.post(path, headers=headers, content=body())
    assert response.status_code == 413
    assert chunks_read == 3
    assert repo.delivery_call_count == 0
    process_repo.get_job_status.assert_not_called()


async def test_declared_oversized_body_is_rejected_and_exact_limit_passes(api):
    client, repo, _ = api
    chunks_read = 0

    async def body():
        nonlocal chunks_read
        chunks_read += 1
        yield b"unused"

    response = await client.post(
        INCIDENT,
        headers={**SUBMIT_HEADER, "Content-Length": str(65537)},
        content=body(),
    )
    assert response.status_code == 413
    assert chunks_read == 0

    base = b'{"raw_payload":""}'
    content = base[:-2] + b"X" * (65536 - len(base)) + base[-2:]
    response = await client.post(
        INCIDENT,
        headers={**SUBMIT_HEADER, "Content-Type": "application/json"},
        content=content,
    )
    assert response.status_code == 200
    assert repo.delivery_call_count == 1


@pytest.mark.parametrize("source", ["", "x" * 65, "with spaces", EMAIL])
async def test_invalid_sources_are_rejected(api, source):
    client, repo, _ = api
    response = await client.post(
        INCIDENT,
        headers=SUBMIT_HEADER,
        json={"raw_payload": "timeout", "source": source},
    )
    assert response.status_code == 422
    assert repo.delivery_call_count == 0
    if source:
        assert source not in response.text


async def test_throttle_is_per_key_and_recovers_after_cooldown(api, monkeypatch):
    client, repo, process_repo = api
    now = 100.0
    monkeypatch.setattr(incident_security, "monotonic", lambda: now)
    monkeypatch.setattr(incident_security, "REQUESTS_PER_MINUTE", 2)

    async def submit(key=SUBMIT):
        return await client.post(
            INCIDENT, headers={"X-API-Key": key}, json={"raw_payload": "timeout"}
        )

    assert (await submit("unknown")).status_code == 401
    assert (await submit(REVIEW)).status_code == 403
    assert (await submit()).status_code == 200
    now += 0.5
    assert (await submit()).status_code == 200
    throttled = await submit()
    assert throttled.status_code == 429
    assert throttled.headers["Retry-After"] == "60"
    assert repo.delivery_call_count == 2

    assert (await client.post(PROCESS, headers=REVIEW_HEADER)).status_code == 404
    process_repo.get_job_status.assert_awaited_once_with(1, enqueue=True)

    now = 159.99
    assert (await submit()).headers["Retry-After"] == "1"
    now = 160.0
    assert (await submit()).status_code == 200
    assert (await submit()).status_code == 429


async def test_cors_guards_and_openapi(api):
    client, _, _ = api
    preflight = await client.options(
        INCIDENT,
        headers={
            "Origin": "https://other.example.test",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "X-API-Key",
        },
    )
    assert "Access-Control-Allow-Origin" not in preflight.headers
    assert "Access-Control-Allow-Credentials" not in preflight.headers
    schema = (await client.get("/openapi.json")).json()
    assert (
        schema["components"]["securitySchemes"]["APIKeyHeader"]["name"] == "X-API-Key"
    )
    paths = schema["paths"]
    submit = paths[INCIDENT]["post"]
    assert submit["security"] == [{"APIKeyHeader": []}]
    assert any(
        item["name"] == "Idempotency-Key" and not item["required"]
        for item in submit["parameters"]
    )
    assert (
        paths[f"{INCIDENT}/{{incident_id}}/process"]["post"]["security"]
        == submit["security"]
    )
    assert (
        paths[f"{INCIDENT}/{{incident_id}}/status"]["get"]["security"]
        == submit["security"]
    )
    assert "202" in paths[f"{INCIDENT}/{{incident_id}}/process"]["post"]["responses"]
    assert submit["requestBody"]["content"]["application/json"]["schema"][
        "required"
    ] == ["raw_payload"]


async def test_canaries_stay_out_of_responses_and_application_logs(
    api, caplog, monkeypatch
):
    client, repo, _ = api
    monkeypatch.setattr(settings, "log_level", "DEBUG")
    logger.addHandler(caplog.handler)
    try:
        invalid = await client.post(
            INCIDENT,
            headers={**SUBMIT_HEADER, "X-Request-ID": EMAIL},
            json={"raw_payload": CANARY, "source": EMAIL},
        )
        invalid_path = await client.post(
            f"{INCIDENT}/{EMAIL}/process", headers=REVIEW_HEADER
        )
        repo.error = SQLAlchemyError(CANARY)
        database_failure = await client.post(
            INCIDENT, headers=SUBMIT_HEADER, json={"raw_payload": CANARY}
        )
        repo.error = RuntimeError(CANARY)
        unexpected = await client.post(
            INCIDENT, headers=SUBMIT_HEADER, json={"raw_payload": CANARY}
        )
    finally:
        logger.removeHandler(caplog.handler)

    assert [
        r.status_code for r in (invalid, invalid_path, database_failure, unexpected)
    ] == [422, 422, 503, 500]
    assert any("UnhandledException" in record.message for record in caplog.records)
    visible = caplog.text
    for response in (invalid, invalid_path, database_failure, unexpected):
        assert response.headers["X-Request-ID"] == response.json()["request_id"]
        visible += response.text + str(response.headers)
    for canary in (EMAIL, PASSWORD, TOKEN, PHONE, SUBMIT):
        assert canary not in visible


@pytest.mark.parametrize("history_only", [False, True])
async def test_canaries_stay_out_of_storage_and_gemini_requests(
    api, monkeypatch, tmp_path, caplog, history_only
):
    client, repo, process_repo = api
    response = await client.post(
        INCIDENT, headers=SUBMIT_HEADER, json={"raw_payload": CANARY, "source": SUBMIT}
    )
    assert response.status_code == 200
    assert response.json()["source"] == "redacted"
    (stored,) = repo.storage.values()
    stored_input = stored.raw_payload
    assert "Synthetic checkout timeout" in stored_input
    assert "[REDACTED]" in stored_input
    # Exercise an incident and a postmortem stored before redaction was introduced.
    stored.raw_payload = CANARY

    async def save_processed(raw, parsed, findings):
        parsed.id = 1
        parsed.parsed_at = datetime.now(UTC)
        return parsed

    process_repo.save_processed_incident.side_effect = save_processed
    db = Mock(spec=AsyncSession)
    db.execute.return_value = Mock()
    db.execute.return_value.all.return_value = [
        (
            Postmortem(
                id=42,
                service_name="checkout",
                error_type="Timeout",
                summary=f"Past evidence: {CANARY}",
                verified_resolution=f"Restored an earlier release. Contact {EMAIL}",
            ),
            0.2,
        )
    ]
    process_service = IncidentProcessService(process_repo, db)
    embedding = Mock()
    embedding.embed_text.return_value = [0.0] * 768
    monkeypatch.setattr(root_cause_node, "get_embedding_service", lambda: embedding)
    monkeypatch.setattr(settings, "gemini_budget_path", tmp_path / "quota.sqlite3")
    monkeypatch.setattr(settings, "gemini_requests_per_minute", 10)
    monkeypatch.setattr(settings, "gemini_input_tokens_per_minute", 20_000)
    monkeypatch.setattr(settings, "gemini_requests_per_day", 10)
    responses = [
        {
            "investigation_objective": "alert_sufficient",
            "requested_tools": [],
            "service_name": "checkout",
            "error_type": "Timeout",
        },
        {
            "diagnosis_status": "diagnosed",
            "cause_code": "dependency_timeout",
            "unresolved_contradiction": False,
            "citations": [
                {"evidence_id": "postmortem-42", "excerpt": "Past evidence"}
                if history_only
                else {
                    "evidence_id": f"alert-{stored.id}",
                    "excerpt": "checkout timeout",
                }
            ],
            "root_cause_hypothesis": "Synthetic cause",
            "root_cause_confidence": 0.9,
        },
        {
            "severity_level": "P1",
            "severity_reasoning": "Synthetic outage",
            "severity_confidence": 0.9,
        },
        {
            "suggested_fix": "Synthetic fix",
            "github_issue_body": "Synthetic draft",
            "fix_confidence": 0.8,
        },
    ]
    send = AsyncMock(
        side_effect=[
            GenerateContentResponse.model_validate(
                {"candidates": [{"content": {"parts": [{"text": json.dumps(output)}]}}]}
            )
            for output in responses
        ]
    )
    model = Mock(model="gemini-3.1-flash-lite", temperature=0.0, max_output_tokens=1000)
    model.client.aio.models.generate_content = send
    monkeypatch.setattr(LLMFactory, "create", lambda *_args: model)
    get_gemini_invoker.cache_clear()
    get_incident_graph.cache_clear()
    logger.addHandler(caplog.handler)
    try:
        parsed, result = await process_service.process_incident(stored)
    finally:
        logger.removeHandler(caplog.handler)
        get_gemini_invoker.cache_clear()
        get_incident_graph.cache_clear()

    assert result["rag_grounded"] is False
    assert result["historical_postmortems"][0]["postmortem_id"] == 42
    findings = process_repo.save_processed_incident.await_args.args[2]
    assert (
        findings[0].output["historical_postmortems"] == result["historical_postmortems"]
    )
    mapped = IncidentResponseMapper.to_response(parsed, result)
    assert mapped.evidence_checks == findings[0].output["evidence_checks"]
    if history_only:
        assert send.await_count == 3
        assert mapped.diagnosis_status == "insufficient_evidence"
        assert mapped.evidence_checks == ["unknown_id"]
        assert mapped.next_check and mapped.cause_code is None
        assert (
            mapped.suggested_fix
            is mapped.github_issue_body
            is mapped.fix_confidence
            is None
        )
        assert "Synthetic cause" not in str(result)
    else:
        assert mapped.diagnosis_status == "diagnosed"
        assert send.await_count == 4
    prompts = [call.kwargs["contents"] for call in send.await_args_list]
    assert "Synthetic checkout timeout" in prompts[0]
    assert "Past evidence:" in prompts[1]
    assert "Verified prior resolution: Restored an earlier release." in prompts[1]
    assert "[REDACTED]" in prompts[0] and "[REDACTED]" in prompts[1]
    visible = (
        stored_input
        + str(send.await_args_list)
        + str(result)
        + str(parsed.stack_trace)
        + caplog.text
    )
    for canary in (EMAIL, PASSWORD, TOKEN, PHONE, SUBMIT):
        assert canary not in visible


@pytest.mark.parametrize(
    ("original", "expected"),
    [
        (
            '{"api_key": "demo value", "detail": "timeout"}',
            '{"api_key": "[REDACTED]", "detail": "timeout"}',
        ),
        ("AWS_SECRET_ACCESS_KEY=demo-credential", "AWS_SECRET_ACCESS_KEY=[REDACTED]"),
        ("Cookie: session=demo; csrf=demo", "Cookie: [REDACTED]"),
        (
            "postgresql://username:credential@localhost:5432/db",
            "postgresql://[REDACTED]@localhost:5432/db",
        ),
        (
            "Error on 2026-12-29 at 14:00, localhost:8002",
            "Error on 2026-12-29 at 14:00, localhost:8002",
        ),
    ],
)
def test_redaction_preserves_diagnostics_and_can_be_applied_twice(original, expected):
    assert redact_text(original) == expected
    assert redact_text(expected) == expected


async def test_submission_replay_contract(api):
    client, _, _ = api
    headers = {**SUBMIT_HEADER, "Idempotency-Key": "delivery-a"}
    body = {"raw_payload": "synthetic timeout", "source": "webhook"}
    first = await client.post(INCIDENT, headers=headers, json=body)
    replay = await client.post(INCIDENT, headers=headers, json=body)
    conflict = await client.post(
        INCIDENT, headers=headers, json={**body, "raw_payload": "synthetic disconnect"}
    )
    assert first.status_code == replay.status_code == 200
    assert first.json()["id"] == replay.json()["id"]
    assert first.json()["delivery_key"] == headers["Idempotency-Key"]
    assert conflict.status_code == 409


@pytest.mark.parametrize(
    "keys", [[SUBMIT], [""], ["key" * 43], ["legacy:1"], ["key-a", "key-b"], ["a,b"]]
)
async def test_invalid_delivery_keys_stay_out_of_errors_and_storage(api, keys):
    client, repo, _ = api
    response = await client.post(
        INCIDENT,
        headers=[*SUBMIT_HEADER.items(), *(("Idempotency-Key", key) for key in keys)],
        json={"raw_payload": "synthetic timeout"},
    )
    assert response.status_code == 422
    assert repo.delivery_call_count == 0
    assert all(key not in response.text for key in keys if key)


async def test_process_accepts_job_and_returns_status_url(api):
    client, _, process_repo = api
    process_repo.get_job_status.return_value = ("queued", None)

    response = await client.post(PROCESS, headers=REVIEW_HEADER)

    assert response.status_code == 202
    assert response.headers["Location"] == f"{INCIDENT}/1/status"
    assert response.json() == {
        "incident_id": 1,
        "status": "queued",
        "status_url": f"{INCIDENT}/1/status",
        "parsed_incident_id": None,
    }
    process_repo.get_job_status.assert_awaited_once_with(1, enqueue=True)


async def test_reviewer_retry_requeues_recoverable_job(api):
    client, _, process_repo = api
    process_repo.retry_failed_job.return_value = True

    result = await client.post(f"{INCIDENT}/1/retry", headers=REVIEW_HEADER)

    assert result.status_code == 202
    assert result.headers["Location"] == STATUS
    assert result.json()["status"] == "queued"
    process_repo.retry_failed_job.assert_awaited_once_with(1)
