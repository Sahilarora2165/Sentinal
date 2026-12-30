from datetime import datetime

from sqlalchemy import CheckConstraint, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.database.database import Base


class RawIncident(Base):
    __tablename__ = "raw_incidents"
    __table_args__ = (
        UniqueConstraint(
            "source", "delivery_key", name="uq_raw_incidents_source_delivery_key"
        ),
        CheckConstraint(
            "payload_digest IS NOT NULL OR left(delivery_key, 7) = 'legacy:'",
            name="ck_raw_incidents_delivery_payload_digest",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    received_at: Mapped[datetime] = mapped_column(
        server_default=func.now(), nullable=False
    )
    source: Mapped[str] = mapped_column(String, default="webhook")
    raw_payload: Mapped[str] = mapped_column(Text, nullable=False)
    delivery_key: Mapped[str] = mapped_column(String(128))
    payload_digest: Mapped[str | None] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String, default="pending")
