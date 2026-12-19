"""User-scoped, forward-only price observations; never orders or promotion evidence."""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime, time

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app.core.config import settings
from app.core.json_payload import dump_envelope, load_envelope
from app.core.tz import market_now
from app.db.session import SessionLocal
from app.models.research import PersonalObservation, ResearchPoolDay
from app.services import forward_review, market, research_pools, research_quality

logger = logging.getLogger(__name__)
RULE = "core-positive-momentum-v1"
DEADLINE = time(23, 45)
VERIFY_SESSIONS = 5


def _window(now: datetime) -> str:
    state = research_pools.session_state(now)
    if state != "after_close":
        return state
    return "missed_window" if now.time() >= DEADLINE else "open"


def record(user_id: str) -> str:
    """Only record today's new list. A failed input check can be retried before cutoff."""
    if not settings.light_mode:
        return "disabled"
    now = market_now()
    window = _window(now)
    if window != "open":
        return window
    day = now.date()
    calendar = market._xshg_calendar()
    if day >= calendar.last_session.date():
        return "calendar_unavailable"
    target = calendar.next_session(day.isoformat()).date()
    with SessionLocal.begin() as db:
        if db.get(PersonalObservation, (user_id, day)):
            return "recorded"
        members = research_pools.core_members(db, user_id)
        if not members:
            return "empty"
        snapshot = research_pools.freeze(db, "core", user_id, day, now, members, "personal")
        frozen = research_pools.snapshot_members(snapshot)
        items = research_quality.inspect_members(
            db, frozen, market.recent_sessions(day, 5), now, evidence=True
        )
        covered = sum(i["consecutive"] == 5 for i in items)
        if not covered:
            snapshot.review_attempt_json = dump_envelope({
                "status": "insufficient_data", "checkedAt": now.isoformat(),
                "covered": 0, "total": len(items),
            })
            return "insufficient_data"
        eligible = research_quality.screen_inputs(items)
        # Predict positive direction only for positive five-session momentum.
        # The public screen's 90% market gate does not apply to this private scope.
        ranked = forward_review.shortlist([i for i in eligible if i["momentum"] > 0])
        by_code = {i["code"]: i for i in items}
        picks = []
        for candidate in ranked[:5]:
            item = by_code[candidate["code"]]
            picks.append({**candidate, "name": item["name"], "bars": item["bars"]})
        recorded = market_now()
        if day != recorded.date() or _window(recorded) != "open":
            return "missed_window"
        insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
        created = db.execute(insert(PersonalObservation).values(
            user_id=user_id, signal_date=day, target_date=target,
            recorded_at=recorded.astimezone(UTC), pool_version=snapshot.version,
            evidence_json=dump_envelope({
                "rule": RULE, "picks": picks, "total": len(frozen), "covered": covered,
                "eligible": len(eligible), "cutoff": now.isoformat(), "rankingInputs": eligible,
            }),
            results_json=dump_envelope({}),
            completed_at=None if picks else recorded.astimezone(UTC),
        ).on_conflict_do_nothing(index_elements=["user_id", "signal_date"]))
        if not created.rowcount:
            return "recorded"
        snapshot.review_attempt_json = dump_envelope({
            "status": "created" if picks else "no_candidates", "checkedAt": recorded.isoformat(),
            "covered": covered, "total": len(items),
        })
    return "created" if picks else "no_candidates"


def _settle_one(db, row, now, expires_before):
    evidence = load_envelope(row.evidence_json, expect="dict")
    original = load_envelope(row.results_json, expect="dict")
    results = dict(original)
    pending = [
        pick["code"] for pick in evidence["picks"]
        if original.get(pick["code"], {}).get("status") != "verified"
    ]
    fresh = research_quality.target_results(db, pending, row.target_date, now)
    for code, result in fresh.items():
        previous = original.get(code, {})
        if previous.get("status") == result["status"] and previous.get("bar") == result["bar"]:
            continue
        results[code] = {
            **result, "checkedAt": now.isoformat(),
            "firstIssue": previous.get("firstIssue") or result["reason"],
        }
    row.results_json = dump_envelope(results)
    if row.target_date <= expires_before or all(r["status"] == "verified" for r in results.values()):
        row.completed_at = now.astimezone(UTC)


