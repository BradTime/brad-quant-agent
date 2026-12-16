"""Prospective screening only. Never submit orders or reconstruct past picks."""

import json
import logging
import statistics
from collections import Counter

from sqlalchemy import select

from app.core.config import settings
from app.core.ohlc import validate_ohlc
from app.core.tz import market_now
from app.db.session import SessionLocal
from app.models.market import DailyBar, ForwardScreen, Instrument
from app.providers.eod import is_stock
from app.services import market

logger = logging.getLogger(__name__)


def candidates(db, day):
    days = market.recent_sessions(day, 5)
    listed = set(
        c
        for c in db.scalars(
            select(Instrument.code).where(
                Instrument.status == "listed", Instrument.security_type == "stock"
            )
        )
        if is_stock(c)
    )
    if not listed:
        return [], 0
    prices = {}
    for row in db.scalars(
        select(DailyBar).where(DailyBar.trade_date.in_(days), DailyBar.source != "ci_fixture")
    ):
        if row.code not in listed or not row.volume or not row.amount:
            continue
        try:
            validate_ohlc(
                open_value=row.open,
                high_value=row.high,
                low_value=row.low,
                close_value=row.close,
                volume=row.volume,
                amount=row.amount,
                code=row.code,
                bar_time=row.trade_date,
            )
        except ValueError:
            continue
        prices.setdefault(row.code, {})[row.trade_date] = row

    pool = []
    covered = 0
    for code, series in prices.items():
        if day not in series:
            continue
        if len(series) != 5:
            continue
        covered += 1
        bars = [series[d] for d in days]
        last = bars[-1]
        if last.high == last.low:
            continue
        move = float(last.close / bars[0].close) - 1
        risk = max(float(b.high / b.low) - 1 for b in bars)
        liquidity = float(last.amount) / float(statistics.mean(b.amount for b in bars[:-1]))
        pool.append(
            dict(
                code=code,
                momentum=round(move, 6),
                relativeAmount=round(liquidity, 4),
                maxRange=round(risk, 6),
                amount=float(last.amount),
            )
        )
    return pool, covered / len(listed)


def shortlist(pool):
    # Rank each dimension separately to avoid mixing incompatible units.
    votes = Counter()
    for key, direction in (("momentum", -1), ("relativeAmount", -1), ("maxRange", 1)):
        for rank, item in enumerate(sorted(pool, key=lambda x: (direction * x[key], x["code"]))):
            votes[item["code"]] += rank
    return sorted(pool, key=lambda x: (votes[x["code"]], x["code"]))[:15]


def ai_panel(pool):
    from app.ai.deepseek import completion_options, get_client

    client = get_client().with_options(timeout=30, max_retries=0)
    eligible = {row["code"] for row in pool}
    votes = Counter()
    ballots = {}
    for lens in ("短期价格动量", "成交额变化", "振幅和下行风险"):
        prompt = f"""从{lens}角度独立选择下一交易日开盘至收盘收益可能为正的股票。
仅用下列五个交易日的数据。momentum 是区间收益，relativeAmount 为当日成交额相对前四日均值的倍数，
maxRange 为最大单日高低价振幅。仅输出最多五个候选代码构成的 JSON 数组，可以弃权。
{json.dumps(pool)}"""
        reply = client.chat.completions.create(
            model=settings.deepseek_model,
            messages=[{"role": "user", "content": prompt}],
            **completion_options(),
        )
        codes = json.loads(reply.choices[0].message.content)
        if (
            not isinstance(codes, list)
            or len(codes) > 5
            or any(not isinstance(c, str) or c not in eligible for c in codes)
        ):
            raise ValueError("模型返回了候选池外的代码或无效格式")
        ballots[lens] = sorted(set(codes))
        votes.update(ballots[lens])
    return [r["code"] for r in pool if votes[r["code"]] >= 2][:5], ballots


