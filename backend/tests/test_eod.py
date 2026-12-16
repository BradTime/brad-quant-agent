from datetime import date, datetime

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.core.tz import MARKET_TZ
from app.models.ingestion import IngestionRun
from app.models.market import DailyBar, Instrument
from app.providers.base import BarDTO
from app.services import eod, ingest, market, scheduler, trading

DAY = date(2026, 12, 11)
CODE = "600000.SH"
INDEX = "000001.SH"


@pytest.fixture
def db(monkeypatch):
    engine = create_engine("sqlite://")
    for model in (Instrument, DailyBar, IngestionRun):
        model.__table__.create(engine)
    factory = sessionmaker(engine)
    for module in (market, ingest, eod):
        monkeypatch.setattr(module, "SessionLocal", factory)
    monkeypatch.setattr(settings, "light_mode", False)
    monkeypatch.setattr(settings, "eod_mode", True)
    monkeypatch.setattr(settings, "index_codes", INDEX)
    now = datetime(2026, 12, 11, 17, tzinfo=MARKET_TZ)
    monkeypatch.setattr(eod, "market_now", lambda: now)
    monkeypatch.setattr(market, "_now", lambda: now)
    market._read_closes.cache_clear()
    yield factory
    market._read_closes.cache_clear()
    engine.dispose()


def bar(code, day=DAY):
    return BarDTO(
        code=code,
        dt=datetime.combine(day, datetime.min.time()),
        open=10,
        high=11,
        low=9,
        close=11,
        volume=1000,
        amount=10500,
    )


def test_eod_sync_and_local_reads(db, monkeypatch):
    calls = []

    def request(self, code, day):
        if not code:
            return {CODE: "浦发银行", "510300.SH": "ETF"}
        calls.append((self.source, code))
        if code == CODE and self.source == "baostock":
            return [bar(code, date(2026, 12, 10))]
        return [bar(code)]

    monkeypatch.setattr(eod.Worker, "request", request)
    assert eod.sync(check_only=True, sample=1)["covered"] == 2
    with db() as session:
        assert not session.scalar(select(Instrument))
        assert not session.scalar(select(DailyBar))
        session.add(
            DailyBar(
                code=CODE,
                trade_date=date(2026, 12, 10),
                open=10,
                high=10,
                low=10,
                close=10,
                volume=200,
                amount=2000,
            )
        )
        session.commit()
    assert eod.sync()["sources"] == {"baostock": 1, "akshare_sina": 1}
    calls.clear()
    assert eod.sync()["sources"] == {"existing": 2}
    assert not calls
    with db() as session:
        assert list(session.scalars(select(IngestionRun.status))) == ["ready", "ready"]
    monkeypatch.setattr(market, "_fetch_quotes", lambda: pytest.fail("live"))
    monkeypatch.setattr(market, "_fetch_indices", lambda: pytest.fail("live"))
    q = market.get_quotes()["stocks"][0]
    assert q["code"] == CODE and q["changePercent"] == 10
    assert q["staleReason"] == "last_close" and not q["executable"]
    assert q["asOf"] == int(datetime(2026, 12, 11, 15, tzinfo=MARKET_TZ).timestamp() * 1000)
    assert market.get_market_overview()[0]["index"] == INDEX
    assert market.screen_stocks({"priceMin": 11})["total"] == 1
    assert market.get_quote(CODE)["price"] == 11
    assert ingest.fetch_quotes(["600000"])[0].price == 11
    assert trading._execution_snapshot(CODE) is None
    monkeypatch.setattr(market, "_now", lambda: datetime(2026, 12, 11, 14, tzinfo=MARKET_TZ))
    assert market.get_quote(CODE)["price"] == 10


def test_gap_and_retry(db, monkeypatch):
    missing = True

    def request(self, code, day):
        if not code:
            return {CODE: "浦发银行"}
        if missing and code == CODE:
            raise TimeoutError
        return [bar(code)]

    monkeypatch.setattr(eod.Worker, "request", request)
    assert eod.sync()["missing"] == [CODE]
    missing = False
    assert eod.sync()["sources"] == {"existing": 1, "baostock": 1}
    with pytest.raises(ValueError):
        eod.sync(date(2026, 12, 14))
    assert eod.sync(date(2026, 12, 5))["skipped"] == "休市"


def test_eod_schedule(db, monkeypatch):
    monkeypatch.setattr(settings, "enable_scheduler", True)
    monkeypatch.setattr(
        "apscheduler.schedulers.background.BackgroundScheduler.start", lambda self: None
    )
    monkeypatch.setattr(scheduler, "_scheduler", None)
    jobs = {j.id: j for j in scheduler.start_scheduler().get_jobs()}
    assert "16,20" in str(jobs["eod_sync"].trigger)
    assert not {"refresh_quotes", "refresh_indices", "match_pending_orders"} & jobs.keys()
    assert "settle_day_orders" in jobs


def test_eod_readiness_without_realtime_cache(db, monkeypatch):
    from fastapi.testclient import TestClient

    from app.api import health
    from app.main import app
    from app.services import quote_cache

    monkeypatch.setattr(health, "engine", db.kw["bind"])
    monkeypatch.setattr(settings, "enable_scheduler", True)
    monkeypatch.setattr(settings, "process_role", "all")
    monkeypatch.setattr(settings, "readiness_startup_grace_seconds", 0)
    monkeypatch.setattr(scheduler, "scheduler_running", lambda: True)
    monkeypatch.setattr(quote_cache.cache, "status", lambda: {})
    response = TestClient(app).get("/ready")
    assert response.status_code == 200, response.text
    assert response.json()["data"]["marketMode"] == "eod"


def test_eod_stops_after_consecutive_failures(db, monkeypatch):
    names = {f"6000{i:02d}.SH": "测试" for i in range(12)}
    calls = []

    def request(self, code, day):
        if not code:
            return names
        calls.append(code)
        return []

    monkeypatch.setattr(eod.Worker, "request", request)
    result = eod.sync(priority=["600011.SH"])
    assert calls[:2] == [INDEX, "600011.SH"]
    assert result["stoppedEarly"] and result["unattempted"] == 3
    assert len(result["missing"]) == 13


def test_fixture_prices_are_excluded_from_history_and_market(db, monkeypatch):
    from app.backtest import data

    monkeypatch.setattr(data, "SessionLocal", db)
    with db.begin() as session:
        session.add(Instrument(code=CODE, exchange="SH", name="浦发银行"))
        for day, source, price in [(10, "baostock", 10), (11, "ci_fixture", 999)]:
            session.add(
                DailyBar(
                    code=CODE,
                    trade_date=date(2026, 12, day),
                    open=price,
                    high=price,
                    low=price,
                    close=price,
                    volume=100,
                    amount=100 * price,
                    source=source,
                )
            )
    assert data.trading_calendar("2026-12-10", "2026-12-11") == [date(2026, 12, 10)]
    assert market.get_quote(CODE)["price"] == 10
    assert len(market.get_kline(CODE)["bars"]) == 1
    assert (
        ingest._dataset_actual_range(CODE, "daily", "2026-12-10", "2026-12-11")["end"]
        == "2026-12-10"
    )
