"""User-scoped light panel. Local rules run by default; a model call is explicit."""

from __future__ import annotations

import json
import logging
from datetime import UTC, date, datetime
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app.core.config import settings
from app.core.json_payload import dump_envelope, load_envelope
from app.core.tz import MARKET_TZ, market_now
from app.db.session import SessionLocal
from app.models.research import LightPanelReview
from app.research import light_panel
from app.services import market, personal_brief, rate_limit, research_pools, research_quality

logger = logging.getLogger(__name__)


def current(user_id: str) -> dict:
    """Latest fixed review for this close, otherwise a local preview with no model call."""
    if not settings.light_mode:
        return {"enabled": False}
    now = market_now()
    with SessionLocal() as db:
        row = _latest(db, user_id, research_pools.close_day(now))
        if row is not None:
            return _publish(row)
        dossier = build_dossier(db, user_id, now)
    return _wrap(light_panel.review(dossier, {"enabled": False}), persisted=False)


def record(user_id: str) -> dict:
    """Fix the current dossier. The same evidence is not sent to a model twice."""
    if not settings.light_mode:
        return {"enabled": False}
    now = market_now()
    with SessionLocal() as db:
        dossier = build_dossier(db, user_id, now)
        existing = _find(db, user_id, date.fromisoformat(dossier["tradeDate"]), light_panel.evidence_hash(dossier))
        if existing is not None:
            return _publish(existing)
    submitted = _ai_request(user_id, dossier)
    result = light_panel.review(dossier, submitted)
    confirm = light_panel.review(dossier, submitted)
    if confirm["stageHashes"] != result["stageHashes"] or confirm["status"] != result["status"]:
        raise RuntimeError("light panel replay diverged")
    with SessionLocal.begin() as db:
        return _insert(db, user_id, dossier, submitted, result)


def build_dossier(db, user_id: str, now: datetime) -> dict:
    """Facts visible to this user at `now`. Quantities stay server-side and are not model input."""
    digest = personal_brief.summary(db, user_id, now)
    day = date.fromisoformat(digest["tradeDate"])
    members = research_pools.core_members(db, user_id)
    items = research_quality.inspect_members(
        db, members, market.recent_sessions(day, 5), now, evidence=True
    )
    screened = {
        row["code"]: row
        for row in research_quality.screen_inputs(items, include_risk_excluded=True)
    }
    aux = {item["code"]: item for item in digest["items"]}
    cutoff = now.astimezone(MARKET_TZ).isoformat()
    facts: list[dict] = []
    rows = []
    for item in items:
        code = item["code"]
        facts.extend(_price_facts(item))
        screen = screened.get(code)
        if screen and item["bars"]:
            visible = item["bars"][-1]["fetchedAt"]
            session = item["bars"][-1]["tradeDate"]
            for field, unit in (
                ("momentum", "ratio"),
                ("relativeAmount", "multiple"),
                ("maxRange", "ratio"),
            ):
                facts.append(_fact(
                    code, field, screen[field], unit, "research_quality", visible,
                    trade_date=session, detail="由五个交易日未复权行情计算，不跨缺口填充",
                ))
        if item["status"] != "valid":
            facts.append(_fact(
                code, "status", item["status"], "enum", "research_quality", cutoff,
                trade_date=digest["tradeDate"], detail=item["reason"],
            ))
        for risk in item["risks"]:
            facts.append(_fact(
                code, "risk", risk, "text", "instrument_status_history", cutoff,
                trade_date=digest["tradeDate"], detail=risk, identity=risk,
            ))
        facts.extend(_context_facts(code, aux.get(code, {})))
        rows.append({
            "code": code,
            "name": item["name"] or code,
            "holding": bool(item["holding"]),
            "watchlist": bool(item["watchlist"]),
            "quantity": int(item["quantity"] or 0),
            "status": item["status"],
            "reason": item["reason"],
            "risks": list(item["risks"]),
            "riskExcluded": bool(item["riskExcluded"]),
            "consecutive": int(item["consecutive"]),
            "screen": None if screen is None else {
                "momentum": screen["momentum"],
                "relativeAmount": screen["relativeAmount"],
                "maxRange": screen["maxRange"],
                "amount": screen["amount"],
            },
        })
    return {
        "tradeDate": digest["tradeDate"],
        "poolVersion": digest["version"],
        "cutoff": cutoff,
        "facts": facts,
        "members": rows,
    }


def _ai_request(user_id: str, dossier: dict) -> dict:
    if not settings.light_panel_ai_enabled:
        return {"enabled": False, "error": None, "model": None, "annotation": None}
    if light_panel.input_insufficient(dossier):
        return {"enabled": True, "error": None, "model": None, "annotation": None}
    if rate_limit.ai_cost_gate(user_id, "light-panel", quota=1, interval=0):
        return {
            "enabled": True,
            "error": "budget_blocked",
            "model": settings.deepseek_model,
            "annotation": None,
        }
    try:
        annotation = _call_model(dossier)
    except ValueError:
        logger.warning("轻量评议模型输出无法解析")
        return {
            "enabled": True,
            "error": "invalid_annotation",
            "model": settings.deepseek_model,
            "annotation": None,
        }
    except Exception as exc:
        logger.warning("轻量评议模型不可用 %s", type(exc).__name__)
        return {
            "enabled": True,
            "error": "unavailable",
            "model": settings.deepseek_model,
            "annotation": None,
        }
    return {
        "enabled": True,
        "error": None,
        "model": settings.deepseek_model,
        "annotation": annotation,
    }


