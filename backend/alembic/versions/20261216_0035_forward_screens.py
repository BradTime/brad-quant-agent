"""Prospective daily screens and next-session observations."""

import sqlalchemy as sa

from alembic import op

revision = "20261216_0035"
down_revision = "20261025_0034"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "forward_screens",
        sa.Column("signal_date", sa.Date(), primary_key=True),
        sa.Column("target_date", sa.Date(), nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("picks_json", sa.String(), nullable=False),
        sa.Column("outcomes_json", sa.String(), nullable=True),
    )


def downgrade():
    op.drop_table("forward_screens")