def settle(db, today):
    for screen in db.scalars(
        select(ForwardScreen)
        .where(ForwardScreen.target_date <= today, ForwardScreen.outcomes_json.is_(None))
        .with_for_update()
    ):
        picks = json.loads(screen.picks_json)
        wanted = set(picks["rule"] + picks["ai"])
        outcomes = {}
        for row in db.scalars(
            select(DailyBar).where(
                DailyBar.trade_date == screen.target_date,
                DailyBar.code.in_(wanted),
                DailyBar.source != "ci_fixture",
            )
        ):
            if not row.volume or row.high == row.low:
                continue
            try:
                checked = validate_ohlc(
                    open_value=row.open,
                    high_value=row.high,
                    low_value=row.low,
                    close_value=row.close,
                    volume=row.volume,
                    amount=row.amount,
                    code=row.code,
                    bar_time=row.trade_date,
                )
            except ValueError:
                continue
            outcomes[row.code] = float(checked.close / checked.open) - 1
        # Never replace a missing session with a later bar. Retry incomplete baskets.
        if outcomes.keys() == wanted:
            screen.outcomes_json = json.dumps(outcomes)


def run_daily():
    now = market_now()
    day = now.date()
    calendar = market._xshg_calendar()
    if now.hour < 15 or not calendar.is_session(day.isoformat()):
        return {"status": "closed_window"}
    with SessionLocal.begin() as db:
        settle(db, day)
    with SessionLocal() as db:
        if db.get(ForwardScreen, day):
            return {"status": "recorded"}
        pool, coverage = candidates(db, day)
    if coverage < 0.9 or len(pool) < 5:
        return {"status": "insufficient_data", "coverage": coverage, "eligible": len(pool)}
    selected = shortlist(pool)
    ai, ballots = [], {}
    if settings.light_ai_enabled:
        try:
            ai, ballots = ai_panel(selected)
        except Exception as exc:
            logger.warning("模型评议不可用 %s", type(exc).__name__)
    picks = dict(
        rule=[x["code"] for x in selected[:5]],
        ai=ai,
        ballots=ballots,
        model=settings.deepseek_model if ballots else None,
        inputs=selected,
        coverage=coverage,
        eligible=len(pool),
    )
    recorded = market_now()
    if recorded.date() != day:
        return {"status": "expired"}
    with SessionLocal.begin() as db:
        db.add(
            ForwardScreen(
                signal_date=day,
                target_date=calendar.next_session(day.isoformat()).date(),
                recorded_at=recorded,
                picks_json=json.dumps(picks, ensure_ascii=False),
            )
        )
    return {"status": "created", **picks}


def performance(baskets):
    equity = peak = 1.0
    drawdown = 0.0
    hits = samples = 0
    for returns in baskets:
        if not returns:
            continue
        samples += len(returns)
        hits += sum(v > 0 for v in returns)
        equity *= 1 + statistics.mean(returns)
        peak = max(peak, equity)
        drawdown = max(drawdown, 1 - equity / peak)
    return dict(
        samples=samples,
        hitRate=hits / samples if samples else None,
        grossReturn=equity - 1 if samples else None,
        maxDrawdown=drawdown if samples else None,
    )


def report():
    with SessionLocal() as db:
        rows = list(db.scalars(select(ForwardScreen).order_by(ForwardScreen.signal_date)))
    baskets = {"rule": [], "ai": []}
    latest = None
    pending = 0
    for row in rows:
        picks = json.loads(row.picks_json)
        outcome = json.loads(row.outcomes_json) if row.outcomes_json else None
        latest = dict(
            signalDate=row.signal_date.isoformat(),
            targetDate=row.target_date.isoformat(),
            rule=picks["rule"],
            ai=picks["ai"],
            coverage=picks["coverage"],
            model=picks["model"],
            outcomes=outcome,
        )
        if outcome is None:
            pending += 1
            continue
        for kind in baskets:
            baskets[kind].append([outcome[c] for c in picks[kind]])
    return dict(
        latest=latest,
        pending=pending,
        settled=len(rows) - pending,
        **{k: performance(v) for k, v in baskets.items()},
    )
