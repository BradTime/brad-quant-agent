"""Free, restartable after-close ingestion. Never request intraday snapshots."""

from __future__ import annotations

import logging
from collections import Counter
from datetime import UTC, date
from functools import partial

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.core.config import settings
from app.core.tz import market_now
from app.db.session import SessionLocal
from app.models.ingestion import TushareBootstrapDailyManifest
from app.models.market import (
    DailyBar,
    Instrument,
    InstrumentStatusHistory,
    InstrumentSuspensionDaily,
)
from app.models.trading import SimPosition
from app.models.watchlist import WatchlistItem
from app.providers.eod import RecentSeries, Worker, is_stock
from app.providers.symbols import normalize_a_share_code
from app.services import ingest, market
from app.services.research_quality import bar_issue, full_day_halt

logger = logging.getLogger(__name__)
INDEX_NAMES = {"000001.SH": "上证指数", "399001.SZ": "深证成指", "399006.SZ": "创业板指"}


def core_codes() -> list[str]:
    """Shared ingestion targets only. User-facing reads must apply their own scope."""
    stmt = select(WatchlistItem.code).union(
        select(SimPosition.code).where(SimPosition.qty > 0)
    )
    with SessionLocal() as db:
        codes = set()
        for raw in db.scalars(stmt):
            try:
                code = normalize_a_share_code(raw)
            except ValueError:
                continue
            if is_stock(code):
                codes.add(code)
    return sorted(codes)


def sync_core():
    """Retry only the latest five trading sessions for core stocks and indices."""
    now = market_now()
    day = now.date()
    if now.hour < 15 or not market._xshg_calendar().is_session(day.isoformat()):
        return {"date": day.isoformat(), "skipped": "未收盘或休市"}
    targets = list(dict.fromkeys(core_codes() + settings.index_code_list))
    filled = fill_recent(targets, day, count=5)
    return {
        "date": day.isoformat(),
        "universe": "core",
        "requested": len(targets),
        "covered": len(targets) - len(filled["failed"]),
        "missing": filled["failed"],
        "inserted": filled["inserted"],
    }


def _universe(primary, fallback, day):
    try:
        codes = primary.request("", day)
        if codes:
            return codes, "baostock"
    except Exception as exc:
        logger.warning("BaoStock 清单失败 %s", type(exc).__name__)
    # A current listing cannot reconstruct a historical universe.
    if day == market_now().date():
        try:
            codes = fallback.request("", day)
            if codes:
                return codes, "akshare"
        except Exception as exc:
            logger.warning("AKShare 清单失败 %s", type(exc).__name__)
    with SessionLocal() as session:
        codes = dict(
            session.execute(
                select(Instrument.code, Instrument.name).where(
                    Instrument.security_type == "stock", Instrument.status == "listed"
                )
            ).all()
        )
    if not codes:
        raise RuntimeError("免费源清单不可用，本地也没有股票清单")
    return codes, "local"


def _prepare(names, day, source):
    with SessionLocal() as session:
        rows = [
            dict(
                code=c,
                name=n,
                exchange=c[-2:],
                source=source,
                security_type="index" if c in settings.index_code_list else "stock",
            )
            for c, n in names.items()
        ]
        for offset in range(0, len(rows), 500):
            session.execute(
                insert(Instrument).values(rows[offset : offset + 500]).on_conflict_do_nothing()
            )
        session.commit()
        return set(session.scalars(select(DailyBar.code).where(DailyBar.trade_date == day)))


def _fetch(workers, code, day):
    for worker in workers:
        if worker.source != "baostock" and code in settings.index_code_list:
            continue
        try:
            bars = worker.request(code, day)
            if len(bars) != 1:
                continue
            bar = bars[0]
            if bar.code != code or bar.dt.date() != day or bar.period != "1d":
                continue
            ingest._validated_bar_fields(bar, code)
            if bar.volume is None or bar.volume <= 0 or bar.amount is None or bar.amount <= 0:
                continue
            return worker.source, bar
        except Exception as exc:
            logger.warning("%s %s 日线失败 %s", code, worker.source, type(exc).__name__)
    return None


