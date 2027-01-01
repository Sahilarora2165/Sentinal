"""Worker acceptance checks on PostgreSQL. All model responses are synthetic."""

import asyncio
import json
import os
import sys
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from alembic.config import Config
from google.genai.errors import ClientError
from google.genai.types import GenerateContentResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from alembic import command
from app import worker as worker_module
from app.agentic_workflow.graph.incident_graph import get_incident_graph
from app.agentic_workflow.nodes import root_cause_node
from app.core.settings import settings
from app.llm.invocation import GeminiInvoker
from app.llm.llm_factory import LLMFactory
from app.llm.quota import GeminiQuota, QuotaLimits
from app.models.agent_finding import AgentFinding
from app.models.parsed_incident import ParsedIncident
from app.repository.incident_job_repository import IncidentJobRepository
from app.worker import IncidentWorker


class Clock:
    def __init__(self):
        self.now = datetime.now(UTC) + timedelta(minutes=1)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


@pytest.fixture
async def queue(postgresql_database):
    engine, schema = postgresql_database
    command.upgrade(Config("alembic.ini"), "head")
    async_engine = create_async_engine(
        engine.url.set(drivername="postgresql+asyncpg"),
        connect_args={"server_settings": {"search_path": f"{schema},public"}},
        pool_size=1,
        max_overflow=0,
        pool_timeout=2,
    )
    clock = Clock()
    repository = IncidentJobRepository(
        async_sessionmaker(async_engine, expire_on_commit=False), clock=clock
    )
    try:
        yield engine, repository, clock
    finally:
        await async_engine.dispose()


def enqueue(engine, *, eligible=True, payload="Synthetic timeout"):
    with engine.begin() as connection:
        return connection.scalar(
            text("""
            INSERT INTO raw_incidents
                (source, raw_payload, delivery_key, payload_digest, status, available_at)
            VALUES ('webhook', :payload, gen_random_uuid()::text,
                    repeat('a', 64), 'queued', :available_at)
            RETURNING id
        """),
            {
                "payload": payload,
                "available_at": datetime.now(UTC)
                + timedelta(hours=1 if not eligible else 0),
            },
        )


def read_job(engine, incident_id):
    with engine.connect() as connection:
        return connection.execute(
            text("SELECT * FROM raw_incidents WHERE id = :id"), {"id": incident_id}
        ).one()


def results(engine):
    with engine.connect() as connection:
        return (
            connection.scalars(text("SELECT fingerprint FROM parsed_incidents")).all(),
            connection.scalars(
                text("SELECT agent_name FROM agent_findings ORDER BY id")
            ).all(),
        )


@pytest.fixture
def gemini(monkeypatch, tmp_path):
    get_incident_graph.cache_clear()
    embedding = Mock()
    embedding.embed_text.return_value = [1.0] * 768
    monkeypatch.setattr(root_cause_node, "get_embedding_service", lambda: embedding)
    model = Mock(model="gemini-3.1-flash-lite", temperature=0, max_output_tokens=1000)
    send = AsyncMock()
    model.client.aio.models.generate_content = send
    monkeypatch.setattr(LLMFactory, "create", lambda *_args: model)

    def build(clock, *, rpm=30):
        return GeminiInvoker(
            GeminiQuota(tmp_path / "quota.sqlite3", QuotaLimits(rpm, 40_000, 40)),
            wall_clock=lambda: clock().timestamp(),
            jitter=lambda: 0,
        )

    yield send, build
    get_incident_graph.cache_clear()


def model_responses(
    *, extraction=None, impact="significant", incident_id=1, excerpt="Synthetic timeout"
):
    outputs = [
        json.dumps(
            {"investigation_objective": "alert_sufficient", "requested_tools": []}
            | (extraction or {"service_name": "checkout", "error_type": "Timeout"})
        ),
        json.dumps(
            {
                "diagnosis_status": "diagnosed",
                "cause_code": "dependency_timeout",
                "unresolved_contradiction": False,
                "citations": [
                    {"evidence_id": f"alert-{incident_id}", "excerpt": excerpt}
                ],
                "root_cause_hypothesis": "A dependency timed out.",
                "root_cause_confidence": 0.9,
            }
        ),
        json.dumps(
            {
                "impact": impact,
                "action": "check_dependency",
                "fix_confidence": 0.9,
                "severity_confidence": 0.9,
            }
        ),
    ]
    return [
        GenerateContentResponse.model_validate(
            {"candidates": [{"content": {"parts": [{"text": output}]}}]}
        )
        for output in outputs
    ]


