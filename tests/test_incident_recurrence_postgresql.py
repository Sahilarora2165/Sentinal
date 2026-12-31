"""Exercise recurrence persistence against an isolated PostgreSQL schema."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from alembic import command
from app.models.agent_finding import AgentFinding
from app.models.parsed_incident import ParsedIncident
from app.models.raw_incident import RawIncident
from app.repository.incident_job_repository import IncidentJobRepository
from app.repository.incident_process_repository import IncidentProcessRepository

# The original receipt column stores timestamps without a time zone.
FIRST_RECEIPT = datetime(2026, 12, 1, 12, tzinfo=UTC).replace(tzinfo=None)


@pytest.fixture
async def queue(postgresql_database):
    engine, schema = postgresql_database
    command.upgrade(Config("alembic.ini"), "head")
    async_engine = create_async_engine(
        engine.url.set(drivername="postgresql+asyncpg"),
        connect_args={"server_settings": {"search_path": f"{schema},public"}},
        pool_size=2,
        max_overflow=0,
    )
    try:
        yield (
            engine,
            IncidentJobRepository(
                async_sessionmaker(async_engine, expire_on_commit=False)
            ),
        )
    finally:
        await async_engine.dispose()


def deliver(engine, received_at=FIRST_RECEIPT):
    with engine.begin() as connection:
        return connection.scalar(
            text("""
                INSERT INTO raw_incidents
                    (received_at, source, raw_payload, delivery_key, payload_digest,
                     status, available_at)
                VALUES (:received_at, 'webhook', 'Synthetic timeout',
                        gen_random_uuid()::text, repeat('a', 64), 'queued', now())
                RETURNING id
            """),
            {"received_at": received_at},
        )


def parsed_incident(raw_id, **overrides):
    fields = {
        "raw_incident_id": raw_id,
        "service_name": "checkout",
        "environment": "prod",
        "error_type": "TimeoutError",
        "endpoint": "/api/v1/orders/123",
        "stack_trace": "at app.checkout.Payment.charge(Payment.java:4)",
        "fingerprint": "legacy",
    }
    return ParsedIncident(**(fields | overrides))


def memberships(engine):
    with engine.connect() as connection:
        return connection.execute(
            text("""
                SELECT raw_incident_id, canonical_incident_id, recurrence_count
                FROM parsed_incidents ORDER BY raw_incident_id
            """)
        ).all()


def groups(engine):
    with engine.connect() as connection:
        return connection.execute(
            text("""
                SELECT canonical_incident_id, last_seen_at, occurrence_count
                FROM incident_recurrence_groups ORDER BY canonical_incident_id
            """)
        ).all()


async def complete(repository, raw_id, **overrides):
    claim = await repository.claim_next()
    assert claim is not None and claim.incident_id == raw_id
    assert await repository.finalize(claim, parsed_incident(raw_id, **overrides), [])
    return claim


async def test_concurrent_finalizations_share_one_group_and_replay_is_idempotent(queue):
    engine, repository = queue
    first_id = deliver(engine)
    second_id = deliver(engine, FIRST_RECEIPT + timedelta(minutes=1))
    first, second = await asyncio.gather(
        repository.claim_next(), repository.claim_next()
    )
    assert first is not None and second is not None
    assert {first.incident_id, second.incident_id} == {first_id, second_id}

    assert await asyncio.wait_for(
        asyncio.gather(
            repository.finalize(first, parsed_incident(first.incident_id), []),
            repository.finalize(
                second,
                parsed_incident(second.incident_id, endpoint="/api/v1/orders/456"),
                [],
            ),
        ),
        timeout=5,
    ) == [True, True]
    rows = memberships(engine)
    canonical = next(row.raw_incident_id for row in rows if row.recurrence_count == 0)
    assert {row.canonical_incident_id for row in rows} == {canonical}
    assert sorted(row.recurrence_count for row in rows) == [0, 1]
    assert groups(engine) == [(canonical, FIRST_RECEIPT + timedelta(minutes=1), 2)]

    assert not await repository.finalize(first, parsed_incident(first.incident_id), [])
    async with repository.sessions() as session:
        raw = await session.get(RawIncident, first_id)
        assert raw is not None
        result = await IncidentProcessRepository(session).save_processed_incident(
            raw, parsed_incident(first_id, endpoint="/elsewhere"), []
        )
        assert result.canonical_incident_id == canonical
    assert memberships(engine) == rows
    assert groups(engine) == [(canonical, FIRST_RECEIPT + timedelta(minutes=1), 2)]


@pytest.mark.parametrize(
    "different",
    [
        {"environment": "staging"},
        {"stack_trace": "at app.checkout.Payment.refund(Payment.java:4)"},
        {"service_name": "unknown"},
        {"error_type": None},
        {"environment": None},
        {"endpoint": None, "stack_trace": None},
    ],
)
async def test_incomplete_or_different_signals_do_not_merge(queue, different):
    engine, repository = queue
    first = deliver(engine)
    await complete(repository, first)
    second = deliver(engine)
    await complete(repository, second, **different)
    assert memberships(engine) == [(first, first, 0), (second, second, 0)]


async def test_rolling_window_uses_receipts_without_rewriting_old_memberships(queue):
    engine, repository = queue
    first = deliver(engine)
    await complete(repository, first)
    within = deliver(engine, FIRST_RECEIPT + timedelta(minutes=30))
    await complete(repository, within)
    extends = deliver(engine, FIRST_RECEIPT + timedelta(minutes=59))
    await complete(repository, extends)
    expired = deliver(engine, FIRST_RECEIPT + timedelta(minutes=90))
    await complete(repository, expired)
    late = deliver(engine, FIRST_RECEIPT + timedelta(minutes=10))
    await complete(repository, late)
    after_late = deliver(engine, FIRST_RECEIPT + timedelta(minutes=91))
    await complete(repository, after_late)

    assert memberships(engine) == [
        (first, first, 0),
        (within, first, 1),
        (extends, first, 2),
        (expired, expired, 0),
        (late, late, 0),
        (after_late, expired, 1),
    ]
    assert groups(engine) == [(expired, FIRST_RECEIPT + timedelta(minutes=91), 2)]


async def test_failed_finalization_rolls_back_group_increment(queue):
    engine, repository = queue
    first = deliver(engine)
    async with repository.sessions() as session:
        raw = await session.get(RawIncident, first)
        assert raw is not None
        await IncidentProcessRepository(session).save_processed_incident(
            raw, parsed_incident(first), []
        )
    next_id = deliver(engine, FIRST_RECEIPT + timedelta(minutes=1))
    claim = await repository.claim_next()
    assert claim is not None and claim.incident_id == next_id
    with pytest.raises(IntegrityError):
        await repository.finalize(
            claim,
            parsed_incident(next_id),
            [AgentFinding(raw_incident_id=-1, agent_name="synthetic", output={})],
        )

    assert memberships(engine) == [(first, first, 0)]
    assert groups(engine) == [(first, FIRST_RECEIPT, 1)]
    assert await repository.finalize(claim, parsed_incident(next_id), [])
    assert memberships(engine) == [(first, first, 0), (next_id, first, 1)]


def test_recurrence_upgrade_and_downgrade_preserve_legacy_result(postgresql_database):
    engine, _ = postgresql_database
    config = Config("alembic.ini")
    command.upgrade(config, "c21a69b7f408")
    raw_id = deliver(engine)
    with engine.begin() as connection:
        connection.execute(
            text("UPDATE raw_incidents SET status = 'completed' WHERE id = :id"),
            {"id": raw_id},
        )
        connection.execute(
            text("""
                INSERT INTO parsed_incidents (raw_incident_id, fingerprint)
                VALUES (:id, 'legacy-fingerprint')
            """),
            {"id": raw_id},
        )
        connection.execute(
            text("""
                INSERT INTO agent_findings (raw_incident_id, agent_name, output)
                VALUES (:id, 'severity', '{"severity_level": "P2"}')
            """),
            {"id": raw_id},
        )

    command.upgrade(config, "head")
    assert memberships(engine) == [(raw_id, None, None)]
    assert groups(engine) == []
    command.downgrade(config, "c21a69b7f408")
    with engine.connect() as connection:
        assert (
            connection.scalar(text("SELECT status FROM raw_incidents")) == "completed"
        )
        assert (
            connection.scalar(text("SELECT fingerprint FROM parsed_incidents"))
            == "legacy-fingerprint"
        )
        assert (
            connection.scalar(text("SELECT to_regclass('incident_recurrence_groups')"))
            is None
        )
        assert (
            connection.scalar(
                text("SELECT output->>'severity_level' FROM agent_findings")
            )
            == "P2"
        )
