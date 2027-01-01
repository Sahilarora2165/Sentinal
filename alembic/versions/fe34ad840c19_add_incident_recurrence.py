"""Persist active recurrence groups and per-delivery membership.

Revision ID: fe34ad840c19
Revises: c21a69b7f408
"""

import sqlalchemy as sa

from alembic import op

revision = "fe34ad840c19"
down_revision = "c21a69b7f408"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "incident_recurrence_groups",
        sa.Column("fingerprint", sa.String(length=64), primary_key=True),
        sa.Column("canonical_incident_id", sa.Integer(), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(), nullable=False),
        sa.Column("occurrence_count", sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(
            ["canonical_incident_id"],
            ["raw_incidents.id"],
            name="fk_recurrence_group_canonical_incident",
        ),
        sa.CheckConstraint(
            "occurrence_count >= 1", name="ck_incident_recurrence_groups_count"
        ),
    )
    op.add_column("parsed_incidents", sa.Column("environment", sa.String()))
    op.add_column("parsed_incidents", sa.Column("canonical_incident_id", sa.Integer()))
    op.add_column("parsed_incidents", sa.Column("recurrence_count", sa.BigInteger()))
    op.create_foreign_key(
        "fk_parsed_incidents_canonical_incident",
        "parsed_incidents",
        "raw_incidents",
        ["canonical_incident_id"],
        ["id"],
    )
    op.create_check_constraint(
        "ck_parsed_incidents_recurrence_membership",
        "parsed_incidents",
        "(canonical_incident_id IS NULL AND recurrence_count IS NULL) OR "
        "(canonical_incident_id IS NOT NULL AND recurrence_count IS NOT NULL "
        "AND recurrence_count >= 0)",
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_parsed_incidents_recurrence_membership", "parsed_incidents", type_="check"
    )
    op.drop_constraint(
        "fk_parsed_incidents_canonical_incident", "parsed_incidents", type_="foreignkey"
    )
    op.drop_column("parsed_incidents", "recurrence_count")
    op.drop_column("parsed_incidents", "canonical_incident_id")
    op.drop_column("parsed_incidents", "environment")
    op.drop_table("incident_recurrence_groups")
