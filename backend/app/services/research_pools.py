"""Personal membership and versioned, per-close universes for light mode."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, date, datetime, timedelta
from typing import Literal

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.json_payload import dump_envelope, load_envelope
from app.core.tz import MARKET_TZ, market_now
from app.db.session import SessionLocal
from app.models.research import ResearchPoolDay
from app.models.trading import SimPosition
from app.models.watchlist import WatchlistItem
from app.providers.eod import is_stock
from app.providers.symbols import normalize_a_share_code, normalize_a_share_codes
from app.services import market, research_quality

Pool = Literal["core", "research", "expanded", "market"]
POOL_SIZES = {"research": (50, 100), "expanded": (300, 500)}
CORE_WINDOW = 120
MARKET_WINDOW = 5


def close_day(now: datetime) -> date:
    local = now.astimezone(MARKET_TZ)
    cutoff = local.date() - timedelta(days=int(local.hour < 15))
    return market.recent_sessions(cutoff, 1)[0]


def session_state(now: datetime) -> str:
    local = now.astimezone(MARKET_TZ)
    if not market._xshg_calendar().is_session(local.date().isoformat()):
        return "holiday"
    return "after_close" if local.hour >= 15 else "before_close"


def active_users(db: Session) -> list[str]:
    return list(db.scalars(select(WatchlistItem.user_id).union(
        select(SimPosition.user_id).where(SimPosition.qty > 0)
    )))


def core_members(db: Session, user_id: str) -> dict[str, dict]:
    """Live membership for this user only. Do not consult the ingestion union."""
    if not user_id:
        raise ValueError("核心池必须指定用户")
    members = {}
    watched = select(WatchlistItem.code, WatchlistItem.name).where(
        WatchlistItem.user_id == user_id
    )
    positions = select(SimPosition.code, SimPosition.name, SimPosition.qty).where(
        SimPosition.user_id == user_id, SimPosition.qty > 0
    )
    for raw, name in db.execute(watched):
        try:
            code = normalize_a_share_code(raw)
        except ValueError:
            continue
        members[code] = {"watchlist": True, "name": name, "quantity": 0}
    for raw, name, qty in db.execute(positions):
        try:
            code = normalize_a_share_code(raw)
        except ValueError:
            continue
        # Keep even a risk-excluded position visible. Never convert holdings to
        # watchlist-only rows, or silently suppress them for lack of a quote.
        entry = members.setdefault(code, {"watchlist": False, "name": name, "quantity": 0})
        entry["quantity"] += qty
        entry["name"] = name or entry["name"]
    return members


def configured_members(pool: Pool) -> dict[str, dict]:
    """No auto-selection or replacement based on which quotes happened to arrive."""
    raw = {"research": settings.light_research_codes, "expanded": settings.light_expanded_codes}[pool]
    if not raw.strip():
        return {}
    codes = normalize_a_share_codes(raw.split(","))
    low, high = POOL_SIZES[pool]
    if not low <= len(codes) <= high or not all(is_stock(code) for code in codes):
        raise ValueError(f"需预先指定 {low}–{high} 只不同的 A 股")
    return {code: {} for code in codes}


def version(pool: Pool, members: dict[str, dict]) -> str:
    identities = [
        [c, bool(m.get("quantity")), bool(m.get("watchlist"))]
        for c, m in sorted(members.items())
    ]
    return hashlib.sha256(json.dumps([pool, identities], separators=(",", ":")).encode()).hexdigest()


def scope_key(pool: Pool, user_id: str | None) -> str:
    if pool != "core":
        return pool
    if not user_id:
        raise ValueError("核心池必须指定用户")
    return f"core:{user_id}"


def freeze(
    db: Session, pool: Pool, user_id: str | None, day: date, now: datetime,
    members: dict[str, dict], source: str,
) -> ResearchPoolDay:
    """First writer wins, including parallel requests on different API replicas."""
    scope = scope_key(pool, user_id)
    insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
    db.execute(insert(ResearchPoolDay).values(
        scope=scope,
        trade_date=day,
        user_id=user_id if pool == "core" else None,
        captured_at=now.astimezone(UTC),
        source=source,
        version=version(pool, members),
        members_json=dump_envelope(members),
        sync_json=dump_envelope({}),
    ).on_conflict_do_nothing(index_elements=["scope", "trade_date"]))
    return db.get(ResearchPoolDay, (scope, day), with_for_update=True)


def snapshot_members(row: ResearchPoolDay) -> dict[str, dict]:
    members = load_envelope(row.members_json, expect="dict")
    if version(row.scope.split(":")[0], members) != row.version:
        raise ValueError("观察池成员证据不一致")
    return members


def sync_status(row: ResearchPoolDay | None, now: datetime) -> dict:
    progress = load_envelope(row.sync_json, expect="dict") if row else {}
    if not progress:
        return {"status": "not_run", "attempt": 0}
    if progress["status"] == "running":
        heartbeat = datetime.fromisoformat(progress["updatedAt"])
        if now - heartbeat > timedelta(minutes=10):
            progress = {**progress, "status": "interrupted"}
    return {k: v for k, v in progress.items() if k != "token"}


def panel(
    db: Session, pool: Pool, user_id: str, now: datetime, *, live: bool = False,
) -> dict:
    """Read-only. Previews never manufacture a past observation or a sync success."""
    day = close_day(now)
    row = db.get(ResearchPoolDay, (scope_key(pool, user_id), day))
    window = CORE_WINDOW if pool == "core" else MARKET_WINDOW
    state = session_state(now)
    status = "frozen" if row else "preview"
    message = None
    source = "personal" if pool == "core" else "configured"
    members = {}
    if row and not live:
        members = snapshot_members(row)
        source = row.source
    elif pool == "core":
        members = core_members(db, user_id)
    elif pool in POOL_SIZES:
        try:
            members = configured_members(pool)
            if not members:
                status = "disabled"
        except ValueError as exc:
            status, message = "invalid", str(exc)
    else:
        source = None
        status = "not_run" if settings.light_market_enabled else "disabled"

    revision = version(pool, members)
    if row and live and revision != row.version:
        # A current morning summary must include newly added holdings; the original
        # observation and its denominator remain attached to the frozen version.
        row, status = None, "preview"
    items = research_quality.inspect_members(db, members, market.recent_sessions(day, window), now)
    sync = sync_status(row, now)
    latest_bar = max((i["latest"]["fetchedAt"] for i in items if i["latest"]), default=None)
    return {
        "enabled": True, "pool": pool, "status": status, "message": message,
        "schedulerEnabled": settings.enable_scheduler,
        "marketState": state, "source": source,
        "exchanges": sorted({c.split(".")[-1] for c in members}),
        "version": revision if members else None,
        "frozenAt": research_quality.observed_at(row.captured_at).isoformat() if row else None,
        "tradeDate": day.isoformat(), "generatedAt": now.isoformat(),
        "lastSyncedAt": sync.get("lastSuccessAt") or latest_bar,
        "sync": sync,
        "summary": research_quality.summarize(items, window),
        "items": items if pool == "core" else [],
    }


def quality(user_id: str, pool: Pool) -> dict:
    with SessionLocal() as db:
        return panel(db, pool, user_id, market_now())
