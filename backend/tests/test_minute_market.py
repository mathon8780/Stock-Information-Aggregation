from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.database import Base, SessionLocal, engine
from app.main import app
from app.models import CollectionState, KlineDaily, KlineIntraday, MarketSubscription, Stock, TradingCalendar, Watchlist
from app.services import market_sources as sources
from app.services import minute_market_service as market
from app.services.collection_control import collection_controls, set_collection_controls, set_data_collection_enabled
from app.services.market_request_guard import RequestThrottle, SourceBlockedError


NOW = datetime(2026, 11, 12, 10, 5, 3, tzinfo=sources.CHINA)


@pytest.fixture(autouse=True)
def market_database():
    assert engine.dialect.name == "sqlite"
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    with SessionLocal() as db:
        market.ensure_indices(db)
        db.add(TradingCalendar(trade_date=NOW.date(), is_open=True))
        db.commit()


def add_watch(at=None):
    with SessionLocal() as db:
        stock = Stock(code="600000.SH", name="Test", market="SH", security_type="stock")
        db.add(stock)
        db.flush()
        db.add(Watchlist(stock_id=stock.id, added_at=(at or NOW.replace(minute=2, second=35)).astimezone(timezone.utc)))
        market.sync_subscriptions(db)
        db.commit()
        return stock.id


class Hub:
    def __init__(self):
        self.calls = []

    def quotes(self, codes, now):
        self.calls.append(("quotes", codes))
        return {code: sources.validate_bar({"open": 10, "high": 12, "low": 9, "close": 11, "volume": 123,
                "amount": 1353, "previous_close": Decimal(10), "source": "sina", "source_time": now}) for code in codes}

    def minutes(self, code, limit):
        self.calls.append(("minutes", code, limit))
        return [sources.validate_bar({"open": 10, "high": 12, "low": 9, "close": 11,
                "volume": 101, "amount": 1111, "source": "sina", "bar_time": NOW.replace(minute=minute, second=0)}) for minute in [1, 2, 3, 4, 5, 6]]

    def calendar(self):
        raise AssertionError("Covered calendar must not fetch")


def test_today_indices_update_same_five_rows_without_history():
    hub = Hub()
    result = market.run_market_cycle("indices", NOW, hub)["tasks"]["indices"]
    assert result["daily_saved"] == 5 and result["minute_saved"] == 25
    market.run_market_cycle("indices", NOW + timedelta(minutes=1), hub)
    with SessionLocal() as db:
        rows = db.scalars(select(KlineDaily)).all()
        assert len(rows) == 5
        assert {row.trade_date for row in rows} == {NOW.date()}
        assert all(row.source == "sina" and not row.is_final for row in rows)
        assert len(db.scalars(select(Stock)).all()) == 5
        minute_rows = db.scalars(select(KlineIntraday)).all()
        assert len(minute_rows) == 30
        assert all(row.period_minutes == 1 and row.bar_time.date() == NOW.date() for row in minute_rows)
        assert db.scalars(select(MarketSubscription)).all() == []
    # 默认指数分钟线不依赖收藏，也不能套用股票的收藏时间过滤。
    response = TestClient(app).get("/api/v1/stocks/000001.SH/intraday")
    assert response.status_code == 200 and response.json()["total"] == 6


def test_explicit_today_sync_accepts_close_but_automatic_cycle_still_waits():
    evening = NOW.replace(hour=20)
    class CloseHub(Hub):
        def quotes(self, codes, now, allow_closed=False):
            assert allow_closed is True
            return super().quotes(codes, now.replace(hour=15, minute=0, second=0))
        def minutes(self, code, limit):
            template = super().minutes(code, limit)[0]
            return [{**template, "bar_time": NOW.replace(hour=hour, minute=0, second=0) + timedelta(minutes=minute)}
                    for hour in (9, 13) for minute in (range(31, 151) if hour == 9 else range(1, 121))]
    assert market.run_market_cycle("indices", evening, object())["status"] == "waiting_session"
    result = market.run_market_cycle("indices", evening, CloseHub(), today=True)
    assert result["tasks"]["indices"]["daily_saved"] == 5
    assert result["tasks"]["indices"]["minute_saved"] == 1200
    assert result["tasks"]["indices"]["status"] == "success"
    with SessionLocal() as db:
        rows = db.scalars(select(KlineDaily)).all()
        assert len(rows) == 5 and all(row.is_final for row in rows)


