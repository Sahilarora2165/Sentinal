"""Record explicitly verified historical resolutions.

Revision ID: 1cc3c37a4cb1
Revises: fe34ad840c19
"""

import sqlalchemy as sa

from alembic import op

revision = "1cc3c37a4cb1"
down_revision = "fe34ad840c19"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("postmortems", sa.Column("verified_resolution", sa.Text()))


def downgrade() -> None:
    op.drop_column("postmortems", "verified_resolution")