def settle_due(user_id: str | None = None) -> None:
    """Catch up already committed observations even if the watchlist is now empty."""
    now = market_now()
    through = research_pools.close_day(now)
    expires_before = market.recent_sessions(through, VERIFY_SESSIONS)[0]
    model = PersonalObservation
    due = select(model.user_id, model.signal_date).where(
        model.completed_at.is_(None), model.target_date <= through
    )
    if user_id is not None:
        due = due.where(model.user_id == user_id)
    with SessionLocal() as db:
        keys = db.execute(due).all()
    for owner, day in keys:
        try:
            with SessionLocal.begin() as db:
                row = db.get(model, (owner, day), with_for_update=True)
                if row and row.completed_at is None:
                    _settle_one(db, row, now, expires_before)
        except Exception as exc:
            if user_id is not None:
                raise
            logger.warning("到期个人观察核验失败：%s", type(exc).__name__)


def run_daily() -> None:
    if not settings.light_mode:
        return
    settle_due()
    if _window(market_now()) != "open":
        return
    with SessionLocal() as db:
        users = research_pools.active_users(db)
    for owner in users:
        try:
            record(owner)
        except Exception as exc:
            logger.warning("个人观察记录失败：%s", type(exc).__name__)


def _observation(row: PersonalObservation, through: date) -> dict:
    evidence = load_envelope(row.evidence_json, expect="dict")
    outcomes = load_envelope(row.results_json, expect="dict")
    waiting = (
        {"status": "pending", "reason": "等待核验"} if row.target_date <= through
        else {"status": "waiting", "reason": "尚未到验证日收盘"}
    )
    picks = [
        {**pick, "result": outcomes.get(pick["code"], waiting)}
        for pick in evidence["picks"]
    ]
    valid = [p["result"]["return"] for p in picks if p["result"]["status"] == "verified"]
    if not picks:
        status = "no_candidates"
    elif len(valid) == len(picks):
        status = "verified"
    elif row.completed_at:
        status = "expired"
    else:
        status = "partial" if valid else waiting["status"]
    return {
        "rule": evidence["rule"], "covered": evidence["covered"], "total": evidence["total"],
        "cutoff": evidence["cutoff"], "picks": picks, "status": status,
        "signalDate": row.signal_date.isoformat(), "targetDate": row.target_date.isoformat(),
        "version": row.pool_version, "recordedAt": research_quality.observed_at(row.recorded_at).isoformat(),
        "verified": len(valid), "positive": sum(value > 0 for value in valid),
    }


def report(user_id: str) -> dict:
    now = market_now()
    through = research_pools.close_day(now)
    with SessionLocal() as db:
        rows = db.scalars(
            select(PersonalObservation).where(PersonalObservation.user_id == user_id)
            .order_by(PersonalObservation.signal_date.desc()).limit(20)
        )
        history = [_observation(r, through) for r in rows]
        snapshot = db.get(ResearchPoolDay, (research_pools.scope_key("core", user_id), through))
        sync = research_pools.sync_status(snapshot, now)
        attempt = (
            load_envelope(snapshot.review_attempt_json, expect="dict")
            if snapshot and snapshot.review_attempt_json else None
        )
    recorded = bool(history and history[0]["signalDate"] == now.date().isoformat())
    return {
        "enabled": True, "window": _window(now), "recorded": recorded,
        "schedulerEnabled": settings.enable_scheduler,
        "deadline": DEADLINE.strftime("%H:%M"),
        "tradeDate": through.isoformat(), "generatedAt": now.isoformat(),
        "syncStatus": sync["status"], "lastAttempt": attempt, "history": history,
    }
