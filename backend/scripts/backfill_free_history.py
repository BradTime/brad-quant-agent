"""Append missing XSHG sessions from BaoStock, preserving prior source rows."""

from __future__ import annotations

import argparse
import json
import time
from bisect import bisect_right
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.core.config import settings
from app.core.dtutil import parse_date
from app.db.session import SessionLocal
from app.models.ingestion import IngestionRun, TushareBootstrapDailyManifest
from app.models.market import (
    AdjustFactor,
    DailyBar,
    Instrument,
    InstrumentStatusHistory,
    InstrumentSuspensionDaily,
)
from app.providers import symbols
from app.providers.base import BarDTO
from app.providers.eod import HistoryLoginError, Worker, is_stock
from app.services import ingest, market
from app.services.eod import INDEX_NAMES


def catalog(path, start, end):
    stocks = {}
    for raw, name, listed, out, kind, status in json.loads(path.read_text()):
        code = symbols.from_baostock(raw)
        if kind != "1" or not is_stock(code):
            continue
        first, last = parse_date(listed), parse_date(out)
        if not first or first > end or (last and last < start):
            continue
        stocks[code] = dict(
            code=code,
            name=name,
            exchange=code[-2:],
            security_type="stock",
            list_date=first,
            delist_date=last,
            source="baostock",
            status="listed" if status == "1" else "delisted",
        )
    if not stocks:
        raise ValueError("股票清单为空")
    return stocks


def aligned_factors(code, raw, days, anchor):
    """Keep the local cumulative scale across a provider change."""
    points = {}
    for symbol, stamp, _, back, _ in raw:
        value = Decimal(back)
        day = date.fromisoformat(stamp)
        if (
            symbols.from_baostock(symbol) != code
            or not value.is_finite()
            or value <= 0
            or day in points
        ):
            raise ValueError("invalid adjustment history")
        points[day] = value
    dates = sorted(points)

    def factor(day):
        pos = bisect_right(dates, day)
        return points[dates[pos - 1]] if pos else Decimal(1)

    scale = Decimal(1)
    if anchor:
        stamp, previous = anchor
        if previous is None or previous <= 0:
            raise ValueError("invalid previous factor")
        scale = previous / factor(stamp)
    result = {}
    for day in days:
        value = (factor(day) * scale).quantize(Decimal("0.000001"))
        if value <= 0:
            raise ValueError("invalid scaled factor")
        result[day] = value
    return result


def decode(code, rows, expected, index=False):
    bars, suspended, states = {}, set(), {}
    for row in rows:
        stamp, op, high, low, close, volume, amount, *flags = row
        day = date.fromisoformat(stamp)
        if day not in expected or day in bars or day in suspended:
            raise ValueError(f"unexpected session {day}")
        if not index:
            trade, st = flags
            if trade not in ("0", "1") or st not in ("0", "1"):
                raise ValueError(f"invalid status {day}")
            states[day] = "st" if st == "1" else "normal"
            if trade == "0":
                suspended.add(day)
                continue
        bar = BarDTO(
            code=code,
            dt=datetime.fromisoformat(stamp),
            open=op,
            high=high,
            low=low,
            close=close,
            volume=volume,
            amount=amount,
        )
        fields = ingest._validated_bar_fields(bar, code)
        if not fields["volume"] or not fields["amount"]:
            raise ValueError(f"missing turnover {day}")
        bars[day] = fields
    missing = expected - bars.keys() - suspended
    if missing:
        raise ValueError(f"missing {len(missing)} sessions from {min(missing)}")
    return bars, suspended, states


def status_intervals(states, history):
    new, conflicts = [], []
    for day, status in sorted(states.items()):
        old = next(
            (h for h in history if h.start_date <= day and (not h.end_date or day <= h.end_date)),
            None,
        )
        if old:
            if (old.status_type in ("st", "star_st")) != (status == "st"):
                conflicts.append(day.isoformat())
            continue
        if (
            new
            and new[-1]["status_type"] == status
            and not any(new[-1]["end_date"] < h.start_date <= day for h in history)
        ):
            new[-1]["end_date"] = day
        else:
            new.append(dict(start_date=day, end_date=day, status_type=status))
    return new, conflicts


def append_rows(session, model, rows):
    if not rows:
        return 0
    result = session.execute(
        insert(model).values(rows).on_conflict_do_nothing().returning(model.code)
    )
    return len(result.all())


