from sqlalchemy import and_, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.interface.incident_process_interface import IIncidentProcessInterface
from app.models.agent_finding import AgentFinding
from app.models.parsed_incident import ParsedIncident
from app.models.raw_incident import RawIncident


class IncidentProcessRepository(IIncidentProcessInterface):
    def __init__(self, db: AsyncSession):
        self.db = db

    async def rollback(self) -> None:
        await self.db.rollback()

    async def get_job_status(
        self, incident_id: int, *, enqueue: bool = False
    ) -> tuple[str, int | None] | None:
        status_query = (
            select(RawIncident.status, ParsedIncident.id)
            .outerjoin(
                ParsedIncident,
                and_(
                    ParsedIncident.raw_incident_id == RawIncident.id,
                    RawIncident.status == "completed",
                ),
            )
            .where(RawIncident.id == incident_id)
        )
        async with self.db.begin():
            if enqueue:
                # PostgreSQL rechecks this predicate after a concurrent update.
                await self.db.execute(
                    update(RawIncident)
                    .where(
                        RawIncident.id == incident_id, RawIncident.status == "pending"
                    )
                    .values(status="queued", available_at=func.now())
                )

            result = await self.db.execute(status_query)
            return result.tuples().one_or_none()

    async def save_processed_incident(
        self,
        raw: RawIncident,
        parsed: ParsedIncident,
        findings: list[AgentFinding],
    ) -> ParsedIncident:
        self.db.add(parsed)
        for f in findings:
            self.db.add(f)
        raw.status = "completed"
        await self.db.flush()
        await self.db.refresh(parsed)
        await self.db.commit()
        return parsed
