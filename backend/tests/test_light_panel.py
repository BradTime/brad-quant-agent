"""Phase 3 light panel: replay conflict, missing data, model loss, and risk veto."""

import inspect
from datetime import UTC, date, datetime, time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.ai.compliance import find_advice_flags
from app.api.deps import get_current_user
from app.core.config import settings
from app.core.json_payload import load_envelope
from app.core.tz import MARKET_TZ
from app.db.base import Base
from app.main import app
from app.models import (
    AdjustFactor,
    CapitalFlowVintage,
    DailyBar,
    FinancialSummary,
    Instrument,
    InstrumentStatusHistory,
    InstrumentSuspensionDaily,
    LightPanelReview,
    MorningBrief,
    NewsItem,
    PersonalObservation,
    ResearchPoolDay,
    SimTrade,
    User,
    WatchlistItem,
)
from app.models.trading import SimPosition
from app.research import light_panel
from app.services import light_review, market, personal_review

CODE = "600000.SH"
OTHER = "000001.SZ"
DAY = "2026-12-18"
VISIBLE = "2026-12-18T17:00:00+08:00"
FRI = date(2026, 12, 11)


def fact(code, field, value, day=DAY, **overrides):
    identity = overrides.pop("identity", None)
    report_date = overrides.pop("report_date", None)
    stamp = identity or day or report_date or "na"
    row = {
        "id": f"{code}:{field}:{stamp}",
        "code": code,
        "field": field,
        "unit": "CNY",
        "value": value,
        "source": "baostock",
        "tradeDate": day,
        "reportDate": report_date,
        "visibleAt": VISIBLE,
        "usable": True,
        "detail": None,
    }
    row.update(overrides)
    return row


def member(code=CODE, **overrides):
    row = {
        "code": code,
        "name": "示例",
        "holding": True,
        "watchlist": True,
        "quantity": 100,
        "status": "valid",
        "reason": None,
        "risks": [],
        "riskExcluded": False,
        "consecutive": 5,
        "screen": {
            "momentum": 0.02,
            "relativeAmount": 1.2,
            "maxRange": 0.05,
            "amount": 10000,
        },
    }
    row.update(overrides)
    return row


def dossier(members, facts):
    return {
        "tradeDate": DAY,
        "poolVersion": "pool-v1",
        "cutoff": "2026-12-18T21:15:00+08:00",
        "members": members,
        "facts": facts,
    }


def clean():
    return dossier(
        [member()],
        [
            fact(CODE, "close", 10, "2026-12-17"),
            fact(CODE, "close", 11),
            fact(CODE, "momentum", 0.02, unit="ratio", source="research_quality"),
        ],
    )


def conflict():
    return dossier(
        [member(status="conflict", reason="成交与全天停牌证据冲突", consecutive=0, screen=None)],
        [
            fact(CODE, "status", "conflict", unit="enum", source="research_quality",
                 detail="成交与全天停牌证据冲突"),
            fact(CODE, "close", 10.5, usable=False, detail="成交与全天停牌证据冲突"),
        ],
    )


def missing():
    return dossier(
        [member(status="missing", reason="缺少目标日行情", consecutive=0, screen=None)],
        [fact(CODE, "status", "missing", unit="enum", source="research_quality",
              detail="缺少目标日行情")],
    )


def veto():
    data = clean()
    data["members"][0]["riskExcluded"] = True
    data["members"][0]["risks"] = ["ST 风险警示"]
    data["facts"].append(fact(
        CODE, "risk", "ST 风险警示", unit="text", source="instrument_status_history",
        detail="ST 风险警示", identity="ST 风险警示",
    ))
    return data


def annotation():
    return {
        "code": CODE,
        "stance": "up",
        "cites": [f"{CODE}:close:{DAY}"],
        "note": "收盘 11",
        "counterexample": "若目标日停牌则该假设失效",
        "invalidation": "缺少目标日收盘则不结算",
    }


