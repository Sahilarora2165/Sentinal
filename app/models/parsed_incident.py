from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.database.database import Base


class ParsedIncident(Base):
    __tablename__ = "parsed_incidents"
    __table_args__ = (
        UniqueConstraint("raw_incident_id", name="uq_parsed_incidents_raw_incident_id"),
        CheckConstraint(
            "(canonical_incident_id IS NULL AND recurrence_count IS NULL) OR "
            "(canonical_incident_id IS NOT NULL AND recurrence_count IS NOT NULL "
            "AND recurrence_count >= 0)",
            name="ck_parsed_incidents_recurrence_membership",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    raw_incident_id: Mapped[int] = mapped_column(
        ForeignKey("raw_incidents.id", name="fk_parsed_incidents_raw_incident_id")
    )
    service_name: Mapped[str | None] = mapped_column(String, nullable=True)
    environment: Mapped[str | None] = mapped_column(String, nullable=True)
    endpoint: Mapped[str | None] = mapped_column(String, nullable=True)
    error_type: Mapped[str | None] = mapped_column(String, nullable=True)
    stack_trace: Mapped[str | None] = mapped_column(Text, nullable=True)
    occurrence_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    parsed_at: Mapped[datetime] = mapped_column(server_default=func.now())
    fingerprint: Mapped[str] = mapped_column(String, nullable=False, index=True)
    canonical_incident_id: Mapped[int | None] = mapped_column(
        ForeignKey("raw_incidents.id", name="fk_parsed_incidents_canonical_incident")
    )
    recurrence_count: Mapped[int | None] = mapped_column(BigInteger)
