"""Independent light-mode refresh jobs. No market-wide work on a personal request."""

from __future__ import annotations

import logging
from copy import deepcopy
from dataclasses import dataclass
from datetime import date, timedelta
from uuid import uuid4

from app.core.config import settings
from app.core.json_payload import dump_envelope, load_envelope
from app.core.tz import market_now
from app.db.session import SessionLocal
from app.models.research import ResearchPoolDay
from app.providers.eod import Worker, is_stock
from app.services import eod
from app.services import research_pools as pools

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Refresh:
    scope: str
    day: date
    token: str
    codes: list[str]
    window: int


def _market_members(day: date):
    primary = Worker("baostock", include_suspended=True)
    fallback = Worker("akshare_sina")
    try:
        names, source = eod._universe(primary, fallback, day)
        return {c: {"name": n} for c, n in names.items() if is_stock(c)}, source
    finally:
        primary.close()
        fallback.close()


def reserve(pool: pools.Pool, user_id: str | None = None) -> Refresh | None:
    """Persist a claim before dispatch. Stale workers cannot publish over a retry."""
    if not settings.light_mode or (pool == "market" and not settings.light_market_enabled):
        return None
    now = market_now()
    day = pools.close_day(now)
    scope = pools.scope_key(pool, user_id)
    with SessionLocal() as db:
        existing = db.get(ResearchPoolDay, (scope, day))
        if existing:
            members, source = pools.snapshot_members(existing), existing.source
        elif pool == "core":
            members, source = pools.core_members(db, user_id), "personal"
        elif pool != "market":
            members, source = pools.configured_members(pool), "configured"
    if not existing and pool == "market":
        members, source = _market_members(day)
        if source == "local" or not members:
            # A stale catalog can omit suspended/newly listed members. Do not
            # lock it in as today's denominator or block a subsequent retry.
            raise RuntimeError("市场清单无法核实，下一轮重新取数")
        eod._prepare({code: item["name"] for code, item in members.items()}, day, source)
        now = market_now()
    if not members:
        return None
    with SessionLocal.begin() as db:
        row = pools.freeze(db, pool, user_id, day, now, members, source)
        prior = pools.sync_status(row, now)
        if prior["status"] == "running":
            return None
        frozen = pools.snapshot_members(row)
        token = uuid4().hex
        row.sync_json = dump_envelope({
            "token": token, "attempt": prior["attempt"] + 1,
            "status": "running", "startedAt": now.isoformat(), "updatedAt": now.isoformat(),
            "completed": 0, "requested": len(frozen), "inserted": 0,
            "lastSuccessAt": prior.get("lastSuccessAt"),
            "previousFailures": len(prior.get("failedCodes", [])),
            "failedCodes": [], "details": {},
        })
    codes = sorted(frozen, key=lambda c: (not frozen[c].get("quantity"), c))
    window = pools.CORE_WINDOW if pool == "core" else pools.MARKET_WINDOW
    return Refresh(scope, day, token, codes, window)


def _publish(task: Refresh, changes: dict, *, finished=False, failed=False) -> bool:
    with SessionLocal.begin() as db:
        row = db.get(ResearchPoolDay, (task.scope, task.day), with_for_update=True)
        if row is None:
            return False
        progress = deepcopy(load_envelope(row.sync_json, expect="dict"))
        if progress.get("token") != task.token or progress.get("status") != "running":
            return False
        for code, info in changes.items():
            progress["completed"] += 1
            progress["inserted"] += info["inserted"]
            if info["issues"]:
                progress["failedCodes"].append(code)
            if row.user_id is not None and (info["issues"] or info["attempts"]):
                progress["details"][code] = info
        progress["updatedAt"] = market_now().isoformat()
        if finished:
            progress["finishedAt"] = progress["updatedAt"]
            if failed or progress["completed"] != progress["requested"] or len(progress["failedCodes"]) == progress["requested"]:
                progress["status"] = "failed"
            else:
                progress["status"] = "partial" if progress["failedCodes"] else "succeeded"
                if progress["status"] == "succeeded":
                    progress["lastSuccessAt"] = progress["finishedAt"]
        row.sync_json = dump_envelope(progress)
        return True


def execute(task: Refresh) -> dict:
    batch = {}
    last = market_now()

    def progress(code, info):
        nonlocal last
        batch[code] = info
        # Do not rewrite a market-sized JSON object on every symbol.
        if task.scope.startswith("core:") or len(batch) >= 50 or market_now() - last >= timedelta(seconds=30):
            if not _publish(task, batch):
                raise RuntimeError("同步已失效")
            batch.clear()
            last = market_now()

    try:
        result = eod.fill_recent(task.codes, task.day, task.window, on_progress=progress)
    except Exception:
        _publish(task, batch, finished=True, failed=True)
        raise
    _publish(task, batch, finished=True)
    return result


def scheduled_core() -> None:
    if pools.session_state(market_now()) != "after_close":
        return
    with SessionLocal() as db:
        users = pools.active_users(db)
    for uid in users:
        try:
            task = reserve("core", uid)
            if task:
                execute(task)
        except Exception as exc:
            logger.warning("个人核心池补采失败：%s", type(exc).__name__)
    # Index bars are supporting evidence, not part of any user's denominator.
    eod.fill_recent(settings.index_code_list, market_now().date(), pools.MARKET_WINDOW)


def scheduled_public(pool: pools.Pool) -> None:
    if pools.session_state(market_now()) != "after_close":
        return
    if pool == "market" and not settings.light_market_enabled:
        return
    task = reserve(pool)
    if task and execute(task)["failed"]:
        raise RuntimeError(f"{pool} 补采存在缺口")
