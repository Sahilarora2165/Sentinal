from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.exc import NoResultFound
from sqlalchemy.ext.asyncio import AsyncSession

from app.interface.incident_process_interface import IIncidentProcessInterface
from app.models.agent_finding import AgentFinding
from app.models.parsed_incident import ParsedIncident
from app.models.raw_incident import RawIncident
from app.repository.incident_job_repository import MAX_CLAIMS, RECOVERABLE_FAILURES
from app.repository.incident_recurrence import assign_recurrence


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

    async def retry_failed_job(self, incident_id: int) -> bool | None:
        async with self.db.begin():
            retried = await self.db.scalar(
                update(RawIncident)
                .where(
                    RawIncident.id == incident_id,
                    RawIncident.status == "failed",
                    RawIncident.failure_code.in_(RECOVERABLE_FAILURES),
                    RawIncident.attempt_count < MAX_CLAIMS,
                )
                .values(
                    status="queued",
                    available_at=func.now(),
                    attempt_count=MAX_CLAIMS,
                    provider_retry_used=or_(
                        RawIncident.provider_retry_used,
                        RawIncident.failure_code == "provider_transient",
                    ),
                    failure_code=None,
                )
                .returning(RawIncident.id)
            )
            if retried is not None:
                return True
            exists = await self.db.scalar(
                select(RawIncident.id).where(RawIncident.id == incident_id)
            )
            return False if exists is not None else None

    async def save_processed_incident(
        self,
        raw: RawIncident,
        parsed: ParsedIncident,
        findings: list[AgentFinding],
    ) -> ParsedIncident:
        received_at = await self.db.scalar(
            select(RawIncident.received_at)
            .where(RawIncident.id == raw.id)
            .with_for_update(key_share=True)
        )
        if received_at is None:
            raise NoResultFound("Raw incident not found")
        existing = await self.db.scalar(
            select(ParsedIncident).where(ParsedIncident.raw_incident_id == raw.id)
        )
        if existing is not None:
            await self.db.commit()
            return existing
        await assign_recurrence(self.db, parsed, received_at)
        self.db.add(parsed)
        for f in findings:
            self.db.add(f)
        raw.status = "completed"
        await self.db.flush()
        await self.db.refresh(parsed)
        await self.db.commit()
        return parsed
