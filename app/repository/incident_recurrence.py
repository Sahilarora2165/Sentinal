from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.incident_recurrence_group import IncidentRecurrenceGroup
from app.models.parsed_incident import ParsedIncident
from app.models.raw_incident import RawIncident
from app.utils.fingerprint import compute_recurrence_fingerprint

RECURRENCE_WINDOW = timedelta(minutes=30)


async def read_prior_recurrence(
    db: AsyncSession, incident_id: int, fingerprint: str
) -> int:
    """Read committed prior occurrences without holding locks across inference."""
    assigned = (
        select(ParsedIncident.recurrence_count)
        .where(ParsedIncident.raw_incident_id == incident_id)
        .scalar_subquery()
    )
    group = IncidentRecurrenceGroup
    active = (
        select(group.occurrence_count)
        .select_from(group, RawIncident)
        .where(
            group.fingerprint == fingerprint,
            RawIncident.id == incident_id,
            RawIncident.received_at.between(
                group.last_seen_at - RECURRENCE_WINDOW,
                group.last_seen_at + RECURRENCE_WINDOW,
            ),
        )
        .scalar_subquery()
    )
    return await db.scalar(select(func.coalesce(assigned, active, 0))) or 0


async def assign_recurrence(
    db: AsyncSession, parsed: ParsedIncident, received_at: datetime
) -> None:
    """Assign membership while the caller holds the delivery lock."""
    fingerprint = compute_recurrence_fingerprint(
        service_name=parsed.service_name,
        environment=parsed.environment,
        error_type=parsed.error_type,
        endpoint=parsed.endpoint,
        stack_trace=parsed.stack_trace,
    )
    incident_id = parsed.raw_incident_id
    parsed.canonical_incident_id = incident_id
    parsed.recurrence_count = 0
    if fingerprint is None:
        return

    group = IncidentRecurrenceGroup
    inserted = await db.scalar(
        insert(group)
        .values(
            fingerprint=fingerprint,
            canonical_incident_id=incident_id,
            last_seen_at=received_at,
            occurrence_count=1,
        )
        .on_conflict_do_nothing(index_elements=[group.fingerprint])
        .returning(group.fingerprint)
    )
    if inserted is not None:
        return

    # A second statement sees the committed winner of a concurrent insert.
    result = await db.execute(
        select(group)
        .where(group.fingerprint == fingerprint)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    active = result.scalar_one()
    gap = received_at - active.last_seen_at
    if gap > RECURRENCE_WINDOW:
        active.canonical_incident_id = incident_id
        active.last_seen_at = received_at
        active.occurrence_count = 1
    elif gap >= -RECURRENCE_WINDOW:
        parsed.canonical_incident_id = active.canonical_incident_id
        parsed.recurrence_count = active.occurrence_count
        active.last_seen_at = max(active.last_seen_at, received_at)
        active.occurrence_count += 1
    # An older delivery outside the window remains a singleton without rewinding it.
