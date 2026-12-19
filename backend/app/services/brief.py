"""盘前早报服务（Phase 2）。

设计取舍：早报基于**已落库的公开免费数据**离线装配成「数据包」，再交由 LLM
单轮合成（不联网、不调用实时工具），从根本上避免：① 实时源限流卡顿；② 模型杜撰。
免费源不覆盖的板块（隔夜外盘 / 宏观政策 / 机构研报）在数据包里显式标注缺口，
提示词要求模型如实说明而非编造。
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app.agents import brief_graph
from app.ai.compliance import enforce_compliance
from app.ai.orchestrator import run_completion_stream
from app.ai.prompts import MORNING_BRIEF_PROMPT
from app.core.config import settings
from app.core.json_payload import JsonCorruptError, dump_envelope, load_envelope
from app.core.tz import MARKET_TZ, market_now, market_today
from app.db.session import SessionLocal
from app.models.brief import MorningBrief
from app.models.extra import DragonTiger, NewsItem
from app.models.user import User
from app.providers import llmquant
from app.services import market, personal_brief, rag, rate_limit, research_pools, watchlist

logger = logging.getLogger(__name__)

# 海外宏观已由 LLMQuant 快照补上；仍缺：隔夜外盘盘面行情、国内宏观政策、机构研报
_MISSING = ["隔夜全球股指/汇率/商品的盘面行情", "国内宏观与政策", "机构研报观点"]


def _as_naive(dt: datetime) -> datetime:
    """Normalize aware/naive datetimes for age comparisons (DB mixes both)."""
    if dt.tzinfo is not None:
        return dt.astimezone(MARKET_TZ).replace(tzinfo=None)
    return dt


def _news_instant(row: NewsItem) -> datetime | None:
    """Age clock: prefer published_at; fall back to fetched_at only if unpublished."""
    if row.published_at is not None:
        return _as_naive(row.published_at)
    if row.fetched_at is not None:
        return _as_naive(row.fetched_at)
    return None


def _serialize_news_row(row: NewsItem) -> dict:
    return {
        "title": row.title,
        "source": row.source_name,
        "publishedAt": row.published_at.isoformat() if row.published_at else None,
        "code": row.code,
    }


def _recent_news(
    codes: list[str],
    *,
    window_hours: int | None = None,
    max_fallback_age_hours: int | None = None,
    limit: int = 12,
) -> dict:
    """Load news for the brief with a hard max fallback age (H19).

    Returns::
        {
          "items": [...],
          "fallbackUsed": bool,
          "newestAt": str | None,
          "recentMissing": bool,
          "windowHours": int,
          "maxFallbackAgeHours": int,
        }
    """
    window_hours = int(
        window_hours
        if window_hours is not None
        else settings.brief_news_window_hours
    )
    max_fallback_age_hours = int(
        max_fallback_age_hours
        if max_fallback_age_hours is not None
        else settings.brief_news_max_fallback_age_hours
    )
    # 回退窗口不得窄于主窗口
    max_fallback_age_hours = max(max_fallback_age_hours, window_hours)

    now = _as_naive(market_now())
    recent_since = now - timedelta(hours=window_hours)
    fallback_since = now - timedelta(hours=max_fallback_age_hours)

    with SessionLocal() as session:
        stmt = (
            select(NewsItem)
            .where(
                NewsItem.published_at.is_not(None),
                NewsItem.published_at >= recent_since,
                NewsItem.published_at <= now,
                NewsItem.fetched_at <= now.replace(tzinfo=MARKET_TZ).astimezone(UTC),
            )
            .order_by(NewsItem.published_at.desc())
            .limit(limit)
        )
        if codes:
            stmt = stmt.where(NewsItem.code.in_(codes))
        rows = list(session.execute(stmt).scalars().all())
        fallback_used = False

        if not rows:
            # 回退：仍要求事件时刻（发布优先，否则入库）落在 max_fallback 内
            fallback = (
                select(NewsItem)
                .where(NewsItem.fetched_at <= now.replace(tzinfo=MARKET_TZ).astimezone(UTC))
                .order_by(
                    NewsItem.published_at.desc().nullslast(),
                    NewsItem.fetched_at.desc(),
                )
                .limit(max(limit * 5, 40))  # 多取再按年龄过滤
            )
            if codes:
                fallback = fallback.where(NewsItem.code.in_(codes))
            candidates = list(session.execute(fallback).scalars().all())
            rows = []
            for row in candidates:
                instant = _news_instant(row)
                if instant is None or not fallback_since <= instant <= now:
                    continue
                rows.append(row)
                if len(rows) >= limit:
                    break
            fallback_used = bool(rows)

    items = [_serialize_news_row(r) for r in rows]
    newest_at: str | None = None
    if rows:
        instants = [i for i in (_news_instant(r) for r in rows) if i is not None]
        if instants:
            newest_at = max(instants).isoformat()

    return {
        "items": items,
        "fallbackUsed": fallback_used,
        "newestAt": newest_at,
        "recentMissing": len(items) == 0,
        "windowHours": window_hours,
        "maxFallbackAgeHours": max_fallback_age_hours,
    }


def _recent_dragon_tiger(days: int = 5, limit: int = 12) -> list[dict]:
    since = market_today() - timedelta(days=days)
    with SessionLocal() as session:
        stmt = (
            select(DragonTiger)
            .where(DragonTiger.trade_date.between(since, market._closed_through()))
            .order_by(DragonTiger.net_buy.desc().nullslast())
            .limit(limit)
        )
        rows = list(session.execute(stmt).scalars().all())
    return [
        {
            "code": r.code,
            "name": r.name,
            "date": r.trade_date.isoformat(),
            "reason": r.reason,
            "netBuy": float(r.net_buy) if r.net_buy is not None else None,
        }
        for r in rows
    ]


def build_data_pack(user_id: str | None, *, local_only: bool = False) -> dict:
    # 早报生成必须是 cache/DB-only，不能在请求或定时任务中触发实时源阻塞抓取。
    indices = market.indices_snapshot()

    items = watchlist.list_items(user_id) if user_id else []
    rated = [i for i in items if i.get("changePercent") is not None]
    rated.sort(key=lambda i: i["changePercent"], reverse=True)
    top_gainers = rated[:5]
    top_losers = rated[-5:][::-1] if len(rated) > 5 else rated[::-1]

    capital_flow: list[dict] = []
    for it in items[:12]:
        payload = market.get_capital_flow(it["code"], limit=1)
        rows = payload.get("items") or []
        if rows:
            r0 = rows[0]
            capital_flow.append(
                {
                    "code": it["code"],
                    "name": it.get("name") or "",
                    "date": r0.get("date"),
                    "mainNet": r0.get("mainNet"),
                    "mainNetRatio": r0.get("mainNetRatio"),
                }
            )
    capital_flow.sort(
        key=lambda c: (c["mainNet"] if c["mainNet"] is not None else 0), reverse=True
    )

    watch_codes = [i["code"] for i in items]
    recent_dragon_tiger = _recent_dragon_tiger()
    news_bundle = _recent_news(watch_codes)
    recent_news = list(news_bundle.get("items") or [])

    # RAG：用近期新闻主题检索相关背景（更早新闻 / 历史早报），为研判提供延续性上下文
    rag_query = " ".join(n.get("title", "") for n in recent_news[:5] if n.get("title"))
    retrieve = not local_only and bool(rag_query.strip())
    related_knowledge = rag.retrieve(rag_query, k=5) if retrieve else []

    # 海外宏观：经 LLMQuant Data（MCP）取美国宏观快照；失败/无 key/无 npx 自动降级为空（带缓存）
    us_macro = [] if local_only else llmquant.get_us_macro_snapshot()

    # 量化知识背景：用近期新闻主题对 LLMQuant wiki 做语义检索（带缓存），给消息面/研究分析师补概念背景
    quant_knowledge = llmquant.search_quant_knowledge(rag_query) if retrieve else []

    missing = list(_MISSING)
    if news_bundle.get("recentMissing"):
        missing.insert(0, "近期新闻/公告（落库无满足时效窗口的记录）")

    news_meta = {
        "fallbackUsed": bool(news_bundle.get("fallbackUsed")),
        "newestAt": news_bundle.get("newestAt"),
        "recentMissing": bool(news_bundle.get("recentMissing")),
        "windowHours": news_bundle.get("windowHours"),
        "maxFallbackAgeHours": news_bundle.get("maxFallbackAgeHours"),
    }

    pack = {
        "tradeDate": market_today().isoformat(),
        "generatedAt": market_now().isoformat(),
        "scope": "user" if user_id else "global",
        "indices": indices,
        "watchlist": {
            "count": len(items),
            "topGainers": top_gainers,
            "topLosers": top_losers,
        },
        "capitalFlow": capital_flow,
        "dragonTiger": recent_dragon_tiger,
        "news": recent_news,
        "newsMeta": news_meta,
        "relatedKnowledge": related_knowledge,
        "usMacro": us_macro,
        "quantKnowledge": quant_knowledge,
        "coverage": {
            "indices": bool(indices),
            "watchlist": bool(items),
            "capitalFlow": bool(capital_flow),
            "dragonTiger": bool(recent_dragon_tiger),
            "news": bool(recent_news),
            "newsRecentMissing": bool(news_bundle.get("recentMissing")),
            "relatedKnowledge": bool(related_knowledge),
            "usMacro": bool(us_macro),
            "quantKnowledge": bool(quant_knowledge),
            "missing": missing,
        },
    }
    if settings.light_mode and not user_id:
        from app.services.forward_review import report

        pack["forwardReview"] = report()
    return pack


def _fmt_pct(v) -> str:
    return f"{v:+.2f}%" if isinstance(v, (int, float)) else "—"


def render_data_pack_text(pack: dict, *, for_model: bool = True) -> str:
    """把数据包渲染成给模型的可读文本（只含真实数据 + 明确的缺口标注）。"""
    lines: list[str] = []
    lines.append(f"【数据包】交易日 {pack['tradeDate']}，范围：{'自选股个性化' if pack['scope']=='user' else '全局市场'}")
    lines.append("")

    review = pack.get("forwardReview")
    if review:
        latest = review["latest"]
        lines.append("# 盘后观察与次日复盘")
        if latest:
            lines.append(f"观察日 {latest['signalDate']}，验证日 {latest['targetDate']}")
            for kind, label in (("rule", "规则"), ("ai", "AI")):
                if latest[kind]:
                    lines.append(f"{label}关注名单 " + "、".join(latest[kind]))
                score = review[kind]
                if score["samples"]:
                    lines.append(f"{label}已验证 {score['samples']} 个样本，正收益比例 {score['hitRate']:.1%}，等权累计毛收益 {score['grossReturn']:.2%}，最大回撤 {score['maxDrawdown']:.2%}")
            lines.append("仅统计目标交易日开盘至收盘的价格变化，未计费用和滑点，不代表实际成交。")
        else:
            lines.append("还没有满足数据覆盖要求的观察名单。")
    indices = pack.get("indices") or []
    if indices:
        lines.append("# 大盘指数（快照/最近收盘，免费源可能延迟）")
        for idx in indices:
            lines.append(
                f"- {idx.get('name','?')}: {idx.get('value','—')}（{_fmt_pct(idx.get('changePercent'))}）"
            )
    else:
        lines.append("# 大盘指数：暂无数据（实时源不可用且无落库快照）")
    lines.append("")

    wl = pack.get("watchlist") or {}
    if wl.get("count"):
        lines.append(f"# 自选股表现（共 {wl['count']} 只）")
        if wl.get("topGainers"):
            lines.append("涨幅居前：")
            for s in wl["topGainers"]:
                lines.append(f"- {s.get('name','')}({s['code']}): {_fmt_pct(s.get('changePercent'))} 现价 {s.get('price','—')}")
        if wl.get("topLosers"):
            lines.append("跌幅居前：")
            for s in wl["topLosers"]:
                lines.append(f"- {s.get('name','')}({s['code']}): {_fmt_pct(s.get('changePercent'))} 现价 {s.get('price','—')}")
    else:
        lines.append("# 自选股：无（全局早报，或用户未添加自选股）")
    lines.append("")

    cf = pack.get("capitalFlow") or []
    if cf:
        lines.append("# 自选股资金流（最近交易日，主力净额，单位元）")
        for c in cf:
            lines.append(f"- {c.get('name','')}({c['code']}): 主力净额 {c.get('mainNet','—')}（占比 {_fmt_pct(c.get('mainNetRatio'))}）{c.get('date','')}")
    else:
        lines.append("# 资金流：暂无落库数据")
    lines.append("")

    dt = pack.get("dragonTiger") or []
    if dt:
        lines.append("# 近期龙虎榜（净买额居前）")
        for d in dt[:10]:
            lines.append(f"- {d.get('name','')}({d['code']}) {d['date']}：{d.get('reason','')} 净买 {d.get('netBuy','—')}")
    else:
        lines.append("# 龙虎榜：暂无落库数据")
    lines.append("")

    news = pack.get("news") or []
    news_meta = pack.get("newsMeta") or {}
    if news:
        if news_meta.get("fallbackUsed"):
            lines.append(
                f"# 新闻/公告（已回退：超出 {news_meta.get('windowHours', 48)}h 主窗口，"
                f"仍在 {news_meta.get('maxFallbackAgeHours')}h 内；"
                f"newestAt={news_meta.get('newestAt') or '—'}；勿当作当日突发）"
            )
        else:
            lines.append("# 近期新闻/公告")
        for n in news:
            lines.append(
                f"- {n.get('publishedAt','')} [{n.get('source','')}] {n.get('title','')}"
            )
    elif news_meta.get("recentMissing"):
        lines.append(
            f"# 近期新闻缺失：落库中无 {news_meta.get('maxFallbackAgeHours', 168)}h 内的新闻/公告"
            f"（主窗口 {news_meta.get('windowHours', 48)}h），请勿编造消息面"
        )
    else:
        lines.append("# 新闻：暂无落库数据")
    lines.append("")

    related = pack.get("relatedKnowledge") or []
    if related:
        lines.append("# 相关背景检索（RAG，更早新闻/历史早报片段，供延续性参考）")
        for r in related:
            tag = "历史早报" if r.get("source") == "brief" else "新闻"
            lines.append(f"- [{tag} {r.get('publishedAt','') or ''}] {(r.get('chunk','') or '')[:120]}")
        lines.append("")

    us_macro = pack.get("usMacro") or []
    if us_macro:
        lines.append("# 海外宏观快照（美国，来源 LLMQuant·FRED）")
        for m in us_macro:
            unit = f" {m.get('units')}" if m.get("units") else ""
            d = m.get("deltaPct")
            delta = f"，环比 {d:+.2f}%" if isinstance(d, (int, float)) else ""
            lines.append(
                f"- {m.get('title') or m.get('indicator')}: {m.get('value')}{unit}"
                f"（{m.get('date','')}{delta}）"
            )
    else:
        lines.append("# 海外宏观：暂无数据接入")
    lines.append("")

    quant_knowledge = pack.get("quantKnowledge") or []
    if quant_knowledge:
        lines.append("# 量化知识背景（LLMQuant wiki，概念释义，供研判用语严谨化，勿当作行情/事实）")
        for q in quant_knowledge:
            summary = (q.get("summary") or "").strip().replace("\n", " ")
            lines.append(f"- {q.get('title','')}：{summary[:120]}")
        lines.append("")

    lines.append("# 已知数据缺口（免费源未接入，请勿编造，需如实说明）")
    for m in pack["coverage"]["missing"]:
        lines.append(f"- {m}")

    lines.append("")
    if for_model:
        lines.append("请基于以上**真实数据**生成今日盘前早报；数据包没有的内容一律按「暂无数据接入」处理。")
    else:
        lines.append("本地数据摘要，未调用 AI，不构成投资建议。")
    return "\n".join(lines)


# ---------- 生成 / 落库 / 读取 ----------

_TRACE_DETAIL_BUDGET = 18_000


def _bounded_trace_details(trace: list[dict]) -> list[dict]:
    """Keep every node drillable while bounding aggregate persisted I/O text."""
    rows = [dict(item) for item in trace]
    fields = [(row, key) for row in rows for key in ("input", "output") if row.get(key)]
    if not fields:
        return rows
    per_field = max(1, _TRACE_DETAIL_BUDGET // len(fields))
    for row, key in fields:
        value = str(row[key])
        if len(value) <= per_field:
            continue
        head = (per_field - 1) // 2
        row[key] = value[:head] + "…" + value[-(per_field - head - 1) :]
    return rows


def _persist(
    brief_id: str,
    user_id: str | None,
    trade_date: date,
    pack: dict,
    content: str,
    status: str,
    error: str | None = None,
    trace: list[dict] | None = None,
    engine: str = "single",
) -> None:
    title = f"A股盘前早报 · {trade_date.isoformat()}"
    note = "数据来源：本平台已落库公开免费数据（指数/自选股/资金流/龙虎榜/新闻）；隔夜外盘与宏观政策暂未接入"
    # data_pack_json：schemaVersion 信封 + 依据数据快照 / 多智能体轨迹
    snapshot = {
        "engine": engine,
        "pack": pack,
        "agentTrace": _bounded_trace_details(trace or []),
    }
    with SessionLocal() as session:
        row = session.get(MorningBrief, brief_id)
        if row is None:
            row = MorningBrief(id=brief_id)
            session.add(row)
        row.user_id = user_id
        row.trade_date = trade_date
        row.status = status
        row.title = title
        row.content = content
        row.data_pack_json = dump_envelope(snapshot)
        row.source_note = note
        row.model = "local" if engine == "local" else settings.deepseek_model
        row.error = error
        session.commit()


def _stream_chunks(text: str):
    """把整段早报按行产出，给前端逐行出现的流式观感。"""
    yield from text.splitlines(keepends=True)


def stream_generate(user_id: str | None):
    """流式生成并在结束时落库。产出事件 dict：``{"step":...}`` 进度 / ``{"delta":...}`` 正文。

    引擎：``brief_engine=graph`` 走 LangGraph 多智能体（规划→三分析并行→主编→合规反思，
    逐步产出进度），不可用或异常时降级为单轮合成。

    落库协议：先写 ``generating``，成功后置 ``ready``；失败置 ``failed``/``partial``。
    ``persisted_ok`` 仅在事务成功后置位，避免落库失败却被当成已成功。
    """
    brief_id = uuid.uuid4().hex
    trade_date = market_today()
    engine = settings.brief_engine
    yield {"briefId": brief_id}

    try:
        _persist(brief_id, user_id, trade_date, {}, "", "generating", engine=engine)
    except Exception as exc:  # noqa: BLE001
        logger.warning("早报 generating 落库失败: %s", exc)
        yield {"delta": f"\n\n⚠️ 早报无法落库：{exc}"}
        yield {"error": f"persist_failed:{exc}", "briefId": brief_id, "status": "failed"}
        return

    try:
        pack = build_data_pack(user_id)
        content_text = render_data_pack_text(pack)
    except Exception as exc:  # noqa: BLE001
        logger.warning("早报数据装配失败: %s", exc)
        yield {"delta": f"\n\n⚠️ 早报数据装配失败：{exc}\n\n请确认 PostgreSQL 已启动且已执行数据库迁移。"}
        try:
            _persist(brief_id, user_id, trade_date, {}, "", "failed", str(exc), engine=engine)
        except Exception:  # noqa: BLE001
            pass
        yield {"briefId": brief_id, "status": "failed"}
        return

    acc: list[str] = []
    trace: list[dict] = []
    persisted_ok = False

    def _save(status: str, error: str | None = None) -> bool:
        """成功提交返回 True；失败不置位，允许重试。"""
        nonlocal persisted_ok
        if persisted_ok:
            return True
        try:
            _persist(
                brief_id,
                user_id,
                trade_date,
                pack,
                enforce_compliance("".join(acc)),
                status,
                error,
                trace=trace,
                engine=engine,
            )
            persisted_ok = True
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("早报落库失败 status=%s: %s", status, exc)
            return False

    def _single_shot():
        for piece in run_completion_stream(MORNING_BRIEF_PROMPT, content_text):
            acc.append(piece)
            yield {"delta": piece}

    use_graph = engine == "graph" and brief_graph.is_available()
    try:
        if use_graph:
            final_text = ""
            for ev in brief_graph.stream_steps(content_text):
                if ev["type"] == "step":
                    yield {"step": ev["label"], "node": ev.get("node"), "ms": ev.get("ms")}
                else:
                    final_text = ev.get("content") or ""
                    trace = ev.get("trace") or []
            final_text = enforce_compliance(final_text)
            for chunk in _stream_chunks(final_text):
                acc.append(chunk)
                yield {"delta": chunk}
            if not _save("ready"):
                yield {"error": "persist_failed", "briefId": brief_id, "status": "generating"}
            else:
                yield {"briefId": brief_id, "status": "ready"}
        else:
            yield from _single_shot()
            if not _save("ready"):
                yield {"error": "persist_failed", "briefId": brief_id, "status": "generating"}
            else:
                yield {"briefId": brief_id, "status": "ready"}
    except GeneratorExit:
        # 客户端断开/取消：已生成部分标 partial（get_latest 只取 ready，不会把残篇当最新），无内容标 failed
        _save("partial" if acc else "failed")
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("早报生成失败（引擎=%s）: %s", engine, exc)
        if use_graph and not acc:  # 图引擎异常 → 降级单轮
            try:
                yield {"step": "图引擎异常，降级单轮合成"}
                yield from _single_shot()
                if _save("ready"):
                    yield {"briefId": brief_id, "status": "ready"}
                    return
                yield {"error": "persist_failed", "briefId": brief_id, "status": "generating"}
                return
            except Exception as exc2:  # noqa: BLE001
                exc = exc2
        ok = _save("failed", str(exc))
        yield {"delta": f"\n\n⚠️ 早报生成出错：{exc}"}
        yield {
            "briefId": brief_id,
            "status": "failed" if ok else "generating",
            "error": str(exc),
        }


def generate(user_id: str | None = None) -> dict:
    """非流式生成（供调度器/脚本），返回**本次**早报记录（含失败态），不回落旧 ready。"""
    brief_id: str | None = None
    for ev in stream_generate(user_id):
        if isinstance(ev, dict) and ev.get("briefId"):
            brief_id = str(ev["briefId"])
    if brief_id:
        row = get_brief(brief_id, user_id)
        if row is not None:
            return row
    return {"id": brief_id, "status": "failed", "content": ""}


def _to_dict(row: MorningBrief, with_content: bool = True, with_pack: bool = False) -> dict:
    out = {
        "id": row.id,
        "userId": row.user_id,
        "tradeDate": row.trade_date.isoformat() if row.trade_date else None,
        "status": row.status,
        "title": row.title,
        "sourceNote": row.source_note,
        "model": row.model,
        "generatedAt": row.generated_at.isoformat() if row.generated_at else None,
    }
    if with_content:
        out["content"] = row.content
    if with_pack:
        # 从落库快照取依据数据 + 多智能体轨迹，供前端「海外宏观/量化知识/智能体观测」卡片
        engine, data_pack, trace = "single", None, []
        if row.data_pack_json is not None:
            try:
                snap = load_envelope(
                    row.data_pack_json, expect="dict", field="data_pack_json"
                )
                if not isinstance(snap, dict):
                    raise JsonCorruptError("data_pack payload must be object")
                engine = snap.get("engine", "single")
                data_pack = snap.get("pack")
                trace = snap.get("agentTrace") or []
            except JsonCorruptError as exc:
                out["status"] = "data_corrupt"
                out["error"] = f"data_pack_json corrupt: {exc}"
                engine, data_pack, trace = "single", None, []
        out["engine"] = engine
        out["dataPack"] = data_pack
        out["agentTrace"] = trace
    return out


def get_latest(user_id: str | None) -> dict | None:
    with SessionLocal() as session:
        stmt = (
            select(MorningBrief)
            .where(MorningBrief.user_id == user_id, MorningBrief.status == "ready")
            .order_by(MorningBrief.generated_at.desc())
            .limit(1)
        )
        row = session.execute(stmt).scalar_one_or_none()
        return _to_dict(row, with_pack=True) if row else None


def list_briefs(user_id: str | None, limit: int = 20) -> list[dict]:
    with SessionLocal() as session:
        stmt = (
            select(MorningBrief)
            .where(MorningBrief.user_id == user_id)
            .order_by(MorningBrief.generated_at.desc())
            .limit(limit)
        )
        rows = list(session.execute(stmt).scalars().all())
        return [_to_dict(r, with_content=False) for r in rows]


def get_brief(brief_id: str, user_id: str | None) -> dict | None:
    with SessionLocal() as session:
        row = session.get(MorningBrief, brief_id)
        if row is None or row.user_id != user_id:
            return None
        return _to_dict(row, with_pack=True)


def personal_summary(user_id: str) -> dict:
    with SessionLocal() as db:
        return personal_brief.summary(db, user_id, market_now())


def generate_daily_personal() -> None:
    """Local 08:30 archive. A second invocation must not revise the first snapshot."""
    now = market_now()
    if not settings.light_mode or research_pools.session_state(now) != "before_close":
        return
    with SessionLocal() as db:
        users = research_pools.active_users(db)
    for uid in users:
        try:
            with SessionLocal.begin() as db:
                key = personal_brief.scheduled_id(uid, now.date())
                if db.get(MorningBrief, key) or not db.get(User, uid, with_for_update=True):
                    continue
                digest = personal_brief.summary(db, uid, now)
                if not digest["items"]:
                    continue
                insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
                db.execute(insert(MorningBrief).values(
                    id=key, user_id=uid, trade_date=now.date(), status="ready",
                    generated_at=now.astimezone(UTC), model="local",
                    title=f"个人早报 · {now.date()}",
                    source_note="本地模拟持仓与自选 · 行情、财务、资金流和新闻截至生成时可见",
                    content=personal_brief.render(digest),
                    data_pack_json=dump_envelope({"engine": "local", "pack": digest, "agentTrace": []}),
                ).on_conflict_do_nothing(index_elements=["id"]))
        except Exception as exc:
            logger.warning("个人早报生成失败：%s", type(exc).__name__)


def generate_daily_global() -> None:
    """调度器入口：每日生成全局早报（user_id=None）。"""
    try:
        if settings.light_mode and research_pools.session_state(market_now()) == "holiday":
            return
        if settings.light_mode and (
            not settings.light_brief_ai_enabled
            or rate_limit.ai_cost_gate("light-public", "scheduled-brief", quota=1)
        ):
            pack = build_data_pack(None, local_only=True)
            _persist(uuid.uuid4().hex, None, market_today(), pack,
                     render_data_pack_text(pack, for_model=False), "ready", engine="local")
        else:
            generate(None)
        logger.info("每日全局盘前早报已生成")
    except Exception as exc:  # noqa: BLE001
        logger.warning("每日全局早报生成失败: %s", exc)
