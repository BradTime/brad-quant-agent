"""Read-only, session-aligned data quality for light research (not execution)."""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import UTC, date, datetime, time
from statistics import mean

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core.ohlc import InvalidOHLCError, validate_ohlc
from app.core.tz import MARKET_TZ
from app.models.market import (
    AdjustFactor,
    DailyBar,
    Instrument,
    InstrumentStatusHistory,
    InstrumentSuspensionDaily,
)
from app.providers.eod import is_stock


def observed_at(value: datetime) -> datetime:
    # SQLite drops the zone on UTC timestamps; PostgreSQL returns aware datetimes.
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).astimezone(MARKET_TZ)


def bar_issue(row: DailyBar, cutoff: datetime) -> str | None:
    if not (row.source or "").strip() or row.source == "ci_fixture":
        return "来源不可核实"
    close = datetime.combine(row.trade_date, time(15), MARKET_TZ)
    if not row.fetched_at or not close <= observed_at(row.fetched_at) <= cutoff:
        return "收盘数据时点异常"
    try:
        checked = validate_ohlc(
            open_value=row.open, high_value=row.high, low_value=row.low, close_value=row.close,
            volume=row.volume, amount=row.amount, code=row.code, bar_time=row.trade_date,
        )
    except InvalidOHLCError:
        return "价格或量额异常"
    if not checked.volume or not checked.amount:
        return "缺少有效成交量额"
    return None


def price_evidence(row: DailyBar) -> dict:
    return {
        "tradeDate": row.trade_date.isoformat(),
        "source": row.source,
        "fetchedAt": observed_at(row.fetched_at).isoformat(),
        "open": float(row.open),
        "high": float(row.high),
        "low": float(row.low),
        "close": float(row.close),
        "volume": row.volume,
        "amount": float(row.amount),
    }


def full_day_halt(reason: str | None) -> bool:
    # suspend_d can mean an intraday interruption. A positive bar is not by
    # itself inconsistent with that evidence.
    return (reason or "").strip() in {"tradestatus=0", "全天停牌", "全天"}


def _bad_factor(row: AdjustFactor) -> bool:
    values = [v for v in (row.back_adjust_factor, row.adjust_factor) if v is not None]
    return (
        not values
        or any(not v.is_finite() or v <= 0 for v in values)
        or (row.source == "tushare" and len(set(values)) > 1)
    )


def _assess(code, member, instrument, days, bars, halts, states, factors, cutoff, evidence):
    day = days[-1]
    listed = instrument.list_date if instrument else None
    delisted = instrument.delist_date if instrument else None
    stock = is_stock(code) and (instrument is None or instrument.security_type == "stock")
    valid = {}
    errors = {}
    risks = []
    for d, bar in bars.items():
        issue = bar_issue(bar, cutoff)
        if (listed and d < listed) or (delisted and d >= delisted):
            issue = "行情与上市区间冲突"
        if d in halts and full_day_halt(halts[d]):
            issue = "成交与全天停牌证据冲突"
        if issue:
            errors[d] = issue
        else:
            valid[d] = bar

    # Price-only observations never impute an absent adjustment factor. An
    # existing contradictory factor/status must not be used to form a signal.
    target_states = set()
    for d in days:
        warnings = {
            s.status_type for s in states
            if s.start_date <= d and (s.end_date is None or s.end_date >= d)
        }
        if len(warnings) > 1 or ("suspended" in warnings and d in valid):
            errors[d] = "风险状态记录冲突"
        if d in factors and _bad_factor(factors[d]):
            errors[d] = "复权因子异常"
        if d in errors:
            valid.pop(d, None)
        if d == day:
            target_states = warnings
            if warnings & {"st", "star_st"}:
                risks.append("ST 风险警示")
            if warnings & {"delisting", "delisted"} or (delisted and delisted <= day):
                risks.append("退市风险")
            if d in valid and d in halts:
                risks.append("有盘中临停记录")
            if d in valid and valid[d].high == valid[d].low:
                risks.append("一字板或无日内价差")

    if day in errors:
        status, reason = "conflict", errors[day]
    elif day in valid:
        status, reason = "valid", None
    elif day in halts or "suspended" in target_states:
        status, reason = "suspended", "确认停牌"
    elif (listed and day < listed) or (delisted and day >= delisted):
        status, reason = "unlisted", "不在上市区间"
    else:
        status, reason = "missing", "缺少目标日行情"

    consecutive = 0
    for d in reversed(days):
        if d not in valid:
            break
        consecutive += 1
    latest = valid[max(valid)] if valid else None
    change = None
    if consecutive >= 2:
        change = float((valid[day].close / valid[days[-2]].close - 1) * 100)
    short_listing = bool(listed and days[0] < listed <= day)
    if short_listing:
        risks.append(f"上市不足 {len(days)} 个交易日")
    if not stock:
        risks.append("非普通股票，不参与方向观察")
    if consecutive < 5 and any(d in errors for d in days[-5:-1]):
        risks.append("近五日存在数据冲突")
    item = {
        "code": code,
        "name": (instrument.name if instrument else "") or member.get("name") or code,
        "holding": bool(member.get("quantity")),
        "quantity": member.get("quantity", 0),
        "watchlist": bool(member.get("watchlist")),
        "status": status,
        "reason": reason,
        "risks": risks,
        "riskExcluded": not stock or bool(target_states & {"st", "star_st", "delisting", "delisted"}),
        "shortListing": short_listing,
        "available": len(valid),
        "consecutive": consecutive,
        "latest": price_evidence(latest) if latest else None,
        "changePercent": change,
    }
    if evidence:
        item["bars"] = [price_evidence(valid[d]) for d in days[-5:] if d in valid]
    return item


