from functools import cache

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.core.exception import DatabaseException
from app.core.settings import settings


@cache
def get_engine():
    db_url = settings.database_url
    if not db_url.strip():
        raise DatabaseException(message="DATABASE_URL is required for PostgreSQL")

    if db_url.startswith("postgres://"):
        db_url = db_url.replace("postgres://", "postgresql://", 1)
    elif "+psycopg2" in db_url:
        db_url = db_url.replace("+psycopg2", "", 1)

    if not db_url.startswith("postgresql+asyncpg://"):
        db_url = db_url.replace("postgresql://", "postgresql+asyncpg://", 1)

    return create_async_engine(
        db_url, connect_args={"ssl": False}, hide_parameters=True
    )


@cache
def get_session_factory():
    return async_sessionmaker(
        bind=get_engine(),
        class_=AsyncSession,
        autocommit=False,
        autoflush=False,
        expire_on_commit=False,
    )


class Base(DeclarativeBase):
    pass


async def get_db():
    session_factory = get_session_factory()
    async with session_factory() as db:
        yield db
