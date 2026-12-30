"""Task 12 acceptance checks against a disposable PostgreSQL database with pgvector."""

import asyncio

import httpx
import pytest
from alembic.config import Config
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError

from alembic import command
from app.core.settings import settings

PREVIOUS_REVISION = "e13aa9d56a98"
DELIVERY_REVISION = "06d26f3a9c12"


async def test_concurrent_delivery_replay_and_key_scope(
    postgresql_database, postgresql_incident_client
):
    engine, _ = postgresql_database
    client = postgresql_incident_client
    command.upgrade(Config("alembic.ini"), "head")

    async def submit(
        key: str | None = "delivery-a",
        source: str = "webhook",
        payload: str = "synthetic timeout",
    ) -> httpx.Response:
        headers = {"X-API-Key": settings.sentinel_submitter_key}
        if key is not None:
            headers["Idempotency-Key"] = key
        return await client.post(
            "/api/v1/incident",
            headers=headers,
            json={"raw_payload": payload, "source": source},
        )

    deliveries = await asyncio.gather(*(submit() for _ in range(10)))
    assert [response.status_code for response in deliveries] == [200] * 10
    assert {response.json()["delivery_key"] for response in deliveries} == {
        "delivery-a"
    }
    (original_id,) = {response.json()["id"] for response in deliveries}
    with engine.connect() as connection:
        count = connection.scalar(text("SELECT count(*) FROM raw_incidents"))
        assert count == 1

    conflict = await submit(payload="synthetic disconnect")
    assert conflict.status_code == 409
    assert "synthetic disconnect" not in conflict.text

    distinct = await asyncio.gather(
        submit(source="pager"),
        submit(key="delivery-b"),
        submit(None),
        submit(None),
    )
    assert [response.status_code for response in distinct] == [200] * 4
    other_ids = {response.json()["id"] for response in distinct}
    assert len(other_ids) == 4
    assert original_id not in other_ids

    generated_key = distinct[2].json()["delivery_key"]
    assert generated_key != distinct[3].json()["delivery_key"]
    replay = await submit(generated_key)
    assert replay.status_code == 200
    assert replay.json()["id"] == distinct[2].json()["id"]

    with engine.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM raw_incidents")) == 5
        assert (
            connection.scalar(
                text("SELECT raw_payload FROM raw_incidents WHERE id = :id"),
                {"id": original_id},
            )
            == "synthetic timeout"
        )


def test_populated_upgrade_preserves_records_and_enforces_parsed_constraints(
    postgresql_database,
):
    engine, _ = postgresql_database
    config = Config("alembic.ini")
    command.upgrade(config, PREVIOUS_REVISION)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO raw_incidents (source, raw_payload, status) VALUES "
                "('webhook', 'same payload', 'processed'), ('webhook', 'same payload', 'pending')"
            )
        )
        connection.execute(
            text(
                "INSERT INTO parsed_incidents (raw_incident_id, fingerprint) VALUES (1, 'fixture')"
            )
        )
        connection.execute(
            text(
                """INSERT INTO agent_findings (raw_incident_id, agent_name, output)
            VALUES (1, 'root_cause', '{"synthetic": true}')"""
            )
        )

    def snapshot():
        with engine.connect() as connection:
            return [
                connection.execute(text(statement)).all()
                for statement in (
                    "SELECT id, source, raw_payload, status, received_at FROM raw_incidents ORDER BY id",
                    "SELECT * FROM parsed_incidents ORDER BY id",
                    "SELECT * FROM agent_findings ORDER BY id",
                )
            ]

    before = snapshot()
    command.upgrade(config, DELIVERY_REVISION)
    assert snapshot() == before
    with engine.connect() as connection:
        assert connection.execute(
            text("SELECT delivery_key, payload_digest FROM raw_incidents ORDER BY id")
        ).all() == [("legacy:1", None), ("legacy:2", None)]

    for raw_id, constraint in (
        (1, "uq_parsed_incidents_raw_incident_id"),
        (999, "fk_parsed_incidents_raw_incident_id"),
    ):
        with (
            pytest.raises(IntegrityError, match=constraint),
            engine.begin() as connection,
        ):
            connection.execute(
                text(
                    "INSERT INTO parsed_incidents (raw_incident_id, fingerprint) VALUES (:id, 'fixture')"
                ),
                {"id": raw_id},
            )

    command.downgrade(config, PREVIOUS_REVISION)
    assert snapshot() == before
    assert "delivery_key" not in {
        column["name"] for column in sa_inspect(engine).get_columns("raw_incidents")
    }


@pytest.mark.parametrize(
    ("raw_ids", "diagnostic"),
    [
        ([1, 1], "Duplicate.*raw_incident_id 1"),
        ([999], "Orphaned.*raw_incident_id 999"),
    ],
)
def test_upgrade_refuses_inconsistent_parsed_rows(
    postgresql_database, raw_ids, diagnostic
):
    engine, _ = postgresql_database
    config = Config("alembic.ini")
    command.upgrade(config, PREVIOUS_REVISION)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO raw_incidents (source, raw_payload, status) "
                "VALUES ('webhook', 'fixture', 'pending')"
            )
        )
        connection.execute(
            text(
                "INSERT INTO parsed_incidents (raw_incident_id, fingerprint) VALUES (:id, 'fixture')"
            ),
            [{"id": raw_id} for raw_id in raw_ids],
        )

    with pytest.raises(DBAPIError, match=diagnostic):
        command.upgrade(config, DELIVERY_REVISION)

    with engine.connect() as connection:
        assert (
            connection.scalar(text("SELECT version_num FROM alembic_version"))
            == PREVIOUS_REVISION
        )
        assert (
            connection.scalars(
                text("SELECT raw_incident_id FROM parsed_incidents ORDER BY id")
            ).all()
            == raw_ids
        )

    assert "delivery_key" not in {
        column["name"] for column in sa_inspect(engine).get_columns("raw_incidents")
    }
