from io import StringIO
from pathlib import Path
from unittest.mock import Mock

import pytest
from alembic.config import Config
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from alembic import command
from app.core.exception import EmbeddingServiceError, RetrievalServiceError
from app.core.logger import logger
from app.core.settings import settings
from app.models.postmortem import Postmortem
from app.service import embedding_service
from app.service.retrieval_service import RetrievalService
from evaluation.capture import CaptureError, digest_json
from evaluation.live import seed_inventory, snapshot
from script import seed_postmortems


def vector(*coordinates):
    return [*coordinates, *([0.0] * (768 - len(coordinates)))]


def test_bge_embedding_requires_768_dimensions(monkeypatch):
    model = Mock()
    model.embed_query.side_effect = [[0.0] * 767, vector(1.0)]
    monkeypatch.setattr(embedding_service, "get_embedding_model", lambda: model)
    embeddings = embedding_service.EmbeddingService()
    with pytest.raises(EmbeddingServiceError, match="768-dimensional embedding"):
        embeddings.embed_text("synthetic incident")
    assert len(embeddings.embed_text("synthetic incident")) == 768


def test_programmatic_migrations_preserve_application_logging(monkeypatch, caplog):
    monkeypatch.setattr(settings, "database_url", "postgresql://localhost/offline")
    config = Config("alembic.ini", output_buffer=StringIO())
    logger.addHandler(caplog.handler)
    try:
        command.upgrade(config, "fe34ad840c19:1cc3c37a4cb1", sql=True)
        logger.error("Synthetic event after upgrade")
        command.downgrade(config, "1cc3c37a4cb1:fe34ad840c19", sql=True)
        logger.error("Synthetic event after downgrade")
    finally:
        logger.removeHandler(caplog.handler)

    assert "Synthetic event after upgrade" in caplog.messages
    assert "Synthetic event after downgrade" in caplog.messages


@pytest.fixture
async def history(postgresql_database):
    engine, schema = postgresql_database
    config = Config("alembic.ini")
    command.upgrade(config, "fe34ad840c19")
    curated = seed_postmortems.load_postmortems()[0]
    with engine.begin() as db:
        legacy_id = db.scalar(
            text("""
                INSERT INTO postmortems (service_name, error_type, summary, embedding)
                VALUES (:service_name, :error_type, :summary, CAST(:embedding AS vector))
                RETURNING id
            """),
            {**curated, "embedding": str(vector(1.0))},
        )
    async_engine = create_async_engine(
        engine.url.set(drivername="postgresql+asyncpg"),
        connect_args={"server_settings": {"search_path": f"{schema},public"}},
    )
    try:
        yield engine, config, async_sessionmaker(async_engine), legacy_id
    finally:
        await async_engine.dispose()


async def test_seed_upgrades_existing_history_without_changing_ids(
    history, monkeypatch
):
    engine, config, sessions, legacy_id = history
    command.upgrade(config, "head")
    embeddings = Mock()
    embeddings.embed_text.return_value = vector(0.0, 1.0)
    monkeypatch.setattr(seed_postmortems, "get_embedding_service", lambda: embeddings)

    assert await seed_postmortems.seed_postmortems(sessions) == 14
    assert await seed_postmortems.seed_postmortems(sessions) == 0
    assert embeddings.embed_text.call_count == 14
    with engine.connect() as db:
        before = db.execute(
            text("SELECT id, vector_dims(embedding) FROM postmortems ORDER BY id")
        ).all()
        assert len(before) == 15
        assert all(dimensions == 768 for _, dimensions in before)
        baseline_digest = digest_json(
            [
                tuple(row)
                for row in db.execute(
                    text("""
                        SELECT id, service_name, error_type, summary, CAST(embedding AS varchar)
                        FROM postmortems ORDER BY id
                    """)
                )
            ]
        )
    async with sessions() as db:
        legacy = await db.get(Postmortem, legacy_id)
        assert legacy is not None
        expected = seed_postmortems.load_postmortems()[0].get("verified_resolution")
        assert expected and legacy.verified_resolution == expected

    allowed = seed_inventory(Path(__file__).resolve().parents[1])
    async with sessions() as db:
        assert await snapshot(db, allowed) == baseline_digest

    with engine.begin() as db:
        db.execute(text("UPDATE postmortems SET verified_resolution = NULL"))
    async with sessions() as db:
        with pytest.raises(CaptureError, match="matching seed metadata"):
            await snapshot(db, allowed)

    command.downgrade(config, "fe34ad840c19")
    with engine.connect() as db:
        assert (
            db.execute(
                text("SELECT id, vector_dims(embedding) FROM postmortems ORDER BY id")
            ).all()
            == before
        )


async def test_exact_history_distances_absence_and_resolution_scope(history):
    _, config, sessions, legacy_id = history
    command.upgrade(config, "head")
    async with sessions.begin() as db:
        legacy = (await db.scalars(select(Postmortem))).one()
        assert legacy.verified_resolution is None
        legacy.verified_resolution = (
            "Fixed by adding validation. owner=ops@example.test"
        )
        db.add_all(
            [
                Postmortem(
                    service_name=legacy.service_name,
                    error_type=legacy.error_type,
                    summary="Unverified historical report. Suggested fix: increase retries.",
                    embedding=vector(0.8, 0.6),
                ),
                Postmortem(
                    service_name=legacy.service_name,
                    error_type=legacy.error_type,
                    summary="Another report at the same distance.",
                    embedding=vector(0.8, 0.6),
                ),
                Postmortem(
                    service_name=legacy.service_name,
                    error_type=legacy.error_type,
                    summary="Outside the strict distance threshold.",
                    embedding=vector(0.6, 0.8),
                ),
            ]
        )

    retrieval = RetrievalService(sessions)
    matching = {
        "service_name": "inventoryservice",
        "error_type": "NullPointerException",
    }
    query = vector(1.0)
    hits = await retrieval.find_similar_postmortems(query, **matching)
    assert [hit["distance"] for hit in hits] == pytest.approx([0.0, 0.2])
    assert hits[0]["postmortem_id"] == legacy_id
    assert hits[0]["verified_resolution"] == "Fixed by adding validation. [REDACTED]"
    assert hits[1]["summary"].startswith("Unverified historical report.")
    assert hits[1]["verified_resolution"] is None
    unrelated = await retrieval.find_similar_postmortems(
        query, **(matching | {"service_name": "another-service"})
    )
    assert unrelated[0]["postmortem_id"] == legacy_id
    assert all(hit["verified_resolution"] is None for hit in unrelated)
    assert (
        await retrieval.find_similar_postmortems(vector(0.6, 0, 0.8), **matching) == []
    )
    with pytest.raises(RetrievalServiceError, match="768-dimensional query embedding"):
        await retrieval.find_similar_postmortems([1.0], **matching)