async def test_later_recurring_delivery_gets_fresh_severity(queue, gemini):
    engine, repository, clock = queue
    first = enqueue(
        engine, payload="Synthetic timeout\nImpact: Minor delay without failed requests"
    )
    later = enqueue(
        engine, payload="Synthetic timeout\nImpact: Core service down for all users"
    )
    send, build = gemini
    common = {
        "service_name": "checkout",
        "environment": "prod",
        "error_type": "Timeout",
    }
    send.side_effect = [
        *model_responses(
            extraction=common | {"endpoint": "/orders/123", "occurrence_count": 1},
            impact="minor",
        ),
        *model_responses(
            extraction=common | {"endpoint": "/orders/456", "occurrence_count": 100},
            impact="unknown",
            incident_id=later,
        ),
    ]
    worker = IncidentWorker(repository, invoker=build(clock))
    assert await worker.run_once()
    assert await worker.run_once()
    assert send.await_count == 6
    assert "Recurrence count: 0\n" in send.await_args_list[1].kwargs["contents"]
    assert "Recurrence count: 1\n" in send.await_args_list[4].kwargs["contents"]
    assert "Occurrence count: 1\n" in send.await_args_list[2].kwargs["contents"]
    assert "Occurrence count: 100\n" in send.await_args_list[5].kwargs["contents"]

    with engine.connect() as connection:
        rows = connection.execute(
            text("""
                SELECT parsed.raw_incident_id, parsed.canonical_incident_id,
                       parsed.recurrence_count, finding.output->>'severity_level'
                FROM parsed_incidents AS parsed
                JOIN agent_findings AS finding USING (raw_incident_id)
                WHERE finding.agent_name = 'severity'
                ORDER BY parsed.raw_incident_id
            """)
        ).all()
    assert rows == [(first, first, 0, "P4"), (later, first, 1, "P1")]


async def test_worker_saves_rejected_unbound_plan_with_findings(queue, gemini):
    engine, repository, clock = queue
    incident_id = enqueue(engine)
    send, build = gemini
    send.side_effect = model_responses(
        extraction={
            "service_name": "checkout",
            "investigation_objective": "impact_unknown",
            "requested_tools": ["get_service_metrics"],
        }
    )
    assert await IncidentWorker(repository, invoker=build(clock)).run_once()
    with engine.connect() as connection:
        output = connection.scalar(
            text("""
                SELECT output FROM agent_findings
                WHERE raw_incident_id = :id AND agent_name = 'root_cause'
            """),
            {"id": incident_id},
        )
    assert output["investigation_route"] == "rejected"
    assert output["investigation_objective"] == "impact_unknown"
    assert (
        output["requested_tools"] == output["rejected_tools"] == ["get_service_metrics"]
    )
    assert output["executed_tools"] == output["evidence_ids"] == []


@pytest.mark.parametrize("forged", [False, True])
async def test_finding_preserves_evidence_checks_after_finalization(
    queue, gemini, forged
):
    engine, repository, clock = queue
    incident_id = enqueue(
        engine,
        payload="Synthetic timeout\nImpact: Checkout blocked for a significant cohort",
    )
    send, build = gemini
    send.side_effect = model_responses(
        incident_id=incident_id, excerpt="invented" if forged else "Synthetic timeout"
    )
    assert await IncidentWorker(repository, invoker=build(clock)).run_once()
    assert read_job(engine, incident_id).status == "completed"
    with engine.connect() as connection:
        saved = dict(
            connection.execute(
                text(
                    "SELECT agent_name, output FROM agent_findings WHERE raw_incident_id=:id"
                ),
                {"id": incident_id},
            ).all()
        )
    finding = saved["root_cause"]
    assert send.await_count == 3
    assert saved["severity"]["impact"] == "significant"
    assert saved["severity"]["severity_level"] == "P2"
    remediation = saved["remediation"]
    assert remediation["recommendation"] and remediation["verification_step"]
    if forged:
        assert finding["diagnosis_status"] == "insufficient_evidence"
        assert finding["evidence_checks"] == ["excerpt_mismatch"]
        assert finding["cause_code"] is None and finding["next_check"]
        assert finding["citations"] == [] and "invented" not in str(saved)
        assert remediation["recommendation"] == finding["next_check"]
        assert (
            remediation["suggested_fix"]
            is remediation["github_issue_title"]
            is remediation["github_issue_body"]
            is None
        )
    else:
        assert remediation["github_issue_title"].startswith("[P2]")
        assert remediation["verification_step"] in remediation["github_issue_body"]
        assert remediation["suggested_fix"] == remediation["recommendation"]
        assert finding["diagnosis_status"] == "diagnosed"
        assert finding["evidence_checks"] == ["excerpt_match"]
        assert finding["cited_evidence_ids"] == [f"alert-{incident_id}"]
        assert finding["citations"][0]["excerpt"] == "Synthetic timeout"
        assert finding["cause_code"] == "dependency_timeout"


