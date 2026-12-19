"""Local, holdings-first research digest. No live quotes or model requests."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.tz import MARKET_TZ
from app.models.brief import MorningBrief
from app.models.extra import CapitalFlowVintage, FinancialSummary, NewsItem
from app.models.trading import SimTrade
from app.services import market, research_pools, research_quality


def scheduled_id(user_id: str, day: date) -> str:
    return uuid5(NAMESPACE_URL, f"local-personal-brief:{user_id}:{day}").hex


def _delivery(db, user_id, now, state):
    scheduled = time(settings.brief_cron_hour, settings.brief_cron_minute)
    row = db.get(MorningBrief, scheduled_id(user_id, now.date()))
    result = {"scheduledFor": scheduled.strftime("%H:%M")}
    if row and row.user_id == user_id:
        result.update(status=row.status, id=row.id,
                      generatedAt=research_quality.observed_at(row.generated_at).isoformat())
    elif state == "holiday":
        result["status"] = "holiday"
    elif not settings.enable_scheduler or not settings.enable_brief_scheduler:
        result["status"] = "disabled"
    else:
        result["status"] = "scheduled" if now.time() < scheduled else "not_run"
    return result


def _latest(db, model, codes, filters, order):
    # Limit in SQL, not by taking the first N rows across the whole watchlist.
    ranked = select(
        model.id, func.row_number().over(partition_by=model.code, order_by=order).label("n")
    ).where(model.code.in_(codes), *filters).subquery()
    return {row.code: row for row in db.scalars(
        select(model).join(ranked, ranked.c.id == model.id).where(ranked.c.n == 1)
    )}


def summary(db: Session, user_id: str, now: datetime) -> dict:
    panel = research_pools.panel(db, "core", user_id, now, live=True)
    items = panel["items"]
    day = date.fromisoformat(panel["tradeDate"])
    digest = {
        "enabled": True, "scope": "user", "engine": "local", "items": items,
        "tradeDate": panel["tradeDate"], "generatedAt": panel["generatedAt"],
        "lastSyncedAt": panel["lastSyncedAt"], "version": panel["version"],
        "marketState": panel["marketState"], "syncStatus": panel["sync"]["status"],
        "delivery": _delivery(db, user_id, now, panel["marketState"]),
    }
    if not items:
        return digest
    codes = [r["code"] for r in items]
    cutoff = now.astimezone(UTC)
    published_by = now.astimezone(MARKET_TZ).replace(tzinfo=None)
    news = _latest(db, NewsItem, codes, [
        NewsItem.published_at.between(published_by - timedelta(days=30), published_by),
        NewsItem.fetched_at <= cutoff,
    ], [NewsItem.published_at.desc(), NewsItem.id.desc()])
    financials = _latest(db, FinancialSummary, codes, [
        FinancialSummary.report_date <= day, FinancialSummary.available_at <= cutoff,
    ], [FinancialSummary.report_date.desc(), FinancialSummary.available_at.desc(),
        FinancialSummary.fetched_at.desc(), FinancialSummary.id.desc()])
    flows = _latest(db, CapitalFlowVintage, codes, [
        CapitalFlowVintage.trade_date.in_(market.recent_sessions(day, 20)),
        CapitalFlowVintage.available_at <= cutoff,
    ], [CapitalFlowVintage.trade_date.desc(), CapitalFlowVintage.available_at.desc(),
        CapitalFlowVintage.id.desc()])
    start = datetime.combine(day, time.min, MARKET_TZ).astimezone(UTC)
    changes = {}
    for trade in db.scalars(select(SimTrade).where(
        SimTrade.user_id == user_id, SimTrade.code.in_(codes),
        SimTrade.traded_at >= start, SimTrade.traded_at < start + timedelta(days=1),
        SimTrade.traded_at <= cutoff,
    )):
        changes[trade.code] = changes.get(trade.code, 0) + (
            trade.qty if trade.side == "buy" else -trade.qty
        )
    for item in items:
        code = item["code"]
        item["netShares"] = changes.get(code)
        if row := news.get(code):
            item["news"] = {
                "title": row.title, "source": row.source_name or row.source,
                "publishedAt": row.published_at.replace(tzinfo=MARKET_TZ).isoformat(),
                "fetchedAt": research_quality.observed_at(row.fetched_at).isoformat(),
            }
        if row := financials.get(code):
            item["financial"] = {
                "reportDate": row.report_date.isoformat(), "source": row.source,
                "roe": market._f(row.roe), "availableAt": research_quality.observed_at(row.available_at).isoformat(),
            }
        if row := flows.get(code):
            item["flow"] = {
                "tradeDate": row.trade_date.isoformat(), "source": row.source,
                "mainNet": market._f(row.main_net),
                "availableAt": research_quality.observed_at(row.available_at).isoformat(),
            }
    items.sort(key=lambda r: (
        not r["holding"], not (r["risks"] or r["reason"]),
        -abs(r["changePercent"] or 0), r["code"],
    ))
    return digest


def render(digest: dict) -> str:
    """Both archived local text and the optional manual brief use the same dated facts."""
    lines = [f"行情目标日：{digest['tradeDate']} · 未复权收盘价（元）"]
    if not digest["items"]:
        lines.append("暂无标的。请[添加自选](/market)或[查看模拟持仓](/sim)。")
    for holding, title in ((True, "模拟持仓与风险"), (False, "其他自选")):
        rows = [r for r in digest["items"] if r["holding"] == holding]
        if not rows:
            continue
        lines.append(f"\n### {title}")
        for row in rows:
            code = row["code"]
            facts = [f"[{code}](/market/{code})"]
            if holding:
                facts.append(f"持有 {row['quantity']} 股" + (" · 自选" if row["watchlist"] else ""))
            if row["netShares"] is not None:
                facts.append(f"目标日净变动 {row['netShares']:+d} 股")
            if row["reason"]:
                facts.append(row["reason"])
            if bar := row["latest"]:
                label = "收盘" if row["status"] == "valid" else "旧价"
                facts.append(f"{bar['tradeDate']} {label} {bar['close']:.2f} 元（{bar['source']}）")
            if row["changePercent"] is not None:
                facts.append(f"{row['changePercent']:+.2f}%")
            facts.extend(row["risks"])
            if news := row.get("news"):
                facts.append(f"待核实事件：{news['publishedAt'][:10]} {news['source']} · {news['title']}")
            if (flow := row.get("flow")) and flow["mainNet"] is not None:
                facts.append(f"{flow['tradeDate']} 主力净额 {flow['mainNet']:,.2f} 元（{flow['source']}）")
            if (report := row.get("financial")) and report["roe"] is not None:
                facts.append(f"{report['reportDate']} ROE {report['roe']:.2f}%（{report['source']}）")
            lines.append("- " + "；".join(facts))
    lines.append("\n仅汇总已入库事实，缺失数据待核实，不构成投资建议。")
    return "\n".join(lines)