def test_replay_covers_conflict_missing_model_loss_and_risk_veto():
    conflicted = light_panel.review(conflict())
    assert conflicted["status"] == "ai_disabled"
    assert conflicted["disposition"] == "veto"
    assert conflicted["executionApproved"] is False
    assert conflicted["hypotheses"] == []
    assert conflicted["aiConclusion"] is False
    assert conflicted["countsAsAiSample"] is False
    assert "10.5" not in conflicted["summary"]
    assert any(
        row["rule"] == "data_conflict" and "全天停牌" in row["detail"]
        for row in conflicted["rejectionReasons"]
    )
    assert f"{CODE}:status:{DAY}" in conflicted["summary"]

    absent = light_panel.review(missing())
    assert absent["status"] == "insufficient_input"
    assert absent["hypotheses"] == []
    assert all(row["field"] != "close" for row in absent["facts"])
    assert "不是 AI 结论" in absent["summary"]
    assert "0.00" not in absent["summary"]

    failed = light_panel.review(clean(), {"enabled": True, "error": "unavailable", "model": "demo"})
    assert failed["status"] == "call_failed"
    assert failed["modelError"] == "unavailable"
    assert failed["hypotheses"][0]["direction"] == "up"
    assert failed["aiConclusion"] is False
    assert failed["countsAsAiSample"] is False
    assert failed["independentReview"] is False
    assert "不是 AI 结论" in failed["summary"]

    blocked = light_panel.review(veto())
    again = light_panel.review(veto())
    assert blocked["stageHashes"] == again["stageHashes"]
    assert blocked["rejectionReasons"] == again["rejectionReasons"]
    assert blocked["status"] == "ai_disabled"
    assert blocked["disposition"] == "veto"
    assert blocked["executionApproved"] is False
    assert blocked["rolesBlind"] is True
    assert blocked["severeDisagreement"] is True
    assert blocked["hypotheses"][0]["direction"] == "up"
    assert any(row["rule"] == "risk_excluded" for row in blocked["rejectionReasons"])
    assert "ST 风险警示" in blocked["summary"]
    assert blocked["candidates"] == []
    for result in (conflicted, absent, failed, blocked):
        assert find_advice_flags(result["summary"]) == []
        assert "不构成投资建议" in result["summary"]
        assert result["executionApproved"] is False


def test_model_annotation_cannot_override_risk_or_invent_facts():
    assert list(inspect.signature(light_panel.contrarian_blind).parameters) == ["dossier"]
    blind = light_panel.contrarian_blind(veto())
    assert blind["blindReview"] is True and blind["receivedResearcherClaim"] is False
    assert blind["alternative"] == "observe_only"

    accepted = light_panel.review(clean(), {"enabled": True, "model": "demo", "annotation": annotation()})
    assert accepted["status"] == "valid"
    assert accepted["aiConclusion"] is True
    assert accepted["countsAsAiSample"] is True
    assert accepted["independentReview"] is False
    assert accepted["experimentalMethod"] == "single_model_annotation"
    assert accepted["reviewMethod"] == "deterministic_roles_plus_single_model"
    assert accepted["executionApproved"] is False
    assert accepted["disposition"] == "research_candidate"

    overruled = light_panel.review(veto(), {"enabled": True, "model": "demo", "annotation": annotation()})
    assert overruled["status"] == "valid"
    assert overruled["disposition"] == "veto"
    assert overruled["aiConclusion"] is False
    assert overruled["countsAsAiSample"] is False
    assert overruled["executionApproved"] is False

    invented = dict(annotation(), note="目标价 99999")
    ungrounded = light_panel.review(clean(), {"enabled": True, "model": "demo", "annotation": invented})
    assert ungrounded["status"] == "call_failed"
    assert ungrounded["modelError"] == "ungrounded_number"
    assert "99999" not in ungrounded["summary"]

    ordered = dict(annotation(), note="建议买入")
    rejected = light_panel.review(clean(), {"enabled": True, "model": "demo", "annotation": ordered})
    assert rejected["status"] == "call_failed"
    assert rejected["modelError"] == "compliance"
    assert "建议买入" not in rejected["summary"]
    assert rejected["countsAsAiSample"] is False

    forbidden = dict(annotation(), executionApproved=True)
    smuggled = light_panel.review(clean(), {"enabled": True, "model": "demo", "annotation": forbidden})
    assert smuggled["modelError"] == "forbidden_field"
    assert smuggled["aiConclusion"] is False
    poisoned = clean()
    poisoned["probabilityUp"] = 0.8
    with pytest.raises(ValueError, match="不能包含预测"):
        light_panel.review(poisoned)


