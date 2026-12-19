from datetime import UTC, date, datetime, time, timedelta

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.core.config import Settings, settings
from app.core.tz import MARKET_TZ
from app.models.market import (
    AdjustFactor,
    DailyBar,
    ForwardScreen,
    Instrument,
    InstrumentStatusHistory,
    InstrumentSuspensionDaily,
)
from app.models.research import ResearchPoolDay
from app.models.trading import SimPosition
from app.models.user import User
from app.models.watchlist import WatchlistItem
from app.services import forward_review as review
from app.services import ingest, market, research_pools

DAY = date(2026, 12, 11)
NEXT = date(2026, 12, 14)


@pytest.fixture
def store(monkeypatch):
    engine = create_engine("sqlite://")
    for model in (User, Instrument, DailyBar, ForwardScreen, ResearchPoolDay, WatchlistItem,
                  SimPosition, InstrumentSuspensionDaily, InstrumentStatusHistory, AdjustFactor):
        model.__table__.create(engine)
    factory = sessionmaker(engine)
    monkeypatch.setattr(settings, "light_mode", True)
    monkeypatch.setattr(settings, "light_market_enabled", True)
    monkeypatch.setattr(settings, "light_ai_enabled", False)
    monkeypatch.setattr(settings, "eod_mode", True)
    monkeypatch.setattr(market, "SessionLocal", factory)
    monkeypatch.setattr(review, "SessionLocal", factory)
    monkeypatch.setattr(review, "market_now", lambda: datetime(2026, 12, 11, 21, tzinfo=MARKET_TZ))
    monkeypatch.setattr(market, "_now", review.market_now)
    with factory.begin() as db:
        db.add(WatchlistItem(id=1, user_id="alice", code="600001.SH"))
    yield factory
    engine.dispose()


def seed(store, days, number=6):
    with store.begin() as db:
        for n in range(number):
            code = f"60000{n}.SH"
            if not db.get(Instrument, code):
                db.add(Instrument(code=code, name=code, exchange="SH"))
            for d in days:
                db.add(
                    DailyBar(
                        code=code,
                        trade_date=d,
                        open=10,
                        close=11,
                        high=12,
                        low=9,
                        volume=100,
                        amount=1050,
                        source="baostock",
                        fetched_at=datetime.combine(d, time(9), UTC),
                    )
                )


def test_modes():
    s = Settings(_env_file=None, light_mode=True, prediction_ops_enabled=True)
    assert s.eod_mode and not s.enable_realtime_fetch
    assert not s.enable_evolution_scheduler and not s.prediction_ops_enabled
    assert not s.light_ai_enabled and not s.light_panel_ai_enabled and not s.llmquant_enabled


def freeze_market(store, day):
    with store.begin() as db:
        members = {code: {} for code in db.scalars(select(Instrument.code))}
        research_pools.freeze(db, "market", None, day, review.market_now(), members, "baostock")


def test_windows_do_not_delete_old_rows(store):
    seed(store, market.recent_sessions(DAY, 130), 2)
    assert len(market.get_kline("600000.SH", count=500)["bars"]) == 5
    assert len(market.get_kline("600001.SH", count=500, user_id="alice")["bars"]) == 120
    assert len(market.get_kline("600001.SH", count=500, user_id="bob")["bars"]) == 5
    assert len(market.get_kline("600001.SH", count=500)["bars"]) == 5
    with store() as db:
        assert len(list(db.scalars(select(DailyBar)))) == 260


