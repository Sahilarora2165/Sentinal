from contextlib import nullcontext
from typing import TypedDict

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.constant import Constants
from app.core.exception import RetrievalServiceError
from app.core.logger import logger
from app.core.redaction import redact_text
from app.models.postmortem import Postmortem

STRICT_THRESHOLD = 0.35


class HistoricalPostmortem(TypedDict):
    postmortem_id: int
    service_name: str
    error_type: str
    summary: str
    distance: float
    verified_resolution: str | None


class RetrievalService:
    def __init__(self, db: AsyncSession | async_sessionmaker[AsyncSession]):
        self.db = db

    async def find_similar_postmortems(
        self,
        query_embedding: list[float],
        *,
        service_name: str | None,
        error_type: str | None,
    ) -> list[HistoricalPostmortem]:
        if len(query_embedding) != Constants.EMBEDDING_DIMENSIONS:
            raise RetrievalServiceError(
                f"Expected a {Constants.EMBEDDING_DIMENSIONS}-dimensional query embedding"
            )
        try:
            distance_col = Postmortem.embedding.cosine_distance(query_embedding).label(
                "distance"
            )

            stmt = (
                select(Postmortem, distance_col)
                .where(distance_col <= STRICT_THRESHOLD)
                .order_by(distance_col, Postmortem.id)
                .limit(2)
            )

            session = (
                self.db()
                if isinstance(self.db, async_sessionmaker)
                else nullcontext(self.db)
            )
            async with session as db:
                rows = (await db.execute(stmt)).all()

            service_key = (service_name or "").strip().casefold()
            error_key = (error_type or "").strip().casefold()
            return [
                {
                    "postmortem_id": pm.id,
                    "service_name": redact_text(pm.service_name),
                    "error_type": redact_text(pm.error_type),
                    "summary": redact_text(
                        pm.summary.removesuffix(f" {pm.verified_resolution}")
                        if pm.verified_resolution
                        else pm.summary
                    ),
                    "distance": float(distance),
                    "verified_resolution": (
                        redact_text(pm.verified_resolution)
                        if pm.verified_resolution
                        and service_key
                        and error_key
                        and service_key == pm.service_name.strip().casefold()
                        and error_key == pm.error_type.strip().casefold()
                        else None
                    ),
                }
                for pm, distance in rows
            ]

        except Exception as e:
            logger.error("Postmortem retrieval failed")
            raise RetrievalServiceError(
                message="Failed to retrieve similar postmortems", details=str(e)
            ) from e
