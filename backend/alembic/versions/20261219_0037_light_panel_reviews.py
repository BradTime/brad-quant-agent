"""Append-only light-mode research panel reviews.

Revision ID: 20261219_0037
Revises: 20261216_0036
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261219_0037"
down_revision = "20261216_0036"
branch_labels = None
depends_on = None

JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.create_table(
        "light_panel_reviews",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("user_id_snapshot", sa.String(36), nullable=False),
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("evidence_sha256", sa.String(64), nullable=False),
        sa.Column("protocol_version", sa.String(32), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("disposition", sa.String(32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("payload_json", JSON, nullable=False),
        sa.UniqueConstraint(
            "user_id_snapshot",
            "trade_date",
            "evidence_sha256",
            name="uq_light_panel_user_date_evidence",
        ),
        sa.CheckConstraint(
            "status IN ('ai_disabled', 'call_failed', 'insufficient_input', 'abstained', 'valid')",
            name="ck_light_panel_status",
        ),
        sa.CheckConstraint(
            "disposition IN ('veto', 'observe_only', 'research_candidate')",
            name="ck_light_panel_disposition",
        ),
    )
    op.create_index(
        "ix_light_panel_reviews_user_created",
        "light_panel_reviews",
        ["user_id", "created_at"],
    )
    if op.get_bind().dialect.name == "postgresql":
        op.execute(
            """
            CREATE FUNCTION protect_light_panel_review() RETURNS trigger AS $$
            BEGIN
              IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'light panel reviews are append-only';
              END IF;
              IF NEW.user_id IS DISTINCT FROM OLD.user_id AND NOT (
                OLD.user_id IS NOT NULL AND NEW.user_id IS NULL
              ) THEN
                RAISE EXCEPTION 'light panel ownership is immutable';
              END IF;
              IF NEW.id IS DISTINCT FROM OLD.id
                 OR NEW.user_id_snapshot IS DISTINCT FROM OLD.user_id_snapshot
                 OR NEW.trade_date IS DISTINCT FROM OLD.trade_date
                 OR NEW.evidence_sha256 IS DISTINCT FROM OLD.evidence_sha256
                 OR NEW.protocol_version IS DISTINCT FROM OLD.protocol_version
                 OR NEW.status IS DISTINCT FROM OLD.status
                 OR NEW.disposition IS DISTINCT FROM OLD.disposition
                 OR NEW.created_at IS DISTINCT FROM OLD.created_at
                 OR NEW.payload_json IS DISTINCT FROM OLD.payload_json
              THEN
                RAISE EXCEPTION 'light panel reviews are immutable';
              END IF;
              RETURN NEW;
            END;
            $$ LANGUAGE plpgsql
            """
        )
        op.execute(
            """
            CREATE TRIGGER light_panel_reviews_immutable
            BEFORE UPDATE OR DELETE ON light_panel_reviews
            FOR EACH ROW EXECUTE FUNCTION protect_light_panel_review()
            """
        )


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP TRIGGER light_panel_reviews_immutable ON light_panel_reviews")
        op.execute("DROP FUNCTION protect_light_panel_review()")
    op.drop_index("ix_light_panel_reviews_user_created", table_name="light_panel_reviews")
    op.drop_table("light_panel_reviews")