async def test_skip_locked_and_prefer_oldest_eligible_job(queue):
    engine, repository, _ = queue
    future = enqueue(engine, eligible=False)
    oldest = enqueue(engine)
    next_id = enqueue(engine)
    last = enqueue(engine)

    with engine.begin() as connection:
        connection.execute(
            text("SELECT id FROM raw_incidents WHERE id = :id FOR UPDATE"),
            {"id": oldest},
        )
        claim = await asyncio.wait_for(repository.claim_next(), 3)
        assert claim is not None and claim.incident_id == next_id

    claim = await repository.claim_next()
    assert claim is not None and claim.incident_id == oldest
    claim = await repository.claim_next()
    assert claim is not None and claim.incident_id == last
    assert read_job(engine, future).status == "queued"


async def test_competing_workers_fence_a_stale_owner(queue, monkeypatch):
    engine, repository, clock = queue
    incident_id = enqueue(engine)
    entered = asyncio.Event()
    resume = asyncio.Event()

    async def analyze(incident_id, *_args, **_kwargs):
        if not entered.is_set():
            entered.set()
            await resume.wait()
            fingerprint = "stale"
        else:
            fingerprint = "current"
        return (
            ParsedIncident(raw_incident_id=incident_id, fingerprint=fingerprint),
            [
                AgentFinding(
                    raw_incident_id=incident_id, agent_name=fingerprint, output={}
                )
            ],
            {},
        )

    monkeypatch.setattr(worker_module, "analyze_incident", analyze)
    old = asyncio.create_task(IncidentWorker(repository).run_once())
    try:
        await asyncio.wait_for(entered.wait(), 3)
        original = read_job(engine, incident_id)
        assert original.lease_expires_at == clock() + timedelta(seconds=120)
        rival = IncidentWorker(repository)
        assert not await rival.run_once()
        clock.advance(121)
        assert await rival.run_once()
    finally:
        resume.set()
        await asyncio.wait_for(old, 3)

    job = read_job(engine, incident_id)
    assert job.status == "completed" and job.attempt_count == 2
    assert results(engine) == (["current"], ["current"])


async def test_killed_owner_preserves_budget_and_recovers(
    queue, postgresql_database, gemini
):
    engine, repository, clock = queue
    _, schema = postgresql_database
    incident_id = enqueue(engine)
    owner_code = """
import asyncio
import os
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from app.repository.incident_job_repository import IncidentJobRepository

async def own_job():
    engine = create_async_engine(os.environ["WORKER_TEST_ASYNC_URL"], connect_args={
        "server_settings": {"search_path": os.environ["WORKER_TEST_SCHEMA"] + ",public"},
    })
    repo = IncidentJobRepository(async_sessionmaker(engine, expire_on_commit=False))
    claim = await repo.claim_next()
    assert claim is not None
    for _ in range(4):
        await repo.reserve_attempt(claim, False)
    print("reservations committed", flush=True)
    await asyncio.Event().wait()

asyncio.run(own_job())
"""
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        owner_code,
        env={
            **os.environ,
            "WORKER_TEST_ASYNC_URL": engine.url.set(
                drivername="postgresql+asyncpg"
            ).render_as_string(hide_password=False),
            "WORKER_TEST_SCHEMA": schema,
        },
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        assert child.stdout is not None
        line = await asyncio.wait_for(child.stdout.readline(), 12)
        if not line and child.stderr is not None:
            pytest.fail((await child.stderr.read()).decode())
        assert line.strip() == b"reservations committed"
    finally:
        if child.returncode is None:
            child.kill()
        await asyncio.wait_for(child.wait(), 3)
    assert child.returncode == -9
    assert read_job(engine, incident_id).request_budget_used == 4

    send, build = gemini
    send.side_effect = model_responses()
    worker = IncidentWorker(repository, invoker=build(clock))
    assert not await worker.run_once()
    clock.advance(121)
    assert await worker.run_once()

    send.assert_awaited_once()
    job = read_job(engine, incident_id)
    assert (
        job.status,
        job.attempt_count,
        job.request_budget_used,
        job.failure_code,
    ) == ("failed", 2, 5, "analysis_budget")
    assert not await worker.run_once()
    assert results(engine) == ([], [])