def test_index_minute_failure_keeps_successful_daily_data():
    class NoMinuteHub(Hub):
        def minutes(self, code, limit):
            raise RuntimeError("minute unavailable")
    result = market.run_market_cycle("indices", NOW, NoMinuteHub())["tasks"]["indices"]
    assert result["status"] == "partial_failed"
    assert result["daily_saved"] == 5 and result["minute_saved"] == 0
    assert len(result["failed_codes"]) == 5
    with SessionLocal() as db:
        assert len(db.scalars(select(KlineDaily)).all()) == 5
        assert db.scalars(select(KlineIntraday)).all() == []


def test_missing_index_minutes_are_reported_without_fabricating_bars():
    result = market.run_market_cycle("indices", NOW, Hub())["tasks"]["indices"]
    assert result["status"] == "partial_failed"
    assert result["minute_saved"] == 25
    assert all("2026-11-12T09:31:00" in gaps for gaps in result["missing_minutes"].values())


def test_after_close_quote_validation_uses_close_time_and_rejects_previous_day(monkeypatch):
    evening = NOW.replace(hour=20)
    close = evening.replace(hour=15, minute=0, second=0)
    monkeypatch.setattr(sources, "_get", lambda *args, **kwargs: SimpleNamespace(content=b"fake"))
    def quotes(_):
        return {"000001.SH": {"source_time": close}, "399001.SZ": {"source_time": close - timedelta(days=1)}}
    monkeypatch.setattr(sources, "parse_sina_quotes", quotes)
    monkeypatch.setattr(sources, "parse_tencent_quotes", quotes)
    hub = sources.MarketSourceHub()
    with pytest.raises(RuntimeError):
        hub.quotes(["000001.SH"], evening)
    assert list(hub.quotes(["000001.SH", "399001.SZ"], evening, allow_closed=True)) == ["000001.SH"]


def test_watch_only_full_closed_minutes_after_exact_subscription_time_and_idempotent():
    stock_id = add_watch()
    hub = Hub()
    market.run_market_cycle("watchlist", NOW, hub)
    market.run_market_cycle("watchlist", NOW, hub)
    with SessionLocal() as db:
        rows = db.scalars(select(KlineIntraday).order_by(KlineIntraday.bar_time)).all()
        assert [r.bar_time.minute for r in rows] == [4, 5]
        assert all(r.period_minutes == 1 and r.is_final and r.volume == 101 for r in rows)
        assert db.scalars(select(KlineDaily).where(KlineDaily.stock_id == stock_id)).all() == []
    result = TestClient(app).get("/api/v1/stocks/600000.SH/intraday").json()
    assert result["total"] == 2
    assert result["items"][0]["bar_start"] == "2026-11-12T10:03:00+08:00"
    assert result["items"][0]["bar_time"] == "2026-11-12T10:04:00+08:00"


def test_remove_and_readd_preserves_intervals_and_stops_network():
    stock_id = add_watch()
    hub = Hub()
    with SessionLocal() as db:
        row = db.scalar(select(Watchlist))
        db.delete(row)
        market.sync_subscriptions(db)
        db.commit()
        assert db.scalar(select(MarketSubscription)).ended_at is not None
    market.run_market_cycle("watchlist", NOW, hub)
    assert hub.calls == []
    with SessionLocal() as db:
        db.add(Watchlist(stock_id=stock_id, added_at=NOW.astimezone(timezone.utc)))
        market.sync_subscriptions(db)
        db.commit()
        rows = db.scalars(select(MarketSubscription).order_by(MarketSubscription.id)).all()
        assert len(rows) == 2
        assert rows[0].ended_at is not None and rows[1].ended_at is None


def test_scope_filters_bars_collected_for_other_users():
    stock_id = add_watch()
    with SessionLocal() as db:
        for minute in [1, 4, 5]:
            db.add(KlineIntraday(stock_id=stock_id, period_minutes=1, bar_time=NOW.replace(minute=minute, second=0, tzinfo=None)))
        db.commit()
        global_rows = db.scalars(select(KlineIntraday).where(market.subscription_condition(db, stock_id, "global"))).all()
        other_rows = db.scalars(select(KlineIntraday).where(market.subscription_condition(db, stock_id, "paper:9"))).all()
        assert [r.bar_time.minute for r in global_rows] == [4, 5]
        assert other_rows == []


