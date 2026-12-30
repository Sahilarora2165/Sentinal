from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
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
        CheckConstraint(
            "status IN ('pending', 'queued', 'running', 'completed', 'failed')",
            name="ck_raw_incidents_status",
        ),
        CheckConstraint(
            "attempt_count >= 0 AND request_budget_used >= 0",
            name="ck_raw_incidents_job_counters",
        ),
        CheckConstraint(
            "deferral_count >= 0 AND request_budget_used <= 5",
            name="ck_raw_incidents_worker_counters",
        ),
        CheckConstraint(
            "failure_code ~ '^[a-z][a-z0-9_]{0,63}$'",
            name="ck_raw_incidents_failure_code",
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
    available_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    claim_id: Mapped[UUID | None] = mapped_column(Uuid)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempt_count: Mapped[int] = mapped_column(server_default=text("0"))
    request_budget_used: Mapped[int] = mapped_column(server_default=text("0"))
    failure_code: Mapped[str | None] = mapped_column(String(64))
    deferral_count: Mapped[int] = mapped_column(server_default=text("0"))
    provider_retry_used: Mapped[bool] = mapped_column(server_default=text("false"))
    stage_checkpoints: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, server_default=text("'[]'::jsonb")
    )