async def test_second_expired_lease_stops_recovery(queue):
    engine, repository, clock = queue
    incident_id = enqueue(engine)
    first = await repository.claim_next()
    assert first is not None
    clock.advance(121)
    second = await repository.claim_next()
    assert second is not None and second.claim_id != first.claim_id
    clock.advance(121)
    assert await repository.claim_next() is None
    job = read_job(engine, incident_id)
    assert (job.status, job.attempt_count, job.failure_code) == (
        "failed",
        2,
        "lease_exhausted",
    )


async def test_quota_pauses_preserve_completed_stages(queue, gemini):
    engine, repository, clock = queue
    incident_id = enqueue(engine)
    send, build = gemini
    send.side_effect = model_responses()
    worker = IncidentWorker(repository, invoker=build(clock, rpm=1))

    for attempts in range(1, 3):
        assert await worker.run_once()
        job = read_job(engine, incident_id)
        assert job.status == "queued" and job.failure_code is None
        assert job.available_at == clock() + timedelta(seconds=60)
        assert job.attempt_count == 1
        assert (
            job.deferral_count
            == job.request_budget_used
            == len(job.stage_checkpoints)
            == attempts
        )
        assert send.await_count == attempts
        assert not await worker.run_once()
        clock.advance(61)

    assert await worker.run_once()
    job = read_job(engine, incident_id)
    assert (
        job.status,
        job.deferral_count,
        job.request_budget_used,
        job.attempt_count,
    ) == ("completed", 2, 3, 1)
    assert send.await_count == 3
    assert job.stage_checkpoints == []
    assert len(results(engine)[0]) == 1


async def test_quota_resume_preserves_recurrence_seen_at_diagnosis(queue, gemini):
    engine, repository, clock = queue
    incident_id = enqueue(engine)
    fields = {
        "service_name": "checkout",
        "environment": "prod",
        "error_type": "Timeout",
        "endpoint": "/orders/123",
    }
    send, build = gemini
    send.side_effect = model_responses(extraction=fields)
    worker = IncidentWorker(repository, invoker=build(clock, rpm=2))

    assert await worker.run_once()
    paused = read_job(engine, incident_id)
    assert paused.status == "queued"
    assert paused.stage_checkpoints[-1]["recurrence_count"] == 0

    other_id = enqueue(engine)
    other_claim = await repository.claim_next()
    assert other_claim is not None and other_claim.incident_id == other_id
    assert await repository.finalize(
        other_claim,
        ParsedIncident(raw_incident_id=other_id, fingerprint="synthetic", **fields),
        [],
    )

    clock.advance(61)
    assert await worker.run_once()
    assert read_job(engine, incident_id).status == "completed"
    assert send.await_count == 3
    with engine.connect() as db:
        assert (
            db.scalar(
                text(
                    "SELECT recurrence_count FROM parsed_incidents WHERE raw_incident_id = :id"
                ),
                {"id": incident_id},
            )
            == 1
        )


async def test_provider_quota_deferral_does_not_reset_the_transient_retry(
    queue, gemini
):
    engine, repository, clock = queue
    incident_id = enqueue(engine)
    send, build = gemini
    send.side_effect = ClientError(
        429,
        {"error": {"message": "Synthetic quota rejection"}},
        response=httpx.Response(429, headers={"Retry-After": "300"}),
    )
    worker = IncidentWorker(repository, invoker=build(clock))
    assert await worker.run_once()
    paused = read_job(engine, incident_id)
    assert paused.status == "queued"
    assert paused.provider_retry_used
    assert paused.request_budget_used == paused.deferral_count == 1

    clock.advance(301)
    assert await worker.run_once()
    failed = read_job(engine, incident_id)
    assert (failed.status, failed.failure_code, failed.request_budget_used) == (
        "failed",
        "provider_quota_exhausted",
        2,
    )
    assert not await worker.run_once()
    assert send.await_count == 2


