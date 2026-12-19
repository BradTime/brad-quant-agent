"""PRD v2: isolated users, real XSHG sessions, no live services or paid calls."""

from datetime import UTC, date, datetime, time, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import get_current_user, optional_market_user
from app.core.config import settings
from app.core.tz import MARKET_TZ
from app.db.base import Base
from app.main import app
from app.models import (
    AdjustFactor,
    CapitalFlowVintage,
    DailyBar,
    FinancialSummary,
    ForwardScreen,
    IngestionRun,
    Instrument,
    InstrumentStatusHistory,
    InstrumentSuspensionDaily,
    MorningBrief,
    NewsItem,
    PersonalObservation,
    ResearchPoolDay,
    SimPosition,
    SimTrade,
    TushareBootstrapDailyManifest,
    User,
    WatchlistItem,
)
from app.providers.base import BarDTO
from app.providers.eod import RecentSeries
from app.services import (
    brief,
    eod,
    forward_review,
    ingest,
    market,
    personal_review,
    rate_limit,
    research_pools,
    research_sync,
    scheduler,
)

FRI = date(2026, 12, 11)
MON = date(2026, 12, 14)
TUE = date(2026, 12, 15)
A, B, C, D = "600000.SH", "000001.SZ", "600519.SH", "000333.SZ"


def stamp(day, hour=17):
    return datetime.combine(day, time(hour), MARKET_TZ).astimezone(UTC)


