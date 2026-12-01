from datetime import datetime, time, timedelta, timezone
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.database import Base, SessionLocal, engine
from app.main import app
from app.models import KlineDaily, KlineIntraday, MarketSubscription, PaperWatchlist, Stock, TradingCalendar, Watchlist
from app.services import minute_market_service as market
from app.services import watch_daily_service as daily
from app.services import watch_initial_service as initial
from app.services.collection_control import set_collection_controls
from app.services.market_sources import CHINA


NOW = datetime(2026, 11, 12, 22, 35, tzinfo=CHINA)


@pytest.fixture(autouse=True)
def database():
    assert engine.dialect.name == "sqlite"
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    with SessionLocal() as db:
        day = NOW.date() - timedelta(days=45)
        while day <= NOW.date() + timedelta(days=10):
            db.add(TradingCalendar(trade_date=day, is_open=day.weekday() < 5))
            day += timedelta(days=1)
        stock = Stock(code="300308.SZ", name="测试股票", market="SZ", security_type="stock")
        db.add(stock)
        db.flush()
        db.add(Watchlist(stock_id=stock.id, added_at=NOW.astimezone(timezone.utc)))
        market.sync_subscriptions(db)
        db.commit()


class Hub:
    def __init__(self, day=None, fail=False):
        self.day = day or NOW.date()
        self.fail = fail
        self.calls = []

    def calendar(self):
        raise AssertionError("Covered calendar must not fetch")

    def minutes(self, code, limit):
        self.calls.append((code, limit))
        if self.fail:
            raise RuntimeError("source unavailable")
        template = {"open": Decimal(10), "high": Decimal(12), "low": Decimal(9), "close": Decimal(11),
                    "volume": Decimal(100), "amount": Decimal(1100), "source": "sina"}
        rows = []
        for start in [time(9, 31), time(13, 1)]:
            for i in range(120):
                rows.append({**template, "bar_time": datetime.combine(self.day, start, CHINA) + timedelta(minutes=i)})
        # 源返回的跨日记录不能混入初始化日。
        return [{**rows[0], "bar_time": rows[0]["bar_time"] - timedelta(days=1)}, *rows]


def test_after_close_initial_fetch_is_visible_before_favorite_time_and_runs_once():
    hub = Hub()
    result = initial.run_watch_initial_cycle(now=NOW, hub=hub)
    assert result["status"] == "success" and result["initial_saved"] == 240
    assert initial.run_watch_initial_cycle(now=NOW, hub=hub)["status"] == "idle"
    assert hub.calls == [("300308.SZ", 240)]
    response = TestClient(app).get("/api/v1/stocks/300308.SZ/intraday").json()
    assert response["total"] == 240
    assert response["items"][0]["bar_time"] == "2026-11-12T09:31:00+08:00"
    with SessionLocal() as db:
        sub = db.scalar(select(MarketSubscription))
        assert sub.initial_status == "success" and sub.initial_trade_date == NOW.date()


def test_watchlist_daily_backfill_and_close_are_visible_in_kline_api(monkeypatch):
    previous_day = NOW.date() - timedelta(days=1)
    older_day = NOW.date() - timedelta(days=2)
    stamp = NOW.replace(hour=14)
    with SessionLocal() as db:
        stock = db.scalar(select(Stock))
        db.add(KlineDaily(stock_id=stock.id, trade_date=older_day, open=20, high=22, low=19, close=21, source="history"))
        db.commit()
    hub = Hub()
    calls = []

    def fetch(code, limit):
        calls.append((code, limit))
        return [
            {"trade_date": day, "open": 10, "high": 12, "low": 9, "close": 11, "volume": 100, "amount": None}
            for day in (older_day, previous_day, NOW.date())
        ]

    monkeypatch.setattr(hub, "daily", fetch, raising=False)
    daily.run_watch_daily_cycle(now=stamp, hub=hub)
    client = TestClient(app)
    path = "/api/v1/stocks/300308.SZ/kline"
    bars = client.get(path).json()["items"]
    assert [bar["trade_date"] for bar in bars] == [str(older_day), str(previous_day)]
    assert bars[0]["close"] == 21
    daily.run_watch_daily_cycle(now=NOW, hub=hub)
    daily.run_watch_daily_cycle(now=NOW + timedelta(minutes=1), hub=hub)
    assert calls == [("300308.SZ", 500), ("300308.SZ", 5)]
    bars = client.get(path).json()["items"]
    assert len(bars) == 3 and bars[-1]["trade_date"] == str(NOW.date())
    assert bars[-1]["close"] == 11 and bars[-1]["is_final"] is True


@pytest.mark.parametrize("when,day", [
    (NOW.replace(hour=8), NOW.date() - timedelta(days=1)),
    (NOW.replace(day=14), NOW.date() + timedelta(days=1)),
    (NOW.replace(day=16, hour=8), NOW.date() + timedelta(days=1)),
])
def test_preopen_and_weekend_use_calendar_latest_open_day(when, day):
    result = initial.run_watch_initial_cycle(now=when, hub=Hub(day))
    assert result["initial_dates"]["300308.SZ"] == str(day)
    with SessionLocal() as db:
        assert {r.bar_time.date() for r in db.scalars(select(KlineIntraday))} == {day}


def test_holiday_uses_previous_open_day_instead_of_simple_weekday():
    with SessionLocal() as db:
        db.get(TradingCalendar, NOW.date() + timedelta(days=1)).is_open = False
        db.commit()
    result = initial.run_watch_initial_cycle(now=NOW.replace(day=14), hub=Hub())
    assert result["initial_dates"]["300308.SZ"] == str(NOW.date())


