"""Add delivery keys and enforce one parsed incident per raw incident.

Revision ID: 06d26f3a9c12
Revises: e13aa9d56a98
"""

import sqlalchemy as sa

from alembic import op

revision = "06d26f3a9c12"
down_revision = "e13aa9d56a98"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Keep both tables stable between the preflight and the constraint changes.
    op.execute("LOCK TABLE raw_incidents, parsed_incidents IN ACCESS EXCLUSIVE MODE")
    op.execute(
        """
        DO $$
        DECLARE
            bad_raw_id integer;
        BEGIN
            SELECT raw_incident_id INTO bad_raw_id
            FROM parsed_incidents
            GROUP BY raw_incident_id
            HAVING count(*) > 1
            ORDER BY raw_incident_id
            LIMIT 1;
            IF FOUND THEN
                RAISE EXCEPTION 'Duplicate parsed_incidents for raw_incident_id %', bad_raw_id;
            END IF;

            SELECT parsed.raw_incident_id INTO bad_raw_id
            FROM parsed_incidents AS parsed
            LEFT JOIN raw_incidents AS raw ON raw.id = parsed.raw_incident_id
            WHERE raw.id IS NULL
            ORDER BY parsed.raw_incident_id
            LIMIT 1;
            IF FOUND THEN
                RAISE EXCEPTION 'Orphaned parsed_incidents for raw_incident_id %', bad_raw_id;
            END IF;
        END $$;
        """
    )
    op.add_column("raw_incidents", sa.Column("delivery_key", sa.String(128)))
    op.add_column("raw_incidents", sa.Column("payload_digest", sa.String(64)))
    # Legacy rows have no client replay key and may predate payload redaction.
    op.execute("UPDATE raw_incidents SET delivery_key = 'legacy:' || id::text")
    op.alter_column("raw_incidents", "delivery_key", nullable=False)
    op.create_unique_constraint(
        "uq_raw_incidents_source_delivery_key",
        "raw_incidents",
        ["source", "delivery_key"],
    )
    op.create_check_constraint(
        "ck_raw_incidents_delivery_payload_digest",
        "raw_incidents",
        "payload_digest IS NOT NULL OR left(delivery_key, 7) = 'legacy:'",
    )
    op.create_unique_constraint(
        "uq_parsed_incidents_raw_incident_id", "parsed_incidents", ["raw_incident_id"]
    )
    op.create_foreign_key(
        "fk_parsed_incidents_raw_incident_id",
        "parsed_incidents",
        "raw_incidents",
        ["raw_incident_id"],
        ["id"],
    )


def downgrade() -> None:
    op.drop_constraint(
        "fk_parsed_incidents_raw_incident_id", "parsed_incidents", type_="foreignkey"
    )
    op.drop_constraint(
        "uq_parsed_incidents_raw_incident_id", "parsed_incidents", type_="unique"
    )
    op.drop_constraint(
        "ck_raw_incidents_delivery_payload_digest", "raw_incidents", type_="check"
    )
    op.drop_constraint(
        "uq_raw_incidents_source_delivery_key", "raw_incidents", type_="unique"
    )
    op.drop_column("raw_incidents", "payload_digest")
    op.drop_column("raw_incidents", "delivery_key")
