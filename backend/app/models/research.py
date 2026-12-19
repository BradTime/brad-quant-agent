"""自主深度研究报告 ORM 模型（Phase 2 对话中枢增量）。

持久化每次深度研究的问题、研究计划（子问题）、分步轨迹（含工具调用）与最终报告，
便于事后回看/复盘，并为 Phase 3 的 AI 复盘复用同一套"可观测研究记录"。
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.types import PortableJSON


class ResearchReport(Base):
    __tablename__ = "research_reports"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    question: Mapped[str] = mapped_column(String(2000), default="")
    # generating/ready/partial/failed/data_corrupt
    status: Mapped[str] = mapped_column(String(16), default="ready")
    content: Mapped[str] = mapped_column(Text, default="")
    plan_json: Mapped[dict[str, Any] | list[Any] | None] = mapped_column(
        PortableJSON, nullable=True
    )
    steps_json: Mapped[dict[str, Any] | list[Any] | None] = mapped_column(
        PortableJSON, nullable=True
    )
    model: Mapped[str] = mapped_column(String(64), default="")
    error: Mapped[str | None] = mapped_column(String(512), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class ResearchPoolDay(Base):
    """Frozen scope for one close, with independent sync and screening progress."""

    __tablename__ = "research_pool_days"
    __table_args__ = (
        CheckConstraint(
            "(user_id IS NOT NULL AND scope = 'core:' || user_id) OR "
            "(user_id IS NULL AND scope IN ('research', 'expanded', 'market'))",
            name="ck_research_pool_owner",
        ),
    )

    scope: Mapped[str] = mapped_column(String(48), primary_key=True)
    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    user_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    source: Mapped[str] = mapped_column(String(32))
    version: Mapped[str] = mapped_column(String(64))
    members_json: Mapped[dict[str, Any]] = mapped_column(PortableJSON)
    sync_json: Mapped[dict[str, Any]] = mapped_column(PortableJSON)
    review_attempt_json: Mapped[dict[str, Any] | None] = mapped_column(PortableJSON)


class LightPanelReview(Base):
    """Append-only light-mode panel. Account deletion may only null the live user id."""

    __tablename__ = "light_panel_reviews"
    __table_args__ = (
        UniqueConstraint(
            "user_id_snapshot",
            "trade_date",
            "evidence_sha256",
            name="uq_light_panel_user_date_evidence",
        ),
        CheckConstraint(
            "status IN ('ai_disabled', 'call_failed', 'insufficient_input', 'abstained', 'valid')",
            name="ck_light_panel_status",
        ),
        CheckConstraint(
            "disposition IN ('veto', 'observe_only', 'research_candidate')",
            name="ck_light_panel_disposition",
        ),
        Index("ix_light_panel_reviews_user_created", "user_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    user_id_snapshot: Mapped[str] = mapped_column(String(36))
    trade_date: Mapped[date] = mapped_column(Date)
    evidence_sha256: Mapped[str] = mapped_column(String(64))
    protocol_version: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(32))
    disposition: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    payload_json: Mapped[dict[str, Any]] = mapped_column(PortableJSON)


class PersonalObservation(Base):
    """A prospective personal observation, separate from public ForwardScreen."""

    __tablename__ = "personal_observations"
    __table_args__ = (
        CheckConstraint("target_date > signal_date", name="ck_personal_observation_target"),
        Index("ix_personal_observations_due", "completed_at", "target_date"),
    )

    user_id: Mapped[str] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    signal_date: Mapped[date] = mapped_column(Date, primary_key=True)
    target_date: Mapped[date] = mapped_column(Date)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    pool_version: Mapped[str] = mapped_column(String(64))
    evidence_json: Mapped[dict[str, Any]] = mapped_column(PortableJSON)
    results_json: Mapped[dict[str, Any]] = mapped_column(PortableJSON)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