async def test_permanent_provider_error_cannot_loop(
    queue, gemini, postgresql_incident_client
):
    engine, repository, clock = queue
    incident_id = enqueue(engine)
    send, build = gemini
    send.side_effect = ClientError(
        400, {"error": {"message": "Synthetic invalid request"}}
    )
    worker = IncidentWorker(repository, invoker=build(clock))
    assert await worker.run_once()
    failed = read_job(engine, incident_id)
    assert (failed.status, failed.failure_code, failed.request_budget_used) == (
        "failed",
        "analysis_failed",
        1,
    )
    client = postgresql_incident_client
    path = f"/api/v1/incident/{incident_id}/retry"
    assert (await client.post(path)).status_code == 401
    assert (
        await client.post(path, headers={"X-API-Key": settings.sentinel_submitter_key})
    ).status_code == 403
    assert (
        await client.post(path, headers={"X-API-Key": settings.sentinel_reviewer_key})
    ).status_code == 409
    assert not await worker.run_once()
    send.assert_awaited_once()


async def test_failed_save_is_atomic_and_reviewer_retry_reuses_progress(
    queue, gemini, postgresql_incident_client
):
    engine, repository, clock = queue
    incident_id = enqueue(engine)
    send, build = gemini
    send.side_effect = model_responses()
    with engine.begin() as connection:
        connection.execute(
            text("""
            CREATE FUNCTION fail_one_finding() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF NEW.agent_name = 'severity' THEN RAISE EXCEPTION 'synthetic save failure'; END IF;
                RETURN NEW;
            END;
            $$;
        """)
        )
        connection.execute(
            text("""
            CREATE TRIGGER fail_one_finding BEFORE INSERT ON agent_findings
            FOR EACH ROW EXECUTE FUNCTION fail_one_finding();
        """)
        )

    worker = IncidentWorker(repository, invoker=build(clock))
    assert await worker.run_once()
    job = read_job(engine, incident_id)
    assert (job.status, job.failure_code, job.request_budget_used) == (
        "failed",
        "save_failed",
        3,
    )
    assert len(job.stage_checkpoints) == 3
    assert results(engine) == ([], [])

    with engine.begin() as connection:
        connection.execute(text("DROP TRIGGER fail_one_finding ON agent_findings"))

    client = postgresql_incident_client
    path = f"/api/v1/incident/{incident_id}/retry"
    reviewer = {"X-API-Key": settings.sentinel_reviewer_key}
    retries = await asyncio.gather(
        client.post(path, headers=reviewer), client.post(path, headers=reviewer)
    )
    assert sorted(response.status_code for response in retries) == [202, 409]
    replay = next(response for response in retries if response.status_code == 202)
    assert replay.headers["Location"] == f"/api/v1/incident/{incident_id}/status"
    assert (
        await client.post("/api/v1/incident/999/retry", headers=reviewer)
    ).status_code == 404

    assert await worker.run_once()
    job = read_job(engine, incident_id)
    assert (job.status, job.attempt_count, job.request_budget_used) == (
        "completed",
        2,
        3,
    )
    assert len(results(engine)[0]) == 1
    assert sorted(results(engine)[1]) == ["remediation", "root_cause", "severity"]
    assert send.await_count == 3


async def test_active_analysis_deadline_releases_the_job(queue, gemini, monkeypatch):
    engine, repository, clock = queue
    incident_id = enqueue(engine)
    send, build = gemini
    reached_provider = asyncio.Event()

    async def block_provider(**_kwargs):
        reached_provider.set()
        await asyncio.Event().wait()

    send.side_effect = block_provider
    monkeypatch.setattr("app.service.incident_process_service.JOB_DEADLINE", 1.0)
    worker = IncidentWorker(repository, invoker=build(clock))
    assert await asyncio.wait_for(worker.run_once(), 3)
    assert reached_provider.is_set()
    job = read_job(engine, incident_id)
    assert (job.status, job.failure_code, job.request_budget_used) == (
        "failed",
        "analysis_timeout",
        1,
    )
    assert job.claim_id is job.lease_expires_at is None
    assert results(engine) == ([], [])


