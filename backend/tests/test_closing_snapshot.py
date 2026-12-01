from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, select, text

from app.database import Base, SessionLocal, engine
from app.main import app
from app.models import CollectionState, KlineDaily, KlineIntraday, MarketSnapshot, Stock, TradingCalendar
from app.services import closing_snapshot_service as closing
from app.services import market_sources as sources
from app.services import minute_market_service as market
from app.services.collection_control import set_collection_controls


NOW = datetime(2026, 11, 12, 15, 35, tzinfo=sources.CHINA)
RAW = {"symbol": "sh600000", "name": "测试股票", "trade": "11", "settlement": "10", "open": "10",
       "high": "12", "low": "9", "volume": "100", "amount": "1100", "ticktime": "15:30:02",
       "mktcap": "12.5", "nmc": "10", "turnoverratio": "1.5", "per": "-2", "pb": "1"}


@pytest.fixture(autouse=True)
def database_and_clock(monkeypatch):
    assert engine.dialect.name == "sqlite"
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    with SessionLocal() as db:
        db.add(TradingCalendar(trade_date=NOW.date(), is_open=True))
        db.commit()
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)
    monkeypatch.setattr(closing, "datetime", Clock)


class Hub:
    def __init__(self, fail=False):
        self.calls = 0
        self.fail = fail

    def quotes(self, codes, now, allow_closed=False):
        assert allow_closed is True
        self.calls += 1
        return {"000001.SH": {"source_time": NOW.replace(hour=15, minute=0)}}

    def full_market_pages(self):
        rows = [{**sources.parse_sina_snapshot({**RAW, "symbol": symbol}), "collected_at": NOW.astimezone(timezone.utc)}
                for symbol in ("sh600000", "bj920000")]
        yield {"rows": rows, "rejected": [], "expected": 2, "page": 1, "pages": 1}
        if self.fail:
            raise RuntimeError("page request failed")


def test_close_schedule_stores_once_without_creating_klines_or_favorites():
    hub = Hub()
    assert closing.run_closing_snapshot(NOW.replace(minute=34), hub)["status"] == "waiting_close"
    result = closing.run_closing_snapshot(NOW, hub)
    assert result["status"] == "success" and result["saved"] == 2
    assert closing.run_closing_snapshot(NOW.replace(hour=21), hub)["status"] == "already_attempted"
    assert closing.run_closing_snapshot(NOW, hub, retry=True)["status"] == "already_attempted"
    assert hub.calls == 1
    with SessionLocal() as db:
        rows = db.scalars(select(MarketSnapshot)).all()
        assert len(rows) == 2
        assert all(r.trade_date == NOW.date() and r.source == "sina" for r in rows)
        assert all(r.source_time is None and r.source_clock == "15:30:02" for r in rows)
        assert rows[0].total_mv == 125000
        assert len(db.scalars(select(Stock)).all()) == 2
        assert db.scalars(select(KlineDaily)).all() == []
        assert db.scalars(select(KlineIntraday)).all() == []
    response = TestClient(app).get("/api/v1/market/snapshot").json()
    assert response["total"] == 2
    assert response["items"][0]["source"] == "sina"
    assert response["items"][0]["trade_date"] == "2026-11-12"


@pytest.mark.parametrize("switch", ["enabled", "closing_snapshot", "sina"])
def test_switches_prevent_network(switch):
    set_collection_controls({switch: False})
    hub = Hub()
    result = closing.run_closing_snapshot(NOW, hub)
    assert result["status"] == ("failed" if switch == "sina" else "disabled")
    assert hub.calls == 0


def test_weekend_and_holiday_do_not_fetch_quotes():
    hub = Hub()
    assert closing.run_closing_snapshot(NOW.replace(day=14), hub)["status"] == "waiting_close"
    with SessionLocal() as db:
        db.get(TradingCalendar, NOW.date()).is_open = False
        db.commit()
    assert closing.run_closing_snapshot(NOW, hub)["status"] == "skipped"
    assert closing.run_closing_snapshot(NOW, hub)["status"] == "already_attempted"
    assert hub.calls == 0


def test_failed_page_rolls_back_and_only_explicit_retry_runs_again():
    hub = Hub(fail=True)
    assert closing.run_closing_snapshot(NOW, hub)["status"] == "failed"
    with SessionLocal() as db:
        assert db.scalars(select(MarketSnapshot)).all() == []
        assert db.scalars(select(Stock)).all() == []
    assert closing.run_closing_snapshot(NOW, hub)["status"] == "already_attempted"
    assert hub.calls == 1
    hub.fail = False
    assert closing.run_closing_snapshot(NOW, hub, retry=True)["saved"] == 2


def test_disable_during_collection_discards_results():
    class StopHub(Hub):
        def full_market_pages(self):
            for page in super().full_market_pages():
                set_collection_controls({"closing_snapshot": False})
                yield page
    assert closing.run_closing_snapshot(NOW, StopHub())["status"] == "failed"
    with SessionLocal() as db:
        assert db.scalars(select(MarketSnapshot)).all() == []


