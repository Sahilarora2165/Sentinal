"""Persist worker deferrals, provider retry use and completed model stages.

Revision ID: c21a69b7f408
Revises: d7f4a2b9c601
"""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "c21a69b7f408"
down_revision = "d7f4a2b9c601"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "raw_incidents",
        sa.Column("deferral_count", sa.Integer(), server_default="0", nullable=False),
    )
    op.add_column(
        "raw_incidents",
        sa.Column(
            "provider_retry_used",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
    )
    op.add_column(
        "raw_incidents",
        sa.Column(
            "stage_checkpoints",
            JSONB,
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
    )
    op.create_check_constraint(
        "ck_raw_incidents_worker_counters",
        "raw_incidents",
        "deferral_count >= 0 AND request_budget_used <= 5",
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_raw_incidents_worker_counters", "raw_incidents", type_="check"
    )
    op.drop_column("raw_incidents", "stage_checkpoints")
    op.drop_column("raw_incidents", "provider_retry_used")
    op.drop_column("raw_incidents", "deferral_count")
