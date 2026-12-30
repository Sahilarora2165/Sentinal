import os
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from dotenv import load_dotenv
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

load_dotenv(Path(__file__).resolve().parents[1] / ".env.test", override=True)


@pytest.fixture
def postgresql_database(monkeypatch):
    url = os.environ.get("SENTINEL_TEST_DATABASE_URL")
    if not url:
        pytest.skip(
            "SENTINEL_TEST_DATABASE_URL requires a disposable pgvector database"
        )

    from app.core.settings import settings

    schema = f"sentinel_test_{uuid4().hex}"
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


@pytest.fixture
async def postgresql_incident_client(postgresql_database, monkeypatch):
    from app.core.settings import settings
    from app.database.database import get_db
    from main import app

    engine, schema = postgresql_database
    async_engine = create_async_engine(
        engine.url.set(drivername="postgresql+asyncpg"),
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
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            yield client
    finally:
        await async_engine.dispose()