def process(worker, item, sessions):
    code = item["code"]
    index = item["security_type"] == "index"
    days = {
        d
        for d in sessions
        if (not item.get("list_date") or d >= item["list_date"])
        and (not item.get("delist_date") or d < item["delist_date"])
    }
    if not days:
        return {"skipped": True}
    first, last = min(days), max(days)
    with SessionLocal() as db:
        existing = set(
            db.scalars(
                select(DailyBar.trade_date).where(
                    DailyBar.code == code,
                    DailyBar.trade_date.between(first, last),
                    DailyBar.source != "ci_fixture",
                )
            )
        )
        halted = set(
            db.scalars(
                select(InstrumentSuspensionDaily.trade_date).where(
                    InstrumentSuspensionDaily.code == code,
                    InstrumentSuspensionDaily.trade_date.between(first, last),
                )
            )
        )
        factors = dict(
            db.execute(
                select(AdjustFactor.ex_date, AdjustFactor.back_adjust_factor).where(
                    AdjustFactor.code == code, AdjustFactor.ex_date.between(first, last)
                )
            ).all()
        )
        history = list(
            db.scalars(
                select(InstrumentStatusHistory)
                .where(InstrumentStatusHistory.code == code)
                .order_by(InstrumentStatusHistory.start_date.desc())
            )
        )
    # suspend_d also records intraday halts. Keep both pieces of evidence.
    halted -= existing
    if any(v is None or v <= 0 for v in factors.values()):
        raise ValueError("invalid existing factor")
    gaps = days - existing - halted
    if not index:
        gaps |= days - factors.keys()
        gaps |= {
            d
            for d in days
            if not any(h.start_date <= d and (not h.end_date or d <= h.end_date) for h in history)
        }
    if not gaps:
        if not index:
            with ingest._code_backfill_lock(code):
                audit(code, first, last, len(existing & days), len(days))
        return {"skipped": True}
    start = min(gaps)
    expected = {d for d in days if d >= start}
    rows, raw = worker.request(code, last, start=start, index=index)
    bars, suspensions, states = decode(code, rows, expected, index)
    if suspensions & existing or halted & bars.keys():
        raise ValueError("suspension conflict")
    prior = max((d for d in factors if d < start), default=None)
    anchor = (prior, factors[prior]) if prior else None
    if not anchor and factors:
        stamp = min(factors)
        anchor = (stamp, factors[stamp])
    aligned = aligned_factors(code, raw, expected, anchor) if not index else {}
    intervals, conflicts = status_intervals(states, history)
    if conflicts:
        raise ValueError(f"ST conflict {conflicts[0]}")
    stamp = ingest._now()
    base = dict(code=code, source="baostock", fetched_at=stamp)
    with ingest._code_backfill_lock(code):
        with SessionLocal.begin() as db:
            append_rows(db, Instrument, [item])
            daily = append_rows(
                db,
                DailyBar,
                [
                    dict(**base, trade_date=d, **fields)
                    for d, fields in bars.items()
                    if d not in existing
                ],
            )
            adjust = append_rows(
                db,
                AdjustFactor,
                [
                    dict(**base, ex_date=d, adjust_factor=v, back_adjust_factor=v)
                    for d, v in aligned.items()
                    if d not in factors
                ],
            )
            susp = append_rows(
                db,
                InstrumentSuspensionDaily,
                [dict(**base, trade_date=d, reason="tradestatus=0") for d in suspensions - halted],
            )
            statuses = append_rows(
                db, InstrumentStatusHistory, [dict(**base, **i) for i in intervals]
            )
            if daily != len(bars.keys() - existing) or adjust != len(
                aligned.keys() - factors.keys()
            ):
                raise ValueError("concurrent write or fixture conflict")
        if not index:
            audit(
                code,
                first,
                last,
                len((existing | bars.keys()) & days),
                len(days) if not index else 0,
            )
    return dict(
        daily=daily,
        adjust=adjust,
        suspended=susp,
        status=statuses,
        start=start.isoformat(),
        end=last.isoformat(),
    )


def audit(code, first, last, daily, adjust):
    run_id = uuid4().hex
    start, end = first.isoformat(), last.isoformat()
    datasets = {}
    for key, period, count in [("daily", "1d", daily), ("adjust", "adjust", adjust)]:
        if count:
            info = ingest._dataset_audit_template(run_id, period, start, end)
            info.update(
                ingest._completed_dataset_audit(run_id, code, key, count, start, end, period)
            )
            datasets[key] = info
    # Same composite coverage convention as bootstrap_prediction_market.bootstrap_audits.
    # The audit and backtest queries both exclude ci_fixture rows.
    if not daily or not adjust:
        raise ValueError("no verified coverage")
    with SessionLocal.begin() as db:
        for entry in datasets.values():
            entry["sourceOperation"] = "free_history_coverage"
        floors = [datetime.fromisoformat(x["fetchedAtFloor"]) for x in datasets.values()]
        previous = db.scalar(
            select(IngestionRun)
            .where(
                IngestionRun.code == code,
                IngestionRun.start_date == first,
                IngestionRun.end_date == last,
                IngestionRun.status == "ready",
            )
            .order_by(IngestionRun.completed_at.desc())
            .limit(1)
        )
        if previous:
            old = json.loads(previous.datasets_json)
            if all(
                {**old.get(key, {}), "runId": run_id} == value for key, value in datasets.items()
            ):
                return
        db.add(
            IngestionRun(
                id=run_id,
                code=code,
                start_date=first,
                end_date=last,
                status="ready",
                datasets_json=json.dumps(datasets),
                error_json="{}",
                started_at=min(floors),
                completed_at=ingest._now(),
            )
        )