def test_worker_migration_preserves_jobs_already_queued(postgresql_database):
    engine, _ = postgresql_database
    config = Config("alembic.ini")
    command.upgrade(config, "d7f4a2b9c601")
    incident_id = enqueue(engine)
    prior = read_job(engine, incident_id)

    command.upgrade(config, "c21a69b7f408")
    upgraded = read_job(engine, incident_id)
    assert (upgraded.status, upgraded.available_at, upgraded.delivery_key) == (
        prior.status,
        prior.available_at,
        prior.delivery_key,
    )
    assert upgraded.deferral_count == 0
    assert not upgraded.provider_retry_used
    assert upgraded.stage_checkpoints == []

    command.downgrade(config, "d7f4a2b9c601")
    assert read_job(engine, incident_id) == prior


async def test_deadline_cancels_waiting_for_slow_local_embedding(
    queue, gemini, monkeypatch
):
    from threading import Event

    engine, repository, clock = queue
    incident_id = enqueue(engine)
    send, build = gemini
    send.side_effect = model_responses()
    started = Event()
    release = Event()

    def block_embedding(_text):
        started.set()
        release.wait(4)
        return [1.0] * 768

    embedding = Mock()
    embedding.embed_text.side_effect = block_embedding
    monkeypatch.setattr(root_cause_node, "get_embedding_service", lambda: embedding)
    monkeypatch.setattr("app.service.incident_process_service.JOB_DEADLINE", 1.0)

    worker = IncidentWorker(repository, invoker=build(clock))
    try:
        assert await asyncio.wait_for(worker.run_once(), 3)
        assert started.is_set()
    finally:
        release.set()

    send.assert_awaited_once()
    job = read_job(engine, incident_id)
    assert (job.status, job.failure_code, job.request_budget_used) == (
        "failed",
        "analysis_timeout",
        1,
    )
    assert results(engine) == ([], [])


def bind_telemetry(monkeypatch, directory, incident_id):
    monkeypatch.setattr(settings, "sentinel_investigation_dir", str(directory))
    fields = {
        "service": "checkout",
        "environment": "prod",
        "timestamp": "2026-12-01T00:00:00Z",
        "source": "synthetic",
    }
    path = directory / f"{incident_id}.json"
    path.write_text(
        json.dumps(
            {
                "scope": {
                    "fixture_id": "local-25",
                    "service": fields["service"],
                    "environment": fields["environment"],
                    "incident_at": fields["timestamp"],
                },
                "fixture": {
                    "case_id": "local-25",
                    "records": [
                        fields
                        | {
                            "kind": "log",
                            "level": "error",
                            "message": "Synthetic timeout",
                            "evidence_id": "log-25",
                        }
                    ],
                },
            }
        )
    )
    return path


def follow_up_response(tool="search_logs"):
    return GenerateContentResponse.model_validate(
        {"candidates": [{"content": {"parts": [{"text": json.dumps({"tool": tool})}]}}]}
    )


def saved_investigation(engine):
    with engine.connect() as db:
        return db.scalar(
            text("SELECT output FROM agent_findings WHERE agent_name='root_cause'")
        )


async def test_worker_uses_one_follow_up_and_releases_db_during_inference(
    queue, gemini, monkeypatch, tmp_path
):
    engine, repository, clock = queue
    incident_id = enqueue(engine)
    bind_telemetry(monkeypatch, tmp_path, incident_id)
    send, build = gemini
    initial, diagnosis, severity = model_responses(
        extraction={
            "requested_tools": ["get_service_metrics", "list_deployments"],
            "investigation_objective": "cause_unknown",
        }
    )
    replies = iter([initial, follow_up_response(), diagnosis, severity])

    async def respond(**kwargs):
        # The worker pool has capacity one, so a retained connection blocks this query.
        async with repository.sessions() as db:
            assert await db.scalar(text("SELECT 1")) == 1
        return next(replies)

    send.side_effect = respond
    assert await IncidentWorker(repository, invoker=build(clock)).run_once()
    job = read_job(engine, incident_id)
    assert (job.status, job.request_budget_used, send.await_count) == (
        "completed",
        4,
        4,
    )
    finding = saved_investigation(engine)
    assert finding["executed_tools"] == [
        "get_service_metrics",
        "list_deployments",
        "search_logs",
    ]
    assert finding["evidence_ids"] == ["log-25"]
    assert finding["follow_up_reason"] == "empty"
    assert finding["stop_reason"] == "tool_limit"
    assert "log-25" in send.await_args_list[2].kwargs["contents"]