@pytest.fixture
def store(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    with engine.begin() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")
    tables = (
        User, WatchlistItem, SimPosition, SimTrade, Instrument, DailyBar, AdjustFactor,
        CapitalFlowVintage, FinancialSummary, NewsItem, IngestionRun, TushareBootstrapDailyManifest,
        InstrumentSuspensionDaily, InstrumentStatusHistory, MorningBrief, ResearchPoolDay,
        PersonalObservation, ForwardScreen,
    )
    Base.metadata.create_all(engine, tables=[m.__table__ for m in tables])
    sessions = sessionmaker(engine, expire_on_commit=False)
    with sessions.begin() as db:
        db.add_all(User(id=u, email=f"{u}@example.org", password_hash="test") for u in ("a", "b"))
        db.add_all(Instrument(code=c, name=c, exchange=c[-2:]) for c in (A, B, C, D))
    clock = SimpleNamespace(now=datetime.combine(FRI, time(21, 15), MARKET_TZ))
    for module in (market, eod, ingest, research_pools, research_sync, brief, personal_review, forward_review):
        monkeypatch.setattr(module, "SessionLocal", sessions)
        if hasattr(module, "market_now"):
            monkeypatch.setattr(module, "market_now", lambda: clock.now)
    monkeypatch.setattr(market, "_now", lambda: clock.now)
    monkeypatch.setattr(ingest, "_now", lambda: clock.now.astimezone(UTC))
    for flag in ("light_mode", "eod_mode", "enable_scheduler", "enable_brief_scheduler"):
        monkeypatch.setattr(settings, flag, True)
    for flag in ("light_ai_enabled", "light_brief_ai_enabled", "light_market_enabled"):
        monkeypatch.setattr(settings, flag, False)
    monkeypatch.setattr(settings, "light_research_codes", "")
    monkeypatch.setattr(settings, "light_expanded_codes", "")
    monkeypatch.setattr(settings, "index_codes", "")
    monkeypatch.setattr(eod.Worker, "request", lambda *a, **kw: pytest.fail("network"))
    monkeypatch.setattr(brief, "generate", lambda *a: pytest.fail("paid brief"))
    monkeypatch.setattr(forward_review, "ai_panel", lambda *a: pytest.fail("paid screen"))
    market._read_closes.cache_clear()
    yield sessions, clock
    market._read_closes.cache_clear()
    engine.dispose()


def watch(db, *codes, owner="a"):
    start = db.scalar(select(func.max(WatchlistItem.id))) or 0
    for index, code in enumerate(codes, start + 1):
        db.add(WatchlistItem(id=index, user_id=owner, code=code))
    db.flush()


def bar(code, day, close=11, **overrides):
    values = dict(code=code, trade_date=day, open=10, close=close, high=14, low=9,
                  amount=10000, volume=1000, source="baostock", fetched_at=stamp(day))
    return DailyBar(**{**values, **overrides})


def history(db, code, count=5, *, rising=True):
    for n, day in enumerate(market.recent_sessions(FRI, count)):
        db.add(bar(code, day, close=10 + n / 40 if rising else 10))


def test_empty_no_public_fallback_and_core_scope(store):
    sessions, _ = store
    with sessions.begin() as db:
        watch(db, A, owner="b")
        history(db, A, 120)
        history(db, B, 120)
    panel = research_pools.quality("a", "core")
    assert panel["summary"]["total"] == 0 and panel["summary"]["coverage"] is None
    assert brief.personal_summary("a")["items"] == []
    assert personal_review.report("a")["history"] == []
    assert research_sync.reserve("core", "a") is None
    assert len(market.get_kline(A, count=250, user_id="a")["bars"]) == 5
    with sessions.begin() as db:
        watch(db, "sz.000001", C)
        db.add_all([SimPosition(user_id="a", code=B, qty=100), SimPosition(user_id="a", code=D, qty=0)])
    items = research_pools.quality("a", "core")["items"]
    assert [r["code"] for r in items] == [B, C]
    assert items[0]["holding"] and items[0]["watchlist"] and items[0]["quantity"] == 100
    assert len(market.get_kline(B, count=250, user_id="a")["bars"]) == 120
    assert len(market.get_kline(B, count=250, user_id="b")["bars"]) == 5
    with sessions.begin() as db:
        db.execute(delete(WatchlistItem).where(WatchlistItem.user_id == "a"))
    assert market.daily_window(B, "a") == 120
    assert set(eod.core_codes()) == {A, B}


def test_denominator_keeps_halts_invalid_short_and_conflicting_bars(store):
    sessions, _ = store
    with sessions.begin() as db:
        watch(db, A, B, C, D)
        db.add(SimPosition(user_id="a", code=B, qty=200))
        history(db, A)
        db.add(bar(B, FRI - timedelta(days=1)))
        db.add(bar(C, FRI, volume=0))
        db.add(bar(D, FRI, source="ci_fixture"))
        db.get(Instrument, D).list_date = FRI
        for code, reason in ((A, "盘中临停"), (B, "tradestatus=0")):
            db.add(InstrumentSuspensionDaily(code=code, trade_date=FRI,
                                            reason=reason, source="provider", fetched_at=stamp(FRI)))
    panel = research_pools.quality("a", "core")
    stats = panel["summary"]
    assert stats["total"] == 4 and stats["valid"] == stats["consecutive5"] == 1
    assert stats["coverage"] == 0.25 and stats["windowCoverage"] == 0
    assert stats["suspended"] == stats["conflicts"] == stats["missing"] == stats["shortListing"] == 1
    assert stats["missingCodes"] == [D] and stats["conflictCodes"] == [C]
    by_code = {r["code"]: r for r in panel["items"]}
    assert by_code[B]["status"] == "suspended" and by_code[B]["holding"]
    assert by_code[B]["latest"]["tradeDate"] == "2026-12-10" and by_code[B]["changePercent"] is None
    assert by_code[A]["risks"] == ["有盘中临停记录"]
    assert by_code[D]["latest"] is None


def test_adjustment_status_time_and_suspension_conflicts_keep_sources(store):
    sessions, _ = store
    with sessions.begin() as db:
        watch(db, A, B, C, D)
        for code in (A, B, C):
            history(db, code)
        db.add(bar(D, FRI, fetched_at=stamp(FRI, 14)))
        db.add(AdjustFactor(code=A, ex_date=FRI, adjust_factor=0, fetched_at=stamp(FRI)))
        db.add(InstrumentSuspensionDaily(code=B, trade_date=FRI, reason="全天停牌",
                                        source="baostock", fetched_at=stamp(FRI)))
        for n, kind in enumerate(("st", "normal")):
            db.add(InstrumentStatusHistory(code=C, start_date=FRI - timedelta(days=n),
                                           status_type=kind, fetched_at=stamp(FRI)))
    assert research_pools.quality("a", "core")["summary"]["conflicts"] == 4
    assert personal_review.record("a") == "insufficient_data"
    with sessions() as db:
        assert db.scalar(select(func.count()).select_from(DailyBar)) == 16
        assert not db.scalar(select(PersonalObservation))


def test_scoped_retry_progress_stale_claim_recovery_and_frozen_denominator(store, monkeypatch):
    sessions, clock = store
    with sessions.begin() as db:
        watch(db, A, B)
        for code in (A, B):
            db.get(Instrument, code).list_date = FRI
    calls = []
    outage = True

    def request(worker, code, day, *, start, recent):
        assert day == start == FRI and recent
        calls.append((worker.source, code))
        if worker.source == "baostock" or (code == A and outage):
            raise TimeoutError("not shown in output")
        return [BarDTO(code=code, dt=datetime.combine(day, time.min), open=10, high=12, low=9,
                       close=11, amount=10000, volume=1000)]

    monkeypatch.setattr(eod.Worker, "request", request)
    old = research_sync.reserve("core", "a")
    assert research_sync.reserve("core", "a") is None
    clock.now += timedelta(minutes=11)
    assert research_pools.quality("a", "core")["sync"]["status"] == "interrupted"
    task = research_sync.reserve("core", "a")
    assert not research_sync._publish(old, {}, finished=True)
    research_sync.execute(task)
    panel = research_pools.quality("a", "core")
    assert panel["sync"]["status"] == "partial" and panel["sync"]["completed"] == 2
    assert panel["sync"]["failedCodes"] == [A] and panel["summary"]["missingCodes"] == [A]
    assert panel["summary"]["sources"] == {"akshare_sina": 1}
    assert "token" not in panel["sync"]
    assert research_pools.quality("b", "core")["sync"]["attempt"] == 0
    with sessions.begin() as db:
        watch(db, C)
    outage = False
    calls.clear()
    research_sync.execute(research_sync.reserve("core", "a"))
    assert calls == [("baostock", A), ("akshare_sina", A)]
    panel2 = research_pools.quality("a", "core")
    assert panel2["summary"]["valid"] == panel2["summary"]["total"] == 2
    assert panel2["version"] == panel["version"] and panel2["sync"]["previousFailures"] == 1
    assert panel2["sync"]["status"] == "succeeded"
    assert research_sync.execute(research_sync.reserve("core", "a"))["inserted"] == 0
    assert len(calls) == 2
    assert len(brief.personal_summary("a")["items"]) == 3


def test_sealed_gap_and_halt_do_not_trigger_fallback_or_writes(store, monkeypatch):
    sessions, _ = store
    with sessions.begin() as db:
        watch(db, A, B)
        for code in (A, B):
            db.get(Instrument, code).list_date = date(2026, 12, 10)
        db.add(TushareBootstrapDailyManifest(trade_date=date(2026, 12, 10),
                                              daily_count=1, factor_count=1,
                                              daily_sha256="a" * 64, factor_sha256="a" * 64))

    def request(worker, code, day, **kw):
        assert worker.source == "baostock" and kw["start"] == day == FRI
        return RecentSeries([], {day}, {day: False})

    monkeypatch.setattr(eod.Worker, "request", request)
    research_sync.execute(research_sync.reserve("core", "a"))
    panel = research_pools.quality("a", "core")
    assert panel["summary"]["suspended"] == 2
    assert "锁定" in panel["sync"]["details"][A]["issues"][0]
    with sessions() as db:
        assert not db.scalar(select(DailyBar))


def test_pools_config_independent_and_no_fabricated_market_coverage(store, monkeypatch):
    sessions, _ = store
    with sessions.begin() as db:
        watch(db, A)
        history(db, A)
    assert research_pools.quality("a", "market")["status"] == "disabled"
    assert research_pools.quality("a", "expanded")["status"] == "disabled"
    monkeypatch.setattr(settings, "light_research_codes", A)
    assert research_pools.quality("a", "research")["status"] == "invalid"
    monkeypatch.setattr(settings, "light_research_codes", ",".join(str(600000+i) for i in range(50)))
    task = research_sync.reserve("research")
    monkeypatch.setattr(settings, "light_research_codes", "")
    assert task.window == 5
    shared = research_pools.quality("b", "research")
    assert shared["summary"]["total"] == 50 and shared["summary"]["valid"] == 1
    assert shared["exchanges"] == ["SH"] and not shared["items"]
    assert research_pools.quality("a", "core")["summary"]["coverage"] == 1
    assert personal_review.record("a") == "created"
    assert forward_review.run_daily()["status"] == "insufficient_data"


def test_personal_observation_exact_dates_partial_late_and_no_backdating(store):
    sessions, clock = store
    with sessions.begin() as db:
        watch(db, A, B, C, D)
        for code in (A, B, C, D):
            history(db, code)
    assert personal_review.record("a") == "created"
    assert personal_review.record("a") == "recorded"
    original = personal_review.report("a")["history"][0]
    assert original["targetDate"] == str(MON) and original["status"] == "waiting"
    assert not personal_review.report("b")["history"]
    clock.now = datetime(2026, 12, 12, 22, tzinfo=MARKET_TZ)
    assert personal_review.record("a") == "holiday"
    with sessions.begin() as db:
        db.execute(delete(WatchlistItem))
        db.add(bar(A, MON))
        db.add(bar(B, MON, high=10, low=10, close=10))
        db.add(bar(C, TUE))
        db.add(InstrumentSuspensionDaily(code=D, trade_date=MON, reason="全天停牌",
                                        source="baostock", fetched_at=stamp(MON)))
    clock.now = datetime(2026, 12, 14, 14, tzinfo=MARKET_TZ)
    personal_review.settle_due()
    assert personal_review.report("a")["history"][0] == original
    clock.now = datetime(2026, 12, 14, 21, tzinfo=MARKET_TZ)
    personal_review.run_daily()
    result = personal_review.report("a")["history"][0]
    assert result["status"] == "partial" and result["verified"] == result["positive"] == 1
    observed = {i["code"]: i["result"] for i in result["picks"]}
    assert observed[A]["return"] == pytest.approx(0.1)
    assert {observed[c]["status"] for c in (B, C, D)} == {"locked", "missing", "suspended"}
    clock.now = datetime(2026, 12, 15, 23, 46, tzinfo=MARKET_TZ)
    with sessions.begin() as db:
        db.add(bar(C, MON, fetched_at=stamp(TUE)))
        db.get(DailyBar, (A, MON)).close = 12
    assert personal_review.record("a") == "missed_window"
    personal_review.settle_due("a")
    final = personal_review.report("a")["history"][0]
    latest = {i["code"]: i["result"] for i in final["picks"]}
    assert latest[A] == observed[A]
    assert latest[C]["status"] == "late" and latest[C]["firstIssue"] == "缺少目标日行情"
    assert final["version"] == original["version"]
    clock.now = datetime(2026, 12, 18, 22, tzinfo=MARKET_TZ)
    personal_review.settle_due()
    assert personal_review.report("a")["history"][0]["status"] == "expired"
    with sessions() as db:
        assert not db.scalar(select(ForwardScreen))


def test_valid_abstention_distinct_from_no_data(store):
    sessions, _ = store
    with sessions.begin() as db:
        watch(db, B)
    assert personal_review.record("a") == "insufficient_data"
    assert not personal_review.report("a")["history"]
    with sessions.begin() as db:
        history(db, B, rising=False)
    assert personal_review.record("a") == "no_candidates"
    assert personal_review.report("a")["history"][0]["status"] == "no_candidates"


def test_monday_digest_is_private_local_pit_and_repeatable(store):
    sessions, clock = store
    clock.now = datetime(2026, 12, 14, 8, 30, tzinfo=MARKET_TZ)
    with sessions.begin() as db:
        watch(db, A, B)
        watch(db, D, owner="b")
        db.add(SimPosition(user_id="a", code="sz.000001", qty=100))
        history(db, B)
        db.add(SimTrade(id="t", user_id="a", code=B, order_id="o", side="buy", qty=100,
                        price=10, amount=1000, traded_at=stamp(FRI, 10)))
        for i, at in enumerate((stamp(FRI), stamp(MON, 9))):
            db.add(NewsItem(id=str(i), code=B, title=f"事件{i}", source="news",
                            published_at=at.astimezone(MARKET_TZ).replace(tzinfo=None), fetched_at=at))
            db.add(FinancialSummary(code=B, report_date=date(2026, 9, 30), available_at=at,
                                    fetched_at=at, vintage=str(i), roe=2+i, source="financial"))
            db.add(CapitalFlowVintage(code=B, trade_date=FRI, available_at=at, fetched_at=at,
                                      vintage=str(i), main_net=10+i, source="flow"))
    digest = brief.personal_summary("a")
    assert digest["tradeDate"] == str(FRI) and [i["code"] for i in digest["items"]] == [B, A]
    first = digest["items"][0]
    assert first["watchlist"] and first["holding"] and first["netShares"] == 100
    assert first["news"]["title"] == "事件0"
    assert first["financial"]["roe"] == 2 and first["flow"]["mainNet"] == 10
    brief.generate_daily_personal()
    row = brief.get_latest("a")
    assert row["engine"] == "local" and row["dataPack"]["tradeDate"] == str(FRI)
    assert row["tradeDate"] == str(MON) and row["content"].count(f"/market/{B}") == 1
    assert not brief.get_brief(row["id"], "b") and not brief.get_brief(row["id"], None)
    clock.now += timedelta(hours=1)
    brief.generate_daily_personal()
    assert brief.get_latest("a") == row
    assert len(brief.list_briefs("a")) == 1
    assert brief.personal_summary("a")["items"][0]["financial"]["roe"] == 3


def test_http_scope_read_only_refresh_and_light_disabled(store, monkeypatch):
    sessions, _ = store
    with sessions.begin() as db:
        watch(db, A)
        watch(db, B, owner="b")
        history(db, A, 120)
    client = TestClient(app)
    endpoints = ["/market/data-quality", "/market/personal-review", "/brief/personal"]
    for endpoint in endpoints:
        assert client.get("/api/v1" + endpoint).status_code == 401
    identity = SimpleNamespace(id="a")
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: identity)
    monkeypatch.setitem(app.dependency_overrides, optional_market_user, lambda: identity)
    monkeypatch.setattr(rate_limit, "acquire_refresh_cooldown", lambda *args: None)
    for endpoint in endpoints:
        res = client.get("/api/v1" + endpoint + "?userId=b")
        assert res.status_code == 200 and B not in res.text
        assert "no-store" in res.headers["cache-control"]
    with sessions() as db:
        assert db.get(ResearchPoolDay, ("core:a", FRI)) is None
    url = "/api/v1/market/kline?symbol=600000&count=200"
    assert len(client.get(url).json()["data"]["bars"]) == 120
    assert client.post("/api/v1/market/data-quality/refresh").status_code == 202
    assert client.post("/api/v1/market/personal-review?record=true").json()["data"]["recorded"]
    identity.id = "b"
    assert len(client.get(url).json()["data"]["bars"]) == 5
    assert not client.get("/api/v1/market/personal-review").json()["data"]["history"]
    monkeypatch.setattr(settings, "light_mode", False)
    assert client.get("/api/v1/market/data-quality").json()["data"] == {"enabled": False}
    assert client.post("/api/v1/market/data-quality/refresh").status_code == 409


def test_light_jobs_do_not_require_public_market_or_train(store, monkeypatch):
    monkeypatch.setattr("apscheduler.schedulers.background.BackgroundScheduler.start", lambda self: None)
    monkeypatch.setattr(scheduler, "_scheduler", None)
    monkeypatch.setattr(settings, "enable_evolution_scheduler", False)
    jobs = {job.id for job in scheduler.start_scheduler().get_jobs()}
    assert {"light_core_sync", "personal_brief", "personal_review", "settle_personal_on_start"} <= jobs
    assert not jobs.intersection({"eod_sync", "light_market_sync", "forward_review",
                                  "process_prediction_ops_jobs", "match_pending_orders"})
