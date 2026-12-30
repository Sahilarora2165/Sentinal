"""Persist incident analysis queue state on raw incidents.

Revision ID: d7f4a2b9c601
Revises: 06d26f3a9c12
"""

import sqlalchemy as sa

from alembic import op

revision = "d7f4a2b9c601"
down_revision = "06d26f3a9c12"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "raw_incidents", sa.Column("available_at", sa.DateTime(timezone=True))
    )
    op.add_column("raw_incidents", sa.Column("claim_id", sa.Uuid()))
    op.add_column(
        "raw_incidents", sa.Column("lease_expires_at", sa.DateTime(timezone=True))
    )
    op.add_column(
        "raw_incidents",
        sa.Column("attempt_count", sa.Integer(), server_default="0", nullable=False),
    )
    op.add_column(
        "raw_incidents",
        sa.Column(
            "request_budget_used", sa.Integer(), server_default="0", nullable=False
        ),
    )
    op.add_column("raw_incidents", sa.Column("failure_code", sa.String(64)))
    op.execute(
        "UPDATE raw_incidents SET status = 'completed' WHERE status = 'processed'"
    )
    op.create_check_constraint(
        "ck_raw_incidents_status",
        "raw_incidents",
        "status IN ('pending', 'queued', 'running', 'completed', 'failed')",
    )
    op.create_check_constraint(
        "ck_raw_incidents_job_counters",
        "raw_incidents",
        "attempt_count >= 0 AND request_budget_used >= 0",
    )
    op.create_check_constraint(
        "ck_raw_incidents_failure_code",
        "raw_incidents",
        "failure_code ~ '^[a-z][a-z0-9_]{0,63}$'",
    )


def downgrade() -> None:
    op.drop_constraint("ck_raw_incidents_status", "raw_incidents", type_="check")
    op.drop_constraint("ck_raw_incidents_job_counters", "raw_incidents", type_="check")
    op.drop_constraint("ck_raw_incidents_failure_code", "raw_incidents", type_="check")
    op.execute(
        "UPDATE raw_incidents SET status = 'processed' WHERE status = 'completed'"
    )
    op.execute(
        "UPDATE raw_incidents SET status = 'pending' WHERE status IN ('queued', 'running', 'failed')"
    )
    op.drop_column("raw_incidents", "failure_code")
    op.drop_column("raw_incidents", "request_budget_used")
    op.drop_column("raw_incidents", "attempt_count")
    op.drop_column("raw_incidents", "lease_expires_at")
    op.drop_column("raw_incidents", "claim_id")
    op.drop_column("raw_incidents", "available_at")