async def test_restart_after_planner_reuses_reads_and_finishes_with_one_retry(
    queue, gemini, monkeypatch, tmp_path
):
    from app.mcp_client.investigation_mcp_client import InvestigationClient

    engine, repository, clock = queue
    incident_id = enqueue(engine)
    bind_telemetry(monkeypatch, tmp_path, incident_id)
    send, build = gemini
    extraction, diagnosis, severity = model_responses(
        extraction={"requested_tools": ["get_service_metrics", "list_deployments"]}
    )
    send.side_effect = [
        extraction,
        follow_up_response(),
        httpx.ReadTimeout("synthetic"),
        diagnosis,
        severity,
    ]
    assert await IncidentWorker(repository, invoker=build(clock, rpm=2)).run_once()
    paused = read_job(engine, incident_id)
    assert paused.status == "queued" and paused.request_budget_used == 2
    reads = paused.stage_checkpoints[0]["investigation"]
    assert reads["stop_reason"] == "tool_limit"
    assert reads["executed"] == [
        "get_service_metrics",
        "list_deployments",
        "search_logs",
    ]
    assert "fixture" not in reads
    call = AsyncMock(side_effect=AssertionError("Replayed a completed tool"))
    monkeypatch.setattr(InvestigationClient, "call", call)
    clock.advance(61)
    assert await IncidentWorker(repository, invoker=build(clock)).run_once()
    job = read_job(engine, incident_id)
    assert (job.status, job.request_budget_used, job.provider_retry_used) == (
        "completed",
        5,
        True,
    )
    assert send.await_count == 5 and job.stage_checkpoints == []
    assert saved_investigation(engine)["evidence_ids"] == ["log-25"]
    call.assert_not_awaited()


async def test_crash_during_first_read_does_not_repeat_dispatch(
    queue, gemini, monkeypatch, tmp_path
):
    from app.mcp_client.investigation_mcp_client import InvestigationClient

    engine, repository, clock = queue
    incident_id = enqueue(engine)
    bind_telemetry(monkeypatch, tmp_path, incident_id)
    send, build = gemini
    extraction, diagnosis, severity = model_responses(
        extraction={"requested_tools": ["get_service_metrics", "list_deployments"]}
    )
    send.side_effect = [extraction, follow_up_response(), diagnosis, severity]
    original = InvestigationClient.call
    calls = []
    dispatched = asyncio.Event()

    async def interrupt(self, payload):
        calls.append(payload["tool"])
        result = await original(self, payload)
        if len(calls) == 1:
            dispatched.set()
            await asyncio.Event().wait()
        return result

    monkeypatch.setattr(InvestigationClient, "call", interrupt)
    owner = asyncio.create_task(
        IncidentWorker(repository, invoker=build(clock)).run_once()
    )
    try:
        await asyncio.wait_for(dispatched.wait(), 12)
    finally:
        owner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await owner
    crashed = read_job(engine, incident_id)
    assert crashed.request_budget_used == len(crashed.stage_checkpoints) == 1
    assert (
        crashed.stage_checkpoints[0]["investigation"]["results"][0]["tool"]
        == "get_service_metrics"
    )
    clock.advance(121)
    assert await IncidentWorker(repository, invoker=build(clock)).run_once()
    job = read_job(engine, incident_id)
    assert (job.status, job.attempt_count, job.request_budget_used) == (
        "completed",
        2,
        4,
    )
    assert send.await_count == 4
    assert calls == ["get_service_metrics", "list_deployments", "search_logs"]
    finding = saved_investigation(engine)
    assert finding["follow_up_reason"] == "failed"
    assert finding["tool_statuses"]["get_service_metrics"] == "unavailable"
    assert finding["evidence_ids"] == ["log-25"]


