from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.interface.incident_interface import IIncidentInterface
from app.models.raw_incident import RawIncident


class IncidentRepository(IIncidentInterface):
    def __init__(self, db: AsyncSession):
        self.db = db

    async def insert_or_get_delivery(
        self, *, raw_payload: str, source: str, delivery_key: str, payload_digest: str
    ) -> RawIncident:
        statement = (
            insert(RawIncident)
            .values(
                raw_payload=raw_payload,
                source=source,
                delivery_key=delivery_key,
                payload_digest=payload_digest,
            )
            .on_conflict_do_nothing(constraint="uq_raw_incidents_source_delivery_key")
            .returning(RawIncident)
        )

        async with self.db.begin():
            result = await self.db.execute(statement)
            inserted = result.scalar_one_or_none()
            if inserted is not None:
                return inserted

            # A new statement sees the winner's commit under READ COMMITTED.
            existing = await self.db.execute(
                select(RawIncident).where(
                    RawIncident.source == source,
                    RawIncident.delivery_key == delivery_key,
                )
            )
            return existing.scalar_one()