def process_with_retry(worker, item, sessions, login_wait):
    deadline = None
    delay = 30
    retries = 0
    while True:
        try:
            return process(worker, item, sessions)
        except HistoryLoginError:
            worker.close()
            if deadline is None:
                deadline = time.monotonic() + login_wait
            left = int(deadline - time.monotonic())
            if left <= 0:
                raise
            print(f"{item['code']} BaoStock 登录失败，{min(delay, left)} 秒后重试", flush=True)
            time.sleep(min(delay, left))
            delay = min(delay * 2, 300)
        except (EOFError, TimeoutError, RuntimeError, BrokenPipeError):
            if retries:
                raise
            retries += 1
            worker.close()
            time.sleep(3)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", type=date.fromisoformat, required=True)
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    parser.add_argument("--catalog", type=Path, required=True)
    parser.add_argument("--log", type=Path, required=True)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--codes", nargs="+")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--login-wait", type=int, default=30, help="登录失败时等待重试的秒数上限")
    parser.add_argument(
        "--fetch-catalog", action="store_true", help="下载包含退市证券的 BaoStock 基础表"
    )
    args = parser.parse_args()
    if args.end > market._closed_through() or args.start > args.end:
        parser.error("区间必须已收盘")
    sessions = [
        ts.date()
        for ts in market._xshg_calendar().sessions_in_range(
            args.start.isoformat(), args.end.isoformat()
        )
    ]
    if args.fetch_catalog:
        import baostock.common.contants as constants

        from app.providers.baostock_provider import _bs_session, _collect

        previous = constants.BAOSTOCK_PER_PAGE_COUNT
        try:
            constants.BAOSTOCK_PER_PAGE_COUNT = 80
            with _bs_session() as bs:
                response = bs.query_stock_basic()
                rows = _collect(response)
                if not rows or len(response.data) >= 80:
                    raise RuntimeError("证券清单分页不完整")
            temporary = args.catalog.with_suffix(".tmp")
            temporary.write_text(json.dumps(rows, ensure_ascii=False))
            temporary.replace(args.catalog)
        finally:
            constants.BAOSTOCK_PER_PAGE_COUNT = previous
    stocks = catalog(args.catalog, args.start, args.end)
    with SessionLocal() as db:
        frozen = set(
            db.scalars(
                select(TushareBootstrapDailyManifest.trade_date).where(
                    TushareBootstrapDailyManifest.trade_date.between(args.start, args.end)
                )
            )
        )
    index_days = [d for d in sessions if d not in frozen]
    for code in settings.index_code_list:
        stocks[code] = dict(
            code=code,
            name=INDEX_NAMES.get(code, code),
            security_type="index",
            exchange=code[-2:],
            source="baostock",
        )
    preferred = ingest.watchlist_codes() + settings.index_code_list
    codes = args.codes or list(
        dict.fromkeys([c for c in preferred if c in stocks] + sorted(stocks))
    )
    codes = codes[: args.limit]
    print(f"{len(codes)} symbols, {len(sessions)} sessions", flush=True)
    if not args.apply:
        return 0
    worker = Worker("baostock")
    errors = consecutive = 0
    try:
        with args.log.open("a", buffering=1) as log:
            for i, code in enumerate(codes, 1):
                try:
                    index = stocks[code]["security_type"] == "index"
                    result = process_with_retry(
                        worker, stocks[code], index_days if index else sessions, args.login_wait
                    )
                    if index:
                        result["protectedSessions"] = len(sessions) - len(index_days)
                    consecutive = 0
                except HistoryLoginError:
                    print(f"登录超时，已停在 {code}，尚未处理该标的", flush=True)
                    return 2
                except Exception as exc:
                    errors += 1
                    consecutive += 1
                    result = {
                        "error": type(exc).__name__,
                        "reason": str(exc)[:120]
                        if isinstance(exc, (ValueError, RuntimeError))
                        else "",
                    }
                    time.sleep(1)
                record = dict(code=code, n=i, total=len(codes), **result)
                print(json.dumps(record, ensure_ascii=False), file=log)
                if i <= 5 or i % 50 == 0 or "error" in result:
                    print(record, flush=True)
                if consecutive >= 10:
                    break
    finally:
        worker.close()
    return int(errors > 0)


if __name__ == "__main__":
    raise SystemExit(main())