def test_restart_marks_interrupted_attempt_and_does_not_hammer_source():
    with SessionLocal() as db:
        db.add(CollectionState(task="closing_snapshot", status="running", summary={"trade_date": str(NOW.date())}))
        db.commit()
    hub = Hub()
    assert closing.run_closing_snapshot(NOW, hub)["result"] == "failed"
    assert hub.calls == 0
    assert closing.run_closing_snapshot(NOW, hub, retry=True)["status"] == "success"


def test_partial_retry_updates_same_day_keys_instead_of_duplicates():
    hub = Hub()
    closing.run_closing_snapshot(NOW, hub)
    with SessionLocal() as db:
        db.get(CollectionState, "closing_snapshot").status = "partial_failed"
        db.commit()
    assert closing.run_closing_snapshot(NOW, hub, retry=True)["status"] == "success"
    with SessionLocal() as db:
        assert len(db.scalars(select(MarketSnapshot)).all()) == 2


def test_suspended_stock_retains_price_without_fabricating_ohlc():
    row = sources.parse_sina_snapshot({**RAW, "trade": "0", "open": "0", "high": "0", "low": "0", "volume": "0", "amount": "0"})
    assert row["close"] == 10 and row["no_trade"] is True
    assert row["open"] is None and row["high"] is None and row["low"] is None
    assert row["pe"] == -2 and row["total_mv"] == 125000
    with pytest.raises(ValueError):
        sources.parse_sina_snapshot({**RAW, "high": "8"})


@pytest.mark.parametrize("bad", ["duplicate", "missing", "count_change"])
def test_source_rejects_incomplete_or_unstable_pagination(monkeypatch, bad):
    calls = []
    def get(source, url, **kwargs):
        calls.append(url)
        if url.endswith("getHQNodeStockCount"):
            data = 3 if bad == "count_change" and len(calls) > 1 else 2
        else:
            data = [RAW] if bad == "missing" else [RAW, {**RAW, "symbol": "sh600000" if bad == "duplicate" else "sz000001"}]
        return SimpleNamespace(json=lambda: data)
    monkeypatch.setattr(sources, "_get", get)
    with pytest.raises(ValueError):
        list(sources.MarketSourceHub().full_market_pages())


def test_invalid_row_is_reported_as_partial_result():
    class PartialHub(Hub):
        def full_market_pages(self):
            for page in super().full_market_pages():
                yield {**page, "rows": page["rows"][:1], "rejected": [{"code": "bj920000", "error": "invalid price"}]}
    result = closing.run_closing_snapshot(NOW, PartialHub())
    assert result["status"] == "partial_failed" and result["saved"] == 1 and result["rejected_count"] == 1


def test_common_lock_prevents_overlap():
    market._cycle_lock.acquire()
    try:
        assert closing.run_closing_snapshot(NOW, object())["status"] == "already_running"
    finally:
        market._cycle_lock.release()


def test_scheduler_checks_close_task_even_when_minute_cycle_is_outside_session(monkeypatch):
    from app.services import watch_daily_service, watch_initial_service
    calls = []
    monkeypatch.setattr(watch_initial_service, "run_watch_initial_cycle", lambda: calls.append("initial"))
    monkeypatch.setattr(market, "run_market_cycle", lambda: calls.append("minute"))
    monkeypatch.setattr(closing, "run_closing_snapshot", lambda: calls.append("closing"))
    monkeypatch.setattr(watch_daily_service, "run_watch_daily_cycle", lambda: calls.append("daily"))
    market.run_scheduled_cycle()
    assert calls == ["initial", "minute", "closing", "daily"]


def test_setting_switch_and_manual_route_dispatch(admin_headers, monkeypatch):
    from app.api import router
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW
    monkeypatch.setattr(router, "datetime", Clock)
    calls = []
    monkeypatch.setattr(router, "run_closing_snapshot", lambda **kwargs: calls.append(kwargs))
    client = TestClient(app, headers=admin_headers)
    assert client.put("/api/v1/settings/collection", json={"closing_snapshot": False}).json()["tasks"]["closing_snapshot"]["enabled"] is False
    assert client.put("/api/v1/settings/collection", json={"closing_snapshot": "true"}).status_code == 422
    client.put("/api/v1/settings/collection", json={"closing_snapshot": True})
    assert client.post("/api/v1/settings/collection/run?task=closing_snapshot").status_code == 200
    assert calls == [{"retry": True}]


def test_existing_snapshot_schema_upgrades_without_losing_rows(monkeypatch):
    from app import database
    old_engine = create_engine("sqlite://")
    with old_engine.begin() as connection:
        connection.execute(text("CREATE TABLE market_snapshot (id INTEGER PRIMARY KEY, snapshot_time TIMESTAMP, stock_id INTEGER)"))
        connection.execute(text("INSERT INTO market_snapshot VALUES (1, CURRENT_TIMESTAMP, 1)"))
    monkeypatch.setattr(database, "engine", old_engine)
    database.init_db()
    database.init_db()
    assert {"source", "source_clock", "source_time", "trade_date"} <= {c["name"] for c in inspect(old_engine).get_columns("market_snapshot")}
    with old_engine.connect() as connection:
        assert connection.execute(text("SELECT source FROM market_snapshot WHERE id = 1")).scalar() == "unknown"
    old_engine.dispose()
