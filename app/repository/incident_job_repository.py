from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import cast
from uuid import UUID, uuid4

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.exception import SentinelException
from app.llm.invocation import MAX_JOB_ATTEMPTS, GeminiStageCheckpoint
from app.models.agent_finding import AgentFinding
from app.models.parsed_incident import ParsedIncident
from app.models.raw_incident import RawIncident
from app.repository.incident_recurrence import assign_recurrence

LEASE_DURATION = timedelta(seconds=120)
MAX_CLAIMS = 2
RECOVERABLE_FAILURES = (
    "analysis_timeout",
    "provider_transient",
    "retrieval_failed",
    "save_failed",
)


class JobLeaseLost(SentinelException):
    def __init__(self):
        super().__init__("Incident job lease is no longer active")


@dataclass(frozen=True)
class IncidentClaim:
    incident_id: int
    claim_id: UUID
    raw_payload: str
    request_budget_used: int
    provider_retry_used: bool
    checkpoints: list[GeminiStageCheckpoint]


class IncidentJobRepository:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        clock: Callable[[], datetime] | None = None,
    ):
        self.sessions = sessions
        self.clock = clock

    def _now(self):
        return func.clock_timestamp() if self.clock is None else self.clock()

    async def claim_next(self) -> IncidentClaim | None:
        while True:
            async with self.sessions.begin() as db:
                now = (
                    await db.scalar(select(func.clock_timestamp()))
                    if self.clock is None
                    else self.clock()
                )
                assert now is not None
                raw = await db.scalar(
                    select(RawIncident)
                    .where(
                        or_(
                            and_(
                                RawIncident.status == "queued",
                                RawIncident.available_at <= now,
                            ),
                            and_(
                                RawIncident.status == "running",
                                RawIncident.lease_expires_at <= now,
                            ),
                        )
                    )
                    .order_by(RawIncident.received_at, RawIncident.id)
                    .limit(1)
                    .with_for_update(skip_locked=True)
                )
                if raw is None:
                    return None
                if raw.status == "running" and raw.attempt_count >= MAX_CLAIMS:
                    raw.status = "failed"
                    raw.failure_code = "lease_exhausted"
                    raw.claim_id = raw.lease_expires_at = raw.available_at = None
                    raw.stage_checkpoints = []
                    continue

                if raw.status == "running" or raw.attempt_count == 0:
                    raw.attempt_count += 1
                claim_id = uuid4()
                raw.status = "running"
                raw.claim_id = claim_id
                raw.lease_expires_at = now + LEASE_DURATION
                return IncidentClaim(
                    raw.id,
                    claim_id,
                    raw.raw_payload,
                    raw.request_budget_used,
                    raw.provider_retry_used,
                    cast(list[GeminiStageCheckpoint], raw.stage_checkpoints),
                )

    def _owned(self, claim: IncidentClaim):
        return update(RawIncident).where(
            RawIncident.id == claim.incident_id,
            RawIncident.status == "running",
            RawIncident.claim_id == claim.claim_id,
            RawIncident.lease_expires_at > self._now(),
        )

    async def reserve_attempt(self, claim: IncidentClaim, retry_used: bool) -> None:
        async with self.sessions.begin() as db:
            reserved = await db.scalar(
                self._owned(claim)
                .where(RawIncident.request_budget_used < MAX_JOB_ATTEMPTS)
                .values(
                    request_budget_used=RawIncident.request_budget_used + 1,
                    provider_retry_used=True
                    if retry_used
                    else RawIncident.provider_retry_used,
                )
                .returning(RawIncident.id)
            )
            if reserved is None:
                raise JobLeaseLost()

    async def save_checkpoints(
        self, claim: IncidentClaim, checkpoints: list[GeminiStageCheckpoint]
    ) -> None:
        async with self.sessions.begin() as db:
            saved = await db.scalar(
                self._owned(claim)
                .values(stage_checkpoints=checkpoints)
                .returning(RawIncident.id)
            )
            if saved is None:
                raise JobLeaseLost()

    async def finalize(
        self, claim: IncidentClaim, parsed: ParsedIncident, findings: list[AgentFinding]
    ) -> bool:
        async with self.sessions.begin() as db:
            received_at = await db.scalar(
                self._owned(claim)
                .values(
                    status="completed",
                    claim_id=None,
                    lease_expires_at=None,
                    available_at=None,
                    stage_checkpoints=[],
                )
                .execution_options(synchronize_session=False)
                .returning(RawIncident.received_at)
            )
            if received_at is None:
                return False
            await assign_recurrence(db, parsed, received_at)
            db.add(parsed)
            db.add_all(findings)
            return True

    async def defer(
        self, claim: IncidentClaim, available_at: datetime, *, mark_retry_used: bool
    ) -> None:
        async with self.sessions.begin() as db:
            await db.execute(
                self._owned(claim).values(
                    status="queued",
                    available_at=func.greatest(
                        available_at, self._now() + timedelta(seconds=1)
                    ),
                    claim_id=None,
                    lease_expires_at=None,
                    deferral_count=RawIncident.deferral_count + 1,
                    provider_retry_used=True
                    if mark_retry_used
                    else RawIncident.provider_retry_used,
                )
            )

    async def fail(self, claim: IncidentClaim, failure_code: str) -> None:
        async with self.sessions.begin() as db:
            values = {}
            if failure_code not in RECOVERABLE_FAILURES:
                values["stage_checkpoints"] = []
            await db.execute(
                self._owned(claim).values(
                    status="failed",
                    available_at=None,
                    claim_id=None,
                    lease_expires_at=None,
                    failure_code=failure_code,
                    **values,
                )
            )
