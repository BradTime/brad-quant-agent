"""Prospective screening only. Never submit orders or reconstruct past picks."""

import json
import logging
import statistics
from collections import Counter

from sqlalchemy import select

from app.core.config import settings
from app.core.tz import market_now
from app.db.session import SessionLocal
from app.models.market import ForwardScreen
from app.models.research import ResearchPoolDay
from app.services import market, rate_limit, research_pools, research_quality

logger = logging.getLogger(__name__)


def candidates(db, snapshot, now):
    days = market.recent_sessions(snapshot.trade_date, 5)
    members = research_pools.snapshot_members(snapshot)
    items = research_quality.inspect_members(db, members, days, now, evidence=True)
    coverage = sum(i["consecutive"] >= 5 for i in items) / len(items) if items else 0
    return research_quality.screen_inputs(items), coverage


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
        results = research_quality.target_results(db, sorted(wanted), screen.target_date, market_now())
        outcomes = {code: r["return"] for code, r in results.items() if r["status"] == "verified"}
        # Never replace a missing session with a later bar. Retry incomplete baskets.
        if outcomes.keys() == wanted:
            screen.outcomes_json = json.dumps(outcomes)


def settle_due():
    with SessionLocal.begin() as db:
        settle(db, research_pools.close_day(market_now()))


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
        snapshot = db.get(ResearchPoolDay, ("market", day))
        if not settings.light_market_enabled or not snapshot or snapshot.source == "local":
            return {"status": "insufficient_data", "reason": "缺少已核实的当日市场清单"}
        pool, coverage = candidates(db, snapshot, now)
    if coverage < 0.9 or len(pool) < 5:
        return {"status": "insufficient_data", "coverage": coverage, "eligible": len(pool)}
    selected = shortlist(pool)
    ai, ballots = [], {}
    ai_status = "disabled"
    if settings.light_ai_enabled:
        try:
            if rate_limit.ai_cost_gate("light-public", "screen", quota=1):
                ai_status = "budget_blocked"
            else:
                ai, ballots = ai_panel(selected)
                ai_status = "selected" if ai else "abstained"
        except Exception as exc:
            ai_status = "failed"
            logger.warning("模型评议不可用 %s", type(exc).__name__)
    picks = dict(
        poolVersion=snapshot.version,
        aiStatus=ai_status,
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
            aiStatus=picks.get("aiStatus"),
            poolVersion=picks.get("poolVersion"),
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