def test_intraday_initialization_excludes_forming_minutes_and_other_dates():
    when = NOW.replace(hour=10, minute=5, second=30)
    with SessionLocal() as db:
        db.scalar(select(Watchlist)).added_at = when.astimezone(timezone.utc)
        db.scalar(select(MarketSubscription)).started_at = when.astimezone(timezone.utc)
        db.commit()
    result = initial.run_watch_initial_cycle(now=when, hub=Hub())
    assert result["saved"] == 35
    with SessionLocal() as db:
        sub = db.scalar(select(MarketSubscription))
        assert market.eligible_minute(when.replace(minute=6, second=0), when.replace(minute=6), [sub])
        rows = db.scalars(select(KlineIntraday).where(market.subscription_condition(db, sub.stock_id, "global"))).all()
        assert len(rows) == 35 and max(r.bar_time.time() for r in rows) == time(10, 5)


def test_live_cycle_continues_on_first_minute_after_intraday_initialization():
    when = NOW.replace(hour=10, minute=5, second=30)
    with SessionLocal() as db:
        db.scalar(select(Watchlist)).added_at = when.astimezone(timezone.utc)
        db.scalar(select(MarketSubscription)).started_at = when.astimezone(timezone.utc)
        db.commit()
    hub = Hub()
    initial.run_watch_initial_cycle(now=when, hub=hub)
    result = market.run_market_cycle("watchlist", now=when.replace(minute=6), hub=hub)
    assert result["tasks"]["watchlist"]["latest_bars"]["300308.SZ"] == "2026-11-12T10:06:00+08:00"
    assert len(hub.calls) == 2


@pytest.mark.parametrize("switch", ["enabled", "watchlist", "sina"])
def test_disabled_controls_prevent_initial_requests(switch):
    set_collection_controls({switch: False})
    hub = Hub()
    initial.run_watch_initial_cycle(now=NOW, hub=hub)
    assert hub.calls == []


def test_failed_initialization_retries_after_five_minutes_and_after_restart():
    hub = Hub(fail=True)
    assert initial.run_watch_initial_cycle(now=NOW, hub=hub)["status"] == "partial_failed"
    assert initial.run_watch_initial_cycle(now=NOW + timedelta(minutes=1), hub=hub)["status"] == "idle"
    hub.fail = False
    assert initial.run_watch_initial_cycle(now=NOW + timedelta(minutes=5), hub=hub)["status"] == "success"
    assert len(hub.calls) == 2


def test_remove_during_request_discards_result_and_readd_starts_new_initialization():
    class RemoveHub(Hub):
        def minutes(self, code, limit):
            rows = super().minutes(code, limit)
            with SessionLocal() as db:
                db.delete(db.scalar(select(Watchlist)))
                db.commit()
            return rows
    initial.run_watch_initial_cycle(now=NOW, hub=RemoveHub())
    with SessionLocal() as db:
        assert db.scalars(select(KlineIntraday)).all() == []
        old = db.scalar(select(MarketSubscription))
        assert old.ended_at is not None and old.initial_status == "cancelled"
        db.add(Watchlist(stock_id=old.stock_id, added_at=NOW.astimezone(timezone.utc)))
        market.sync_subscriptions(db)
        db.commit()
    assert initial.run_watch_initial_cycle(now=NOW, hub=Hub())["saved"] == 240


def test_shared_request_initializes_global_and_paper_scopes_without_exposing_other_scope():
    with SessionLocal() as db:
        stock_id = db.scalar(select(Stock.id))
        db.add(PaperWatchlist(account_id=7, stock_id=stock_id, added_at=NOW.astimezone(timezone.utc)))
        market.sync_subscriptions(db)
        db.commit()
    hub = Hub()
    initial.run_watch_initial_cycle(now=NOW, hub=hub)
    assert len(hub.calls) == 1
    with SessionLocal() as db:
        for scope, count in [("global", 240), ("paper:7", 240), ("paper:8", 0)]:
            assert len(db.scalars(select(KlineIntraday).where(market.subscription_condition(db, stock_id, scope))).all()) == count


def test_lock_keeps_initialization_pending_for_scheduler():
    market._cycle_lock.acquire()
    try:
        assert initial.run_watch_initial_cycle(now=NOW, hub=object())["status"] == "already_running"
    finally:
        market._cycle_lock.release()
    assert initial.run_watch_initial_cycle(now=NOW, hub=Hub())["saved"] == 240


def test_source_gap_is_recorded_without_retrying_entire_day_forever():
    class GapHub(Hub):
        def minutes(self, code, limit):
            return [row for row in super().minutes(code, limit) if row["bar_time"].time() != time(14, 59)]
    hub = GapHub()
    result = initial.run_watch_initial_cycle(now=NOW, hub=hub)
    assert result["status"] == "partial_failed" and result["saved"] == 239
    assert result["missing_minutes"]["300308.SZ"] == ["2026-11-12T14:59:00"]
    assert initial.run_watch_initial_cycle(now=NOW, hub=hub)["status"] == "idle"


def test_favorite_endpoint_schedules_initial_fetch_immediately(monkeypatch):
    from app.api import router
    calls = []
    monkeypatch.setattr(router, "run_watch_initial_cycle", lambda code: calls.append(("minute", code)))
    monkeypatch.setattr(router, "run_watch_daily_cycle", lambda code: calls.append(("daily", code)))
    response = TestClient(app).post("/api/v1/watchlist", json={"code": "600000.SH"})
    assert response.status_code == 200 and response.json()["sync_status"] == "scheduled"
    assert calls == [("minute", "600000.SH"), ("daily", "600000.SH")]
