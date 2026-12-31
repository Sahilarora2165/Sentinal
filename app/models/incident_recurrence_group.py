from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from app.database.database import Base


class IncidentRecurrenceGroup(Base):
    """The active 30-minute rolling group for a normalized fingerprint."""

    __tablename__ = "incident_recurrence_groups"
    __table_args__ = (
        CheckConstraint(
            "occurrence_count >= 1", name="ck_incident_recurrence_groups_count"
        ),
    )

    fingerprint: Mapped[str] = mapped_column(String(64), primary_key=True)
    canonical_incident_id: Mapped[int] = mapped_column(
        ForeignKey("raw_incidents.id", name="fk_recurrence_group_canonical_incident")
    )
    last_seen_at: Mapped[datetime]
    occurrence_count: Mapped[int] = mapped_column(BigInteger)