def _call_model(dossier: dict) -> dict:
    from app.ai.deepseek import completion_options, get_client

    payload = {
        "tradeDate": dossier["tradeDate"],
        "facts": [
            {
                key: fact[key]
                for key in (
                    "id", "code", "field", "unit", "value", "source", "tradeDate",
                    "reportDate", "visibleAt", "usable", "detail",
                )
            }
            for fact in dossier["facts"]
        ],
    }
    prompt = (
        "你是单次轻量注释，不是多方独立审查。"
        "只能引用 facts 中的 id。写出的数字必须出现在所引用事实的 value 中。"
        "不得编造价格，不得给出买卖指令。stance 只能是 up、observe 或 abstain。"
        "只输出一个 JSON 对象，字段仅限 code、stance、cites、note、counterexample、invalidation。\n"
        + json.dumps(payload, ensure_ascii=False)
    )
    client = get_client().with_options(timeout=30, max_retries=0)
    reply = client.chat.completions.create(
        model=settings.deepseek_model,
        messages=[{"role": "user", "content": prompt}],
        max_tokens=400,
        **completion_options(),
    )
    return _parse_annotation(reply.choices[0].message.content or "")


def _parse_annotation(content: str) -> dict:
    text = content.strip()
    if text.startswith("```"):
        text = text.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    value = json.loads(text)
    if not isinstance(value, dict):
        raise ValueError("invalid annotation")
    return value


def _price_facts(item: dict) -> list[dict]:
    facts = []
    for bar in item.get("bars") or []:
        for field, unit in (
            ("open", "CNY"),
            ("high", "CNY"),
            ("low", "CNY"),
            ("close", "CNY"),
            ("amount", "CNY"),
            ("volume", "share"),
        ):
            facts.append(_fact(
                item["code"], field, bar[field], unit, bar["source"], bar["fetchedAt"],
                trade_date=bar["tradeDate"],
            ))
    return facts


def _context_facts(code: str, item: dict) -> list[dict]:
    facts = []
    if news := item.get("news"):
        facts.append(_fact(
            code, "newsTitle", str(news["title"])[:500], "text", news["source"], news["fetchedAt"],
            detail=news["publishedAt"],
        ))
    if (report := item.get("financial")) and report.get("roe") is not None:
        facts.append(_fact(
            code, "roe", report["roe"], "percent", report["source"], report["availableAt"],
            report_date=report["reportDate"],
        ))
    if (flow := item.get("flow")) and flow.get("mainNet") is not None:
        facts.append(_fact(
            code, "mainNet", flow["mainNet"], "CNY", flow["source"], flow["availableAt"],
            trade_date=flow["tradeDate"],
        ))
    return facts


def _fact(code, field, value, unit, source, visible_at, *, trade_date=None, report_date=None,
          usable=True, detail=None, identity=None) -> dict:
    stamp = identity or trade_date or report_date or "na"
    return {
        "id": f"{code}:{field}:{stamp}",
        "code": code,
        "field": field,
        "unit": unit,
        "value": value,
        "source": source,
        "tradeDate": trade_date,
        "reportDate": report_date,
        "visibleAt": visible_at,
        "usable": usable,
        "detail": detail,
    }


def _find(db, user_id: str, trade_date: date, digest: str) -> LightPanelReview | None:
    return db.scalar(
        select(LightPanelReview).where(
            LightPanelReview.user_id == user_id,
            LightPanelReview.user_id_snapshot == user_id,
            LightPanelReview.trade_date == trade_date,
            LightPanelReview.evidence_sha256 == digest,
        )
    )


def _latest(db, user_id: str, trade_date: date) -> LightPanelReview | None:
    return db.scalars(
        select(LightPanelReview)
        .where(
            LightPanelReview.user_id == user_id,
            LightPanelReview.user_id_snapshot == user_id,
            LightPanelReview.trade_date == trade_date,
        )
        .order_by(LightPanelReview.created_at.desc(), LightPanelReview.id.desc())
    ).first()


def _insert(db, user_id: str, dossier: dict, submitted: dict, result: dict) -> dict:
    trade_date = date.fromisoformat(result["tradeDate"])
    run_id = str(uuid4())
    created = datetime.now(UTC)
    insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
    db.execute(
        insert(LightPanelReview).values(
            id=run_id,
            user_id=user_id,
            user_id_snapshot=user_id,
            trade_date=trade_date,
            evidence_sha256=result["evidenceSha256"],
            protocol_version=result["protocolVersion"],
            status=result["status"],
            disposition=result["disposition"],
            created_at=created,
            payload_json=dump_envelope({"dossier": dossier, "ai": submitted, "result": result}),
        ).on_conflict_do_nothing(index_elements=["user_id_snapshot", "trade_date", "evidence_sha256"])
    )
    row = _find(db, user_id, trade_date, result["evidenceSha256"])
    if row is None:
        raise RuntimeError("light panel review was not stored")
    return _publish(row)


def _publish(row: LightPanelReview) -> dict:
    payload = load_envelope(row.payload_json, expect="dict", field="light_panel_reviews.payload_json")
    return _wrap(
        payload["result"],
        persisted=True,
        id=row.id,
        recordedAt=research_quality.observed_at(row.created_at).isoformat(),
    )


def _wrap(result: dict, **extra) -> dict:
    return {
        "enabled": True,
        "aiEnabled": settings.light_panel_ai_enabled,
        "persisted": False,
        "id": None,
        "recordedAt": None,
        **result,
        **extra,
    }