def test_screen_freezes_before_target_and_settles_once(store, monkeypatch):
    assert review.run_daily()["status"] == "insufficient_data"
    seed(store, market.recent_sessions(DAY, 5))
    freeze_market(store, DAY)
    monkeypatch.setattr(review, "ai_panel", lambda _: pytest.fail("paid call"))
    first = review.run_daily()
    assert first["status"] == "created"
    assert review.run_daily()["status"] == "recorded"
    report = review.report()
    assert report["latest"]["targetDate"] == str(NEXT)
    assert report["pending"] == 1 and not report["ai"]["samples"]
    seed(store, [NEXT + timedelta(days=1)])
    monkeypatch.setattr(review, "market_now", lambda: datetime(2026, 12, 15, 21, tzinfo=MARKET_TZ))
    freeze_market(store, date(2026, 12, 15))
    review.run_daily()
    assert review.report()["pending"] == 1
    seed(store, [NEXT])
    review.run_daily()
    report = review.report()
    assert report["rule"]["samples"] == 5 and report["rule"]["hitRate"] == 1
    assert report["rule"]["grossReturn"] == pytest.approx(0.1)
    assert report["settled"] == 1 and report["pending"] == 1
    assert report["latest"]["signalDate"] == "2026-12-15"
    review.run_daily()
    assert report == review.report()


def test_partial_market_and_intraday_do_not_publish(store, monkeypatch):
    seed(store, market.recent_sessions(DAY, 5))
    with store.begin() as db:
        db.add(Instrument(code="600008.SH", exchange="SH"))
    freeze_market(store, DAY)
    insufficient = review.run_daily()
    assert insufficient["status"] == "insufficient_data"
    assert insufficient["coverage"] == pytest.approx(6 / 7)
    monkeypatch.setattr(review, "market_now", lambda: datetime(2026, 12, 11, 14, tzinfo=MARKET_TZ))
    assert review.run_daily()["status"] == "closed_window"
    assert review.report()["latest"] is None


def test_performance():
    scores = review.performance([[0.2, 0], [-0.1], [0.03]])
    assert scores["hitRate"] == 0.5
    assert scores["grossReturn"] == pytest.approx(1.1 * 0.9 * 1.03 - 1)
    assert scores["maxDrawdown"] == pytest.approx(0.1)
    assert review.performance([])["grossReturn"] is None


def test_watchlist_fallback_fills_only_gaps(store, monkeypatch):
    from app.models.ingestion import IngestionRun, TushareBootstrapDailyManifest
    from app.providers.base import BarDTO
    from app.providers.eod import HistoryLoginError
    from app.services import eod

    for table in (IngestionRun, TushareBootstrapDailyManifest):
        table.__table__.create(store.kw["bind"])
    monkeypatch.setattr(eod, "SessionLocal", store)
    monkeypatch.setattr(ingest, "SessionLocal", store)
    days = market.recent_sessions(DAY, 5)
    seed(store, days[:-1], 1)

    def request(self, code, day, **kwargs):
        assert day == kwargs["start"] == DAY
        if self.source == "baostock":
            raise HistoryLoginError()
        return [
            BarDTO(
                code=code,
                dt=datetime.combine(d, datetime.min.time()),
                open=12,
                close=12,
                high=13,
                low=11,
                amount=1200,
                volume=100,
            )
            for d in days
        ]

    monkeypatch.setattr(eod.Worker, "request", request)
    assert eod.fill_recent(["600000.SH"], DAY, 5) == {"inserted": 1, "failed": []}
    assert eod.fill_recent(["600000.SH"], DAY, 5)["inserted"] == 0
    with store() as db:
        assert db.get(DailyBar, ("600000.SH", DAY)).source == "akshare_sina"
        assert db.get(DailyBar, ("600000.SH", days[0])).close == 11


def test_independent_ai_ballots(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from app.ai import deepseek

    client = MagicMock()
    client.with_options.return_value = client
    client.chat.completions.create.side_effect = [
        SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=c))])
        for c in ('["600000.SH","600000.SH"]', '["600001.SH"]', '["600001.SH"]')
    ]
    monkeypatch.setattr(deepseek, "get_client", lambda: client)
    selected, ballots = review.ai_panel([dict(code="600000.SH"), dict(code="600001.SH")])
    assert selected == ["600001.SH"]
    assert len(ballots) == 3
