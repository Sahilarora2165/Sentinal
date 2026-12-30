from contextlib import nullcontext
from typing import Any, Dict

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.exception import RetrievalServiceError
from app.core.logger import logger
from app.models.postmortem import Postmortem

STRICT_THRESHOLD = 0.35
BROAD_THRESHOLD = 0.55


class RetrievalService:
    def __init__(self, db: AsyncSession | async_sessionmaker[AsyncSession]):
        self.db = db

    async def find_similar_postmortems(
        self, query_embedding: list[float], top_k: int = 2, broad: bool = False
    ) -> list[Dict[str, Any]]:
        threshold = BROAD_THRESHOLD if broad else STRICT_THRESHOLD
        try:
            distance_col = Postmortem.embedding.cosine_distance(query_embedding).label(
                "distance"
            )

            stmt = select(Postmortem, distance_col).order_by(distance_col).limit(top_k)

            session = (
                self.db()
                if isinstance(self.db, async_sessionmaker)
                else nullcontext(self.db)
            )
            async with session as db:
                rows = (await db.execute(stmt)).all()

            relevant: Any = [
                {"postmortem": pm, "distance": float(distance)}
                for pm, distance in rows
                if distance <= threshold
            ]
            return relevant

        except Exception as e:
            logger.error("Postmortem retrieval failed")
            raise RetrievalServiceError(
                message="Failed to retrieve similar postmortems", details=str(e)
            ) from e
