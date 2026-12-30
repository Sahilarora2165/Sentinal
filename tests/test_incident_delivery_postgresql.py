"""Task 12 acceptance checks against a disposable PostgreSQL database with pgvector."""

import asyncio
import os
from uuid import uuid4

import httpx
import pytest
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from alembic import command
from app.core.settings import settings
from app.database.database import get_db
from main import app

PREVIOUS_REVISION = "e13aa9d56a98"


@pytest.fixture
def database(monkeypatch):
    url = os.environ.get("SENTINEL_TEST_DATABASE_URL")
    if not url:
        pytest.skip(
            "SENTINEL_TEST_DATABASE_URL requires a disposable pgvector database"
        )

    schema = f"task12_{uuid4().hex}"
    options = f"-c search_path={schema},public"
    admin = create_engine(url)
    with admin.begin() as connection:
        connection.execute(text(f"CREATE SCHEMA {schema}"))

    engine = create_engine(url, connect_args={"options": options})
    try:
        monkeypatch.setenv("PGOPTIONS", options)
        monkeypatch.setattr(settings, "database_url", url)
        yield engine, schema
    finally:
        engine.dispose()
        with admin.begin() as connection:
            connection.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        admin.dispose()


async def test_concurrent_delivery_replay_and_key_scope(database, monkeypatch):
    engine, schema = database
    command.upgrade(Config("alembic.ini"), "head")
    async_engine = create_async_engine(
        make_url(engine.url).set(drivername="postgresql+asyncpg"),
        connect_args={"server_settings": {"search_path": f"{schema},public"}},
        pool_size=10,
    )
    sessions = async_sessionmaker(async_engine, expire_on_commit=False)

    async def get_session():
        async with sessions() as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_db, get_session)
    monkeypatch.setattr(settings, "sentinel_submitter_key", "synthetic-submit-key")
    monkeypatch.setattr(settings, "sentinel_reviewer_key", "synthetic-review-key")
    monkeypatch.setattr(app.state, "incident_rate_limit", None, raising=False)

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
            headers={"X-API-Key": "synthetic-submit-key"},
        ) as client:

            async def submit(
                key: str | None = "delivery-a",
                source: str = "webhook",
                payload: str = "synthetic timeout",
            ) -> httpx.Response:
                return await client.post(
                    "/api/v1/incident",
                    headers={"Idempotency-Key": key} if key is not None else {},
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
                assert (
                    connection.scalar(text("SELECT count(*) FROM raw_incidents")) == 5
                )
                assert (
                    connection.scalar(
                        text("SELECT raw_payload FROM raw_incidents WHERE id = :id"),
                        {"id": original_id},
                    )
                    == "synthetic timeout"
                )
    finally:
        await async_engine.dispose()


def test_populated_upgrade_preserves_records_and_enforces_parsed_constraints(database):
    engine, _ = database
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
    command.upgrade(config, "head")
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
def test_upgrade_refuses_inconsistent_parsed_rows(database, raw_ids, diagnostic):
    engine, _ = database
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
        command.upgrade(config, "head")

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
