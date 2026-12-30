"""Task 13 acceptance checks against a disposable PostgreSQL database with pgvector."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from alembic import command
from app.core.settings import settings
from app.llm.llm_factory import LLMFactory
from app.service.incident_process_service import IncidentProcessService

DELIVERY_REVISION = "06d26f3a9c12"
QUEUE_REVISION = "d7f4a2b9c601"
INCIDENT = "/api/v1/incident"


async def test_concurrent_processing_queues_once_without_inference(
    postgresql_database, postgresql_incident_client, monkeypatch
):
    engine, _ = postgresql_database
    client = postgresql_incident_client
    command.upgrade(Config("alembic.ini"), "head")
    inference = AsyncMock(side_effect=AssertionError("Unexpected analysis call"))
    model = Mock(side_effect=AssertionError("Unexpected model initialization"))
    monkeypatch.setattr(IncidentProcessService, "process_incident", inference)
    monkeypatch.setattr(LLMFactory, "create", model)

    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE queue_updates (incident_id integer)"))
        connection.execute(
            text("""
            CREATE FUNCTION record_queue_update() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                INSERT INTO queue_updates (incident_id) VALUES (NEW.id);
                RETURN NEW;
            END;
            $$;
        """)
        )
        connection.execute(
            text("""
            CREATE TRIGGER record_queue_update AFTER UPDATE OF status ON raw_incidents
            FOR EACH ROW EXECUTE FUNCTION record_queue_update();
        """)
        )

    created = await client.post(
        INCIDENT,
        headers={"X-API-Key": settings.sentinel_submitter_key},
        json={"raw_payload": "Synthetic checkout timeout"},
    )
    assert created.status_code == 200
    incident_id = created.json()["id"]
    process_url = f"{INCIDENT}/{incident_id}/process"
    status_url = f"{INCIDENT}/{incident_id}/status"
    reviewer = {"X-API-Key": settings.sentinel_reviewer_key}

    pending = await client.get(status_url, headers=reviewer)
    assert pending.status_code == 200
    assert pending.json()["status"] == "pending"

    responses = await asyncio.gather(
        *(client.post(process_url, headers=reviewer) for _ in range(10))
    )
    expected = {
        "incident_id": incident_id,
        "status": "queued",
        "status_url": status_url,
        "parsed_incident_id": None,
    }
    for response in responses:
        assert response.status_code == 202
        assert response.headers["Location"] == status_url
        assert response.json() == expected

    queued = await client.get(status_url, headers=reviewer)
    assert queued.status_code == 200
    assert queued.headers["Cache-Control"] == "no-store"
    assert queued.json() == expected
    with engine.connect() as connection:
        assert connection.scalars(
            text("SELECT incident_id FROM queue_updates")
        ).all() == [incident_id]
        job = connection.execute(
            text("""
            SELECT status, available_at, attempt_count, request_budget_used,
                   claim_id, lease_expires_at, failure_code
            FROM raw_incidents
        """)
        ).one()
        assert job.status == "queued"
        assert job.available_at is not None
        assert job.attempt_count == job.request_budget_used == 0
        assert job.claim_id is job.lease_expires_at is job.failure_code is None
        assert connection.scalar(text("SELECT count(*) FROM parsed_incidents")) == 0
        assert connection.scalar(text("SELECT count(*) FROM agent_findings")) == 0

    for job_status, replay_code in (("running", 202), ("failed", 200)):
        with engine.begin() as connection:
            connection.execute(
                text("UPDATE raw_incidents SET status = :status WHERE id = :id"),
                {"status": job_status, "id": incident_id},
            )
        replay = await client.post(process_url, headers=reviewer)
        poll = await client.get(status_url, headers=reviewer)
        assert replay.status_code == replay_code
        assert poll.status_code == 200
        assert replay.json() == poll.json() == {**expected, "status": job_status}

    assert (
        await client.post(f"{INCIDENT}/999/process", headers=reviewer)
    ).status_code == 404
    assert (
        await client.get(f"{INCIDENT}/999/status", headers=reviewer)
    ).status_code == 404
    inference.assert_not_called()
    model.assert_not_called()


async def test_upgrade_preserves_previous_results_and_completed_replay(
    postgresql_database, postgresql_incident_client
):
    engine, _ = postgresql_database
    client = postgresql_incident_client
    config = Config("alembic.ini")
    command.upgrade(config, DELIVERY_REVISION)
    with engine.begin() as connection:
        connection.execute(
            text("""
            INSERT INTO raw_incidents (source, raw_payload, delivery_key, status) VALUES
                ('webhook', 'prior timeout', 'legacy:1', 'processed'),
                ('webhook', 'prior disconnect', 'legacy:2', 'pending')
        """)
        )
        parsed_id = connection.scalar(
            text("""
            INSERT INTO parsed_incidents (raw_incident_id, service_name, fingerprint)
            VALUES (1, 'checkout', 'fixture') RETURNING id
        """)
        )
        connection.execute(
            text("""
            INSERT INTO agent_findings (raw_incident_id, agent_name, output, confidence)
            VALUES (1, 'root_cause', '{"synthetic": true}', 0.9)
        """)
        )

    def snapshot():
        with engine.connect() as connection:
            return [
                connection.execute(text(statement)).all()
                for statement in (
                    (
                        "SELECT id, received_at, source, raw_payload, delivery_key, payload_digest "
                        "FROM raw_incidents ORDER BY id"
                    ),
                    "SELECT * FROM parsed_incidents ORDER BY id",
                    "SELECT * FROM agent_findings ORDER BY id",
                )
            ]

    before = snapshot()
    command.upgrade(config, QUEUE_REVISION)
    assert snapshot() == before
    with engine.connect() as connection:
        assert connection.execute(
            text("""
            SELECT status, available_at, claim_id, lease_expires_at,
                   attempt_count, request_budget_used, failure_code
            FROM raw_incidents ORDER BY id
        """)
        ).all() == [
            ("completed", None, None, None, 0, 0, None),
            ("pending", None, None, None, 0, 0, None),
        ]

    reviewer = {"X-API-Key": settings.sentinel_reviewer_key}
    status_url = f"{INCIDENT}/1/status"
    expected = {
        "incident_id": 1,
        "status": "completed",
        "status_url": status_url,
        "parsed_incident_id": parsed_id,
    }
    for _ in range(2):
        response = await client.post(f"{INCIDENT}/1/process", headers=reviewer)
        assert response.status_code == 200
        assert response.json() == expected
    poll = await client.get(status_url, headers=reviewer)
    assert poll.status_code == 200
    assert poll.json() == expected
    assert snapshot() == before

    with (
        pytest.raises(IntegrityError, match="ck_raw_incidents_failure_code"),
        engine.begin() as connection,
    ):
        connection.execute(
            text(
                "UPDATE raw_incidents SET failure_code = 'raw failure detail' WHERE id = 2"
            )
        )

    queued = await client.post(f"{INCIDENT}/2/process", headers=reviewer)
    assert queued.status_code == 202
    command.downgrade(config, DELIVERY_REVISION)
    assert snapshot() == before
    with engine.connect() as connection:
        assert connection.scalars(
            text("SELECT status FROM raw_incidents ORDER BY id")
        ).all() == ["processed", "pending"]