async def test_failed_tools_fall_back_to_explicit_abstention(
    queue, gemini, monkeypatch, tmp_path
):
    engine, repository, clock = queue
    incident_id = enqueue(engine)
    path = bind_telemetry(monkeypatch, tmp_path, incident_id)
    path.write_text(json.dumps(json.loads(path.read_text()) | {"fixture": None}))
    send, build = gemini
    extraction, _, severity = model_responses(
        extraction={"requested_tools": ["list_deployments"]}
    )
    abstain = GenerateContentResponse.model_validate(
        {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": json.dumps(
                                    {
                                        "diagnosis_status": "insufficient_evidence",
                                        "unresolved_contradiction": False,
                                    }
                                )
                            }
                        ]
                    }
                }
            ]
        }
    )
    send.side_effect = [extraction, follow_up_response(), abstain, severity]
    assert await IncidentWorker(repository, invoker=build(clock)).run_once()
    finding = saved_investigation(engine)
    assert finding["follow_up_reason"] == "failed"
    assert finding["tool_statuses"] == {
        "list_deployments": "unavailable",
        "search_logs": "unavailable",
    }
    assert (
        finding["diagnosis_status"] == "insufficient_evidence" and finding["next_check"]
    )
    assert finding["cause_code"] is None and send.await_count == 4


async def test_lost_attempts_leave_room_for_diagnosis_and_triage_only(
    queue, gemini, monkeypatch, tmp_path
):
    engine, repository, clock = queue
    incident_id = enqueue(engine)
    bind_telemetry(monkeypatch, tmp_path, incident_id)
    lost = await repository.claim_next()
    assert lost
    await repository.reserve_attempt(lost, False)
    await repository.reserve_attempt(lost, True)
    clock.advance(121)
    send, build = gemini
    send.side_effect = model_responses(
        extraction={"requested_tools": ["list_deployments"]}
    )
    assert await IncidentWorker(repository, invoker=build(clock)).run_once()
    job = read_job(engine, incident_id)
    assert (job.status, job.request_budget_used, send.await_count) == (
        "completed",
        5,
        3,
    )
    assert saved_investigation(engine)["stop_reason"] == "call_limit"


async def test_optional_planner_retry_preserves_last_two_attempts(
    queue, gemini, monkeypatch, tmp_path
):
    engine, repository, clock = queue
    incident_id = enqueue(engine)
    bind_telemetry(monkeypatch, tmp_path, incident_id)
    lost = await repository.claim_next()
    assert lost
    await repository.reserve_attempt(lost, False)
    clock.advance(121)
    send, build = gemini
    extraction, diagnosis, severity = model_responses(
        extraction={"requested_tools": ["list_deployments"]}
    )
    send.side_effect = [extraction, httpx.ReadTimeout("synthetic"), diagnosis, severity]
    assert await IncidentWorker(repository, invoker=build(clock)).run_once()
    job = read_job(engine, incident_id)
    assert (job.status, job.request_budget_used, send.await_count) == (
        "completed",
        5,
        4,
    )
    assert saved_investigation(engine)["stop_reason"] == "planner_failed"


@pytest.mark.parametrize("change_binding", [False, True])
async def test_restart_after_extraction_checks_binding_before_reusing_observations(
    queue, gemini, monkeypatch, tmp_path, change_binding
):
    from app.mcp_client.investigation_mcp_client import InvestigationClient

    engine, repository, clock = queue
    incident_id = enqueue(engine)
    path = bind_telemetry(monkeypatch, tmp_path, incident_id)
    send, build = gemini
    send.side_effect = model_responses(extraction={"requested_tools": ["search_logs"]})
    assert await IncidentWorker(repository, invoker=build(clock, rpm=1)).run_once()
    paused = read_job(engine, incident_id)
    assert paused.status == "queued" and paused.request_budget_used == 1
    assert (
        paused.stage_checkpoints[0]["investigation"]["stop_reason"]
        == "observations_received"
    )
    if change_binding:
        data = json.loads(path.read_text())
        data["scope"]["service"] = "unrelated"
        path.write_text(json.dumps(data))
    call = AsyncMock(side_effect=AssertionError("Duplicate read"))
    monkeypatch.setattr(InvestigationClient, "call", call)
    clock.advance(61)
    assert await IncidentWorker(repository, invoker=build(clock)).run_once()
    job = read_job(engine, incident_id)
    call.assert_not_awaited()
    if change_binding:
        assert (job.status, send.await_count) == ("failed", 1)
        assert results(engine) == ([], [])
    else:
        assert (job.status, send.await_count) == ("completed", 3)
        assert "log-25" in send.await_args_list[1].kwargs["contents"]
        assert saved_investigation(engine)["executed_tools"] == ["search_logs"]
