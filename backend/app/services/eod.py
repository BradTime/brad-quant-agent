"""Free, restartable after-close ingestion. Never request intraday snapshots."""

from __future__ import annotations

import logging
from collections import Counter
from datetime import date
from functools import partial

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.core.config import settings
from app.core.tz import market_now
from app.db.session import SessionLocal
from app.models.market import DailyBar, Instrument
from app.models.trading import SimPosition
from app.models.watchlist import WatchlistItem
from app.providers.eod import Worker, is_stock
from app.providers.symbols import normalize_a_share_code
from app.services import ingest, market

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


def _recent_bars(worker, code, gaps):
    bars = worker.request(code, max(gaps), start=min(gaps), recent=True)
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
            valid[day] = bar
    return list(valid.values())


def fill_recent(codes, end, count=120):
    """Fill only missing sessions. Keep sealed snapshots and valid local bars intact."""
    from app.models.ingestion import TushareBootstrapDailyManifest
    from app.models.market import InstrumentSuspensionDaily

    days = market.recent_sessions(min(end, market._closed_through()), min(count, 120))
    result = {"inserted": 0, "failed": []}
    workers = [Worker("baostock"), Worker("akshare_sina")]
    # Worker.request already times out individual calls. Stop retrying a failed
    # service across the entire list, then probe it anew on the next scheduled run.
    failures = Counter()
    max_failures = 3
    try:
        with SessionLocal() as db:
            sealed = set(db.scalars(select(TushareBootstrapDailyManifest.trade_date).where(
                TushareBootstrapDailyManifest.trade_date.in_(days))))
        for code in dict.fromkeys(codes):
            with SessionLocal() as db:
                existing = set(db.scalars(select(DailyBar.trade_date).where(
                    DailyBar.code == code, DailyBar.trade_date.in_(days),
                    DailyBar.source != "ci_fixture")))
                halted = set(db.scalars(select(InstrumentSuspensionDaily.trade_date).where(
                    InstrumentSuspensionDaily.code == code,
                    InstrumentSuspensionDaily.trade_date.in_(days))))
                instrument = db.get(Instrument, code)
                listed = instrument.list_date if instrument else None
                delisted = instrument.delist_date if instrument else None
            gaps = {d for d in days if (not listed or d >= listed)
                    and (not delisted or d < delisted)} - existing - halted
            for worker in workers:
                writable = gaps - sealed
                if not writable:
                    break
                source = worker.source
                if failures[source] >= max_failures:
                    continue
                if source == "akshare_sina" and (not is_stock(code) or code in settings.index_code_list):
                    continue
                try:
                    bars = _recent_bars(worker, code, writable)
                except Exception as exc:
                    failures[source] += 1
                    if isinstance(exc, (ConnectionError, TimeoutError, EOFError)):
                        failures[source] = max_failures
                    logger.warning("%s %s 日线失败 %s", code, source, type(exc).__name__)
                    continue
                if not bars:
                    failures[source] += 1
                    continue
                failures[source] = 0
                stamps = {b.dt.date() for b in bars}
                try:
                    if instrument is None:
                        _prepare({code: INDEX_NAMES.get(code, code)}, end, source)
                    result["inserted"] += ingest._standalone_dataset_write(
                        code,"daily","1d",min(stamps).isoformat(),max(stamps).isoformat(),
                        partial(ingest._store_daily, code, bars, source, insert_only=True))
                    gaps -= stamps
                except Exception as exc:
                    logger.warning("%s 日线写入失败 %s", code, type(exc).__name__)
                    break
            if gaps:
                result["failed"].append(code)
                logger.warning("%s 缺少日线 %s", code, ",".join(d.isoformat() for d in sorted(gaps)))
    finally:
        for worker in workers:
            worker.close()
    market._read_closes.cache_clear()
    return result