@pytest.mark.parametrize("when", [NOW.replace(hour=8), NOW.replace(hour=12), NOW.replace(hour=16), NOW + timedelta(days=2)])
def test_closed_session_never_calls_a_source(when):
    assert market.run_market_cycle(now=when, hub=object())["status"] == "waiting_session"


def test_holiday_and_master_switch_and_task_switch_prevent_requests():
    with SessionLocal() as db:
        db.get(TradingCalendar, NOW.date()).is_open = False
        db.commit()
    assert market.run_market_cycle(now=NOW, hub=object())["status"] == "waiting_session"
    set_data_collection_enabled(False)
    assert market.run_market_cycle(now=NOW, hub=object())["status"] == "disabled"
    set_collection_controls({"indices": False, "watchlist": False, "enabled": True})
    assert market.run_market_cycle(now=NOW, hub=object())["status"] == "disabled"


def test_calendar_failure_is_visible_and_does_not_fetch_quotes():
    with SessionLocal() as db:
        db.delete(db.get(TradingCalendar, NOW.date()))
        db.commit()
    class MissingCalendar(Hub):
        def calendar(self):
            raise RuntimeError("calendar unavailable")
    hub = MissingCalendar()
    assert market.run_market_cycle(now=NOW, hub=hub)["status"] == "failed"
    assert hub.calls == []
    with SessionLocal() as db:
        assert "calendar unavailable" in db.get(CollectionState, "indices").error_message


def test_collection_controls_preserve_individual_switches_and_reject_strings(admin_headers):
    client = TestClient(app, headers=admin_headers)
    assert client.put("/api/v1/settings/collection", json={"indices": False, "sina": False}).status_code == 200
    set_data_collection_enabled(False)
    set_data_collection_enabled(True)
    assert collection_controls()["indices"] is False
    assert collection_controls()["sina"] is False
    assert collection_controls()["eastmoney"] is False
    assert client.put("/api/v1/settings/collection", json={"watchlist": "true"}).status_code == 422


def test_source_cooldown_persists_and_does_not_block_another_channel(monkeypatch):
    calls = []
    def fake_get(self, url, **kwargs):
        calls.append(url)
        return SimpleNamespace(status_code=403 if "sina" in url else 200, headers={}, raise_for_status=lambda: None)
    monkeypatch.setattr(sources.requests.Session, "get", fake_get)
    for name in ["sina", "tencent"]:
        monkeypatch.setitem(sources._guards, name, RequestThrottle(interval=0, jitter=0))
    with pytest.raises(SourceBlockedError):
        sources._get("sina", "https://sina.test/")
    # 模拟进程内限流器丢失，数据库冷却仍必须有效。
    monkeypatch.setitem(sources._guards, "sina", RequestThrottle(interval=0, jitter=0))
    with pytest.raises(SourceBlockedError):
        sources._get("sina", "https://sina.test/")
    assert sources._get("tencent", "https://tencent.test/").status_code == 200
    assert calls == ["https://sina.test/", "https://tencent.test/"]


def test_parsers_normalize_units_and_reject_invalid_ohlc():
    v = [""] * 38
    for i, value in {1: "Test", 3: "11", 4: "10", 5: "10", 30: "20261112100500", 33: "12", 34: "9", 36: "1.01", 37: "0.1111"}.items():
        v[i] = value
    row = sources.parse_tencent_quotes('v_sh600000="' + "~".join(v) + '";')["600000.SH"]
    assert row["volume"] == 101 and row["amount"] == 1111
    with pytest.raises(ValueError):
        sources.validate_bar({"open": 10, "high": 9, "low": 8, "close": 11})


def test_collect_once_never_overlaps_and_disabled_manual_request_is_blocked(admin_headers):
    market._cycle_lock.acquire()
    try:
        assert market.run_market_cycle(now=NOW, hub=object())["status"] == "already_running"
    finally:
        market._cycle_lock.release()
    set_data_collection_enabled(False)
    assert TestClient(app, headers=admin_headers).post("/api/v1/settings/collection/run").status_code == 503


def test_adding_unknown_code_does_not_fetch_history_even_when_collection_disabled():
    set_data_collection_enabled(False)
    client = TestClient(app)
    response = client.post("/api/v1/watchlist", json={"code": "600000.SH"})
    assert response.status_code == 200
    with SessionLocal() as db:
        assert len(db.scalars(select(MarketSubscription)).all()) == 1
        assert not db.scalars(select(KlineDaily)).all()
        assert not db.scalars(select(KlineIntraday)).all()