def sync(day: date | None = None, *, check_only=False, sample: int | None = None, priority=()):
    now = market_now()
    day = day or now.date()
    if day > now.date() or (day == now.date() and now.hour < 15):
        raise ValueError("仅接受已收盘的交易日")
    if not market._xshg_calendar().is_session(day.isoformat()):
        return {"date": day.isoformat(), "skipped": "休市"}
    if sample is not None and (not check_only or sample < 1):
        raise ValueError("抽样仅适用于只读检查，数量须为正数")
    workers = [Worker("baostock"), Worker("akshare_sina")]
    try:
        names, source = _universe(*workers, day)
        stocks = sorted(c for c in names if is_stock(c))
        if not stocks:
            raise RuntimeError("未获取到 A 股代码")
        indices = settings.index_code_list
        count = min(sample or len(stocks), len(stocks))
        targets = {c: INDEX_NAMES.get(c, c) for c in indices}
        if not check_only:
            for code in priority:
                if code in names and is_stock(code):
                    targets[code] = names[code]
        for i in range(count):
            c = stocks[i * len(stocks) // count]
            targets[c] = names[c]
        existing = set() if check_only else _prepare(targets, day, source)
        done = Counter()
        skipped = []
        missing = []
        failures = 0
        for code in targets:
            if code in existing:
                done["existing"] += 1
                continue
            if failures >= 10:
                skipped.append(code)
                continue
            result = _fetch(workers, code, day)
            if result is None:
                missing.append(code)
                failures += 1
                continue
            failures = 0
            provider, bar = result
            if not check_only:
                stamp = day.isoformat()
                ingest._standalone_dataset_write(
                    code,
                    "daily",
                    "1d",
                    stamp,
                    stamp,
                    partial(ingest._store_daily, code, [bar], provider, insert_only=True),
                )
            done[provider] += 1
        if not check_only:
            market._read_closes.cache_clear()
        return dict(
            date=day.isoformat(),
            checkOnly=check_only,
            universe=source,
            stocks=len(stocks),
            exchanges=dict(Counter(c[-2:] for c in stocks)),
            requested=len(targets),
            covered=sum(done.values()),
            sources=dict(done),
            missing=missing + skipped,
            unattempted=len(skipped),
            stoppedEarly=bool(skipped),
        )
    finally:
        for w in workers:
            w.close()


def _recent_bars(bars, code, gaps):
    valid = {}
    for bar in bars:
        day = bar.dt.date()
        if bar.code != code or day not in gaps or bar.period != "1d":
            continue
        try:
            fields = ingest._validated_bar_fields(bar, code)
        except ValueError:
            continue
        if fields["volume"] and fields["amount"]:
            if day in valid and valid[day] != bar:
                raise ValueError("同一交易日日线冲突")
            valid[day] = bar
    return list(valid.values())


def _record_status(code: str, series: RecentSeries, gaps: set[date]) -> None:
    days = gaps.intersection(series.st)
    if not days:
        return
    stamp = market_now().astimezone(UTC)
    with SessionLocal.begin() as db:
        history = list(db.scalars(select(InstrumentStatusHistory).where(
            InstrumentStatusHistory.code == code,
            InstrumentStatusHistory.start_date <= max(days),
        )))
        new = []
        for day in sorted(days):
            old = [r for r in history if r.start_date <= day and (not r.end_date or r.end_date >= day)]
            if any((r.status_type in {"st", "star_st"}) != series.st[day] for r in old):
                raise ValueError("ST 证据冲突")
            if not old:
                new.append(dict(code=code, start_date=day, end_date=day,
                                status_type="st" if series.st[day] else "normal", source="baostock",
                                fetched_at=stamp))
        if new:
            db.execute(insert(InstrumentStatusHistory).values(new).on_conflict_do_nothing())
        suspended = [
            dict(code=code, trade_date=day, reason="tradestatus=0", source="baostock", fetched_at=stamp)
            for day in days.intersection(series.suspended)
        ]
        if suspended:
            db.execute(insert(InstrumentSuspensionDaily).values(suspended).on_conflict_do_nothing())


def _fill_symbol(code, days, sealed, workers, failures):
    now = market_now()
    with SessionLocal() as db:
        existing = {r.trade_date: r for r in db.scalars(
            select(DailyBar).where(DailyBar.code == code, DailyBar.trade_date.in_(days))
        )}
        halted = {r.trade_date for r in db.scalars(select(InstrumentSuspensionDaily).where(
            InstrumentSuspensionDaily.code == code, InstrumentSuspensionDaily.trade_date.in_(days)
        )) if full_day_halt(r.reason)}
        instrument = db.get(Instrument, code)
        listed = instrument.list_date if instrument else None
        delisted = instrument.delist_date if instrument else None
    target = {d for d in days if (not listed or d >= listed) and (not delisted or d < delisted)}
    gaps = target - existing.keys() - halted
    issues = []
    if any(bar_issue(row, now) or d in halted for d, row in existing.items()):
        issues.append("已有行情冲突，需核实原始来源")
    if gaps & sealed:
        issues.append("快照已锁定，需核实历史数据")
    added = 0
    attempts = {}
    for worker in workers:
        writable = gaps - sealed
        if not writable:
            break
        source = worker.source
        if source == "akshare_sina" and (not is_stock(code) or code in settings.index_code_list):
            continue
        if failures[source] >= 3:
            attempts[source] = "连续失败，下一轮重试"
            continue
        try:
            series = worker.request(code, max(writable), start=min(writable), recent=True)
        except Exception as exc:
            failures[source] += 1
            attempts[source] = "超时" if isinstance(exc, TimeoutError) else "数据源不可用"
            continue
        try:
            if isinstance(series, RecentSeries):
                if instrument is None and series.st:
                    _prepare({code: code}, days[-1], source)
                _record_status(code, series, writable)
                gaps -= series.suspended & writable
                bars = _recent_bars(series.bars, code, writable - series.suspended)
            else:
                bars = _recent_bars(series, code, writable)
            if not bars:
                attempts[source] = "确认停牌" if not gaps - sealed else "无有效数据"
                continue
            failures[source] = 0
            stamps = {b.dt.date() for b in bars}
            if instrument is None:
                _prepare({code: INDEX_NAMES.get(code, code)}, days[-1], source)
            inserted = ingest._standalone_dataset_write(
                code, "daily", "1d", min(stamps).isoformat(), max(stamps).isoformat(),
                partial(ingest._store_daily, code, bars, source, insert_only=True),
            )
            added += inserted
            attempts[source] = f"补入 {inserted} 日"
            gaps -= stamps
        except ValueError:
            issues.append("数据证据冲突，需核实原始来源")
            break
    if gaps - sealed:
        issues.append(f"尚缺 {len(gaps - sealed)} 日，下一轮重试")
    return {"inserted": added, "attempts": attempts, "issues": issues}


def fill_recent(codes, end, count=120, *, on_progress=None):
    """Fill gaps only, report failures per code, and leave sealed or conflicting data intact."""

    days = market.recent_sessions(min(end, market._closed_through()), min(count, 120))
    result = {"inserted": 0, "failed": []}
    workers = [Worker("baostock"), Worker("akshare_sina")]
    # Worker.request already times out individual calls. Stop retrying a failed
    # service across the entire list, then probe it anew on the next scheduled run.
    failures = Counter()
    try:
        with SessionLocal() as db:
            sealed = set(db.scalars(select(TushareBootstrapDailyManifest.trade_date).where(
                TushareBootstrapDailyManifest.trade_date.in_(days))))
        for code in dict.fromkeys(codes):
            try:
                info = _fill_symbol(code, days, sealed, workers, failures)
            except Exception as exc:
                logger.warning("%s 日线同步失败 %s", code, type(exc).__name__)
                info = {"inserted": 0, "attempts": {}, "issues": ["读写失败，下一轮重试"]}
            result["inserted"] += info["inserted"]
            if info["issues"]:
                result["failed"].append(code)
            if on_progress is not None:
                on_progress(code, info)
    finally:
        for worker in workers:
            worker.close()
        market._read_closes.cache_clear()
    return result
