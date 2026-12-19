"""Freeze research pool membership and personal next-session observations.

Revision ID: 20261216_0036
Revises: 20261216_0035
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261216_0036"
down_revision = "20261216_0035"
branch_labels = None
depends_on = None

JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.create_table(
        "research_pool_days",
        sa.Column("scope", sa.String(48), primary_key=True),
        sa.Column("trade_date", sa.Date(), primary_key=True),
        sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="CASCADE")),
        sa.Column("captured_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("source", sa.String(32), nullable=False),
        sa.Column("version", sa.String(64), nullable=False),
        sa.Column("members_json", JSON, nullable=False),
        sa.Column("sync_json", JSON, nullable=False),
        sa.Column("review_attempt_json", JSON),
        sa.CheckConstraint(
            "(user_id IS NOT NULL AND scope = 'core:' || user_id) OR "
            "(user_id IS NULL AND scope IN ('research', 'expanded', 'market'))",
            name="ck_research_pool_owner",
        ),
    )
    op.create_index("ix_research_pool_days_user_id", "research_pool_days", ["user_id"])
    op.create_table(
        "personal_observations",
        sa.Column(
            "user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("signal_date", sa.Date(), primary_key=True),
        sa.Column("target_date", sa.Date(), nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("pool_version", sa.String(64), nullable=False),
        sa.Column("evidence_json", JSON, nullable=False),
        sa.Column("results_json", JSON, nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("target_date > signal_date", name="ck_personal_observation_target"),
    )
    op.create_index(
        "ix_personal_observations_due", "personal_observations", ["completed_at", "target_date"]
    )
    # Deliberately no backfill from today's watchlists or global screens. FK deletion
    # is allowed for account erasure; sync progress and settlement are separate writes.
    if op.get_bind().dialect.name == "postgresql":
        op.execute("""
            CREATE FUNCTION protect_personal_research_inputs() RETURNS trigger AS $$
            BEGIN
              RAISE EXCEPTION 'research inputs are immutable';
            END;
            $$ LANGUAGE plpgsql
        """)
        op.execute("""
            CREATE TRIGGER frozen_pool_members BEFORE UPDATE OF
            scope, trade_date, user_id, captured_at, source, version, members_json
            ON research_pool_days FOR EACH ROW
            EXECUTE FUNCTION protect_personal_research_inputs()
        """)
        op.execute("""
            CREATE TRIGGER frozen_observation BEFORE UPDATE OF
            user_id, signal_date, target_date, recorded_at, pool_version, evidence_json
            ON personal_observations FOR EACH ROW
            EXECUTE FUNCTION protect_personal_research_inputs()
        """)


def downgrade() -> None:
    op.drop_table("personal_observations")
    op.drop_table("research_pool_days")
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP FUNCTION protect_personal_research_inputs()")
