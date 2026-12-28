from app.core.exception import DatabaseException
from app.database.database import Base, get_engine


async def init_db():
    try:
        async with get_engine().begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    except Exception as e:
        raise DatabaseException(
            message="Failed to initialize database schema", details=str(e)
        ) from e