def stamp(day, hour=17):
    return datetime.combine(day, time(hour), MARKET_TZ).astimezone(UTC)


@pytest.fixture
def store(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    with engine.begin() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")
    tables = (
        User, WatchlistItem, SimPosition, SimTrade, Instrument, DailyBar, AdjustFactor,
        CapitalFlowVintage, FinancialSummary, NewsItem, MorningBrief,
        InstrumentSuspensionDaily, InstrumentStatusHistory, LightPanelReview,
        ResearchPoolDay, PersonalObservation,
    )
    Base.metadata.create_all(engine, tables=[model.__table__ for model in tables])
    sessions = sessionmaker(engine, expire_on_commit=False)
    with sessions.begin() as db:
        db.add_all(User(id=user, email=f"{user}@example.org", password_hash="test") for user in ("a", "b"))
        db.add_all(Instrument(code=code, name=code, exchange=code[-2:]) for code in (CODE, OTHER))
    clock = datetime.combine(FRI, time(21, 15), MARKET_TZ)
    for module in (light_review, personal_review):
        monkeypatch.setattr(module, "SessionLocal", sessions)
        monkeypatch.setattr(module, "market_now", lambda: clock)
    monkeypatch.setattr(settings, "light_mode", True)
    monkeypatch.setattr(settings, "light_ai_enabled", False)
    monkeypatch.setattr(settings, "light_panel_ai_enabled", False)
    monkeypatch.setattr(settings, "enable_scheduler", True)
    monkeypatch.setattr(light_review.rate_limit, "ai_cost_gate", lambda *args, **kwargs: None)
    monkeypatch.setattr("app.ai.deepseek.get_client", lambda: pytest.fail("paid model"))
    yield sessions
    engine.dispose()


def watch(db, *codes, owner="a"):
    start = db.scalar(select(func.max(WatchlistItem.id))) or 0
    for index, code in enumerate(codes, start + 1):
        db.add(WatchlistItem(id=index, user_id=owner, code=code))


def bar(code, day, close=11):
    return DailyBar(
        code=code, trade_date=day, open=10, close=close, high=14, low=9, amount=10000,
        volume=1000, source="baostock", fetched_at=stamp(day),
    )


def history(db, code):
    for index, day in enumerate(market.recent_sessions(FRI, 5)):
        db.add(bar(code, day, close=10 + index / 40))


def test_database_conflict_and_missing_inputs_keep_their_reasons(store):
    sessions = store
    with sessions.begin() as db:
        watch(db, CODE)
        history(db, CODE)
        db.add(InstrumentSuspensionDaily(
            code=CODE, trade_date=FRI, reason="全天停牌", source="baostock", fetched_at=stamp(FRI),
        ))
    conflicted = light_review.record("a")
    assert conflicted["status"] == "ai_disabled"
    assert conflicted["disposition"] == "veto"
    assert conflicted["hypotheses"] == []
    assert conflicted["executionApproved"] is False
    assert any("全天停牌" in row["detail"] for row in conflicted["rejectionReasons"])
    assert not any(
        row["field"] == "close" and row["tradeDate"] == FRI.isoformat() and row["usable"]
        for row in conflicted["facts"]
    )

    with sessions.begin() as db:
        db.execute(delete(LightPanelReview))
        db.execute(delete(DailyBar))
        db.execute(delete(InstrumentSuspensionDaily))
    absent = light_review.record("a")
    assert absent["status"] == "insufficient_input"
    assert absent["hypotheses"] == []
    assert all(row["field"] != "close" for row in absent["facts"])
    assert absent["countsAsAiSample"] is False
    assert "不是 AI 结论" in absent["summary"]


def test_risk_veto_does_not_change_the_observation_shortlist(store):
    sessions = store
    with sessions.begin() as db:
        watch(db, CODE)
        history(db, CODE)
        db.add(InstrumentStatusHistory(
            code=CODE, start_date=date(2020, 1, 1), status_type="st", name="ST示例",
            source="manual", fetched_at=stamp(FRI),
        ))
    result = light_review.record("a")
    assert result["hypotheses"][0]["direction"] == "up"
    assert result["disposition"] == "veto"
    assert result["executionApproved"] is False
    assert result["aiConclusion"] is False
    assert any(row["rule"] == "risk_excluded" for row in result["rejectionReasons"])
    assert personal_review.record("a") == "no_candidates"


def test_model_outage_is_not_an_ai_sample_and_record_is_idempotent(store, monkeypatch):
    sessions = store
    calls = {"n": 0}

    def boom():
        calls["n"] += 1
        raise RuntimeError("down")

    monkeypatch.setattr(settings, "light_panel_ai_enabled", True)
    monkeypatch.setattr("app.ai.deepseek.get_client", boom)
    with sessions.begin() as db:
        watch(db, CODE)
        history(db, CODE)
    first = light_review.record("a")
    second = light_review.record("a")
    assert calls["n"] == 1
    assert first["id"] == second["id"]
    assert first["status"] == "call_failed"
    assert first["modelError"] == "unavailable"
    assert first["hypotheses"][0]["direction"] == "up"
    assert first["aiConclusion"] is False
    assert first["countsAsAiSample"] is False
    assert first["independentReview"] is False
    with sessions() as db:
        stored = load_envelope(db.get(LightPanelReview, first["id"]).payload_json, expect="dict")
    replay = light_panel.review(stored["dossier"], stored["ai"])
    assert replay["stageHashes"] == stored["result"]["stageHashes"]
    assert replay["status"] == stored["result"]["status"]
    assert replay["rejectionReasons"] == stored["result"]["rejectionReasons"]


def test_budget_block_does_not_call_the_model(store, monkeypatch):
    sessions = store
    monkeypatch.setattr(settings, "light_panel_ai_enabled", True)
    monkeypatch.setattr(light_review.rate_limit, "ai_cost_gate", lambda *args, **kwargs: "额度已用尽")
    monkeypatch.setattr("app.ai.deepseek.get_client", lambda: pytest.fail("paid model"))
    with sessions.begin() as db:
        watch(db, CODE)
        history(db, CODE)
    result = light_review.record("a")
    assert result["status"] == "call_failed"
    assert result["modelError"] == "budget_blocked"
    assert result["countsAsAiSample"] is False


def test_http_panel_is_private_and_disabled_without_light_mode(store, monkeypatch):
    sessions = store
    with sessions.begin() as db:
        watch(db, CODE)
        history(db, CODE)
        watch(db, OTHER, owner="b")
    client = TestClient(app)
    assert client.get("/api/v1/market/light-panel").status_code == 401
    identity = type("User", (), {"id": "a"})()
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: identity)
    own = client.post("/api/v1/market/light-panel")
    assert own.status_code == 200
    body = own.json()["data"]
    assert body["persisted"] is True
    assert CODE in own.text
    assert "不是多方独立审查" in body["summary"] or body["independentReview"] is False
    leaked = client.get("/api/v1/market/light-panel?userId=b")
    assert leaked.status_code == 200 and "no-store" in leaked.headers["cache-control"]
    assert OTHER not in leaked.text
    identity.id = "b"
    foreign = client.get("/api/v1/market/light-panel").json()["data"]
    assert CODE not in str(foreign["facts"])
    assert foreign["hypotheses"] == [] or all(row["code"] != CODE for row in foreign["hypotheses"])
    monkeypatch.setattr(settings, "light_mode", False)
    assert client.get("/api/v1/market/light-panel").json()["data"] == {"enabled": False}
    assert client.post("/api/v1/market/light-panel").status_code == 409
    with sessions() as db:
        assert db.scalar(select(func.count()).select_from(LightPanelReview)) == 1