def inspect_members(
    db: Session,
    members: dict[str, dict],
    days: list[date],
    cutoff: datetime,
    *,
    evidence: bool = False,
) -> list[dict]:
    """Batch by pool, never by available quotes. `days` comes from the XSHG calendar."""
    if not members:
        return []
    codes = list(members)
    instruments = {r.code: r for r in db.scalars(select(Instrument).where(Instrument.code.in_(codes)))}
    bars = defaultdict(dict)
    for row in db.scalars(select(DailyBar).where(
        DailyBar.code.in_(codes), DailyBar.trade_date.in_(days), DailyBar.source != "ci_fixture"
    )):
        bars[row.code][row.trade_date] = row
    halts = defaultdict(dict)
    for row in db.scalars(select(InstrumentSuspensionDaily).where(
        InstrumentSuspensionDaily.code.in_(codes),
        InstrumentSuspensionDaily.trade_date.in_(days),
        InstrumentSuspensionDaily.fetched_at <= cutoff.astimezone(UTC),
    )):
        halts[row.code][row.trade_date] = row.reason
    states = defaultdict(list)
    history = InstrumentStatusHistory
    for row in db.scalars(select(history).where(
        history.code.in_(codes), history.start_date <= days[-1],
        or_(history.end_date.is_(None), history.end_date >= days[0]),
        or_(history.announced_date.is_(None), history.announced_date <= cutoff.date()),
        history.fetched_at <= cutoff.astimezone(UTC),
    )):
        states[row.code].append(row)
    factors = defaultdict(dict)
    for row in db.scalars(select(AdjustFactor).where(
        AdjustFactor.code.in_(codes), AdjustFactor.ex_date.in_(days),
        AdjustFactor.fetched_at <= cutoff.astimezone(UTC),
    )):
        factors[row.code][row.ex_date] = row
    return [
        _assess(code, members[code], instruments.get(code), days, bars[code], halts[code],
                states[code], factors[code], cutoff, evidence)
        for code in sorted(codes, key=lambda c: (not members[c].get("quantity"), c))
    ]


def summarize(items: list[dict], window: int) -> dict:
    total = len(items)
    counts = Counter(item["status"] for item in items)
    valid = counts["valid"]
    five = sum(item["consecutive"] >= 5 for item in items)
    complete = sum(item["consecutive"] >= window for item in items)
    return {
        "total": total, "valid": valid, "consecutive5": five, "complete": complete,
        "window": window,
        "coverage": valid / total if total else None,
        "windowCoverage": complete / total if total else None,
        "suspended": counts["suspended"], "missing": counts["missing"],
        "conflicts": counts["conflict"], "unlisted": counts["unlisted"],
        "shortListing": sum(item["shortListing"] for item in items),
        "missingCodes": [i["code"] for i in items if i["status"] == "missing"],
        "conflictCodes": [i["code"] for i in items if i["status"] == "conflict"],
        "sources": dict(Counter(i["latest"]["source"] for i in items if i["status"] == "valid")),
    }


def screen_inputs(items: list[dict], *, include_risk_excluded: bool = False) -> list[dict]:
    """Five unadjusted closes, four prior amounts, no interpolation across gaps.

    Risk-excluded names stay out of observational shortlists. The light panel asks
    for them explicitly so a price hypothesis can still be formed and then vetoed.
    """
    inputs = []
    for item in items:
        if item["consecutive"] < 5 or (item["riskExcluded"] and not include_risk_excluded):
            continue
        bars = item["bars"]
        last = bars[-1]
        if last["high"] == last["low"]:
            continue
        inputs.append({
            "code": item["code"],
            "momentum": round(last["close"] / bars[0]["close"] - 1, 6),
            "relativeAmount": round(last["amount"] / mean(b["amount"] for b in bars[:-1]), 4),
            "maxRange": round(max(b["high"] / b["low"] - 1 for b in bars), 6),
            "amount": last["amount"],
        })
    return inputs


def target_results(db: Session, codes: list[str], target: date, now: datetime) -> dict:
    """Settle only the exact target bar. Separately identify late observations."""
    items = inspect_members(db, {c: {} for c in codes}, [target], now)
    results = {}
    for item in items:
        bar = item["latest"]
        reason = item["reason"]
        status = item["status"]
        if status == "valid":
            if datetime.fromisoformat(bar["fetchedAt"]).date() > target:
                status, reason = "late", "行情迟到，需核实"
            elif bar["high"] == bar["low"]:
                status, reason = "locked", "一字板或无日内价差"
            else:
                status = "verified"
        results[item["code"]] = {
            "status": status, "reason": reason, "bar": bar,
            "return": bar["close"] / bar["open"] - 1 if status == "verified" else None,
        }
    return results
