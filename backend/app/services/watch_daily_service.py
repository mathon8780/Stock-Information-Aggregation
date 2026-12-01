"""同步全局自选股的已收盘日 K。"""
from __future__ import annotations

from datetime import datetime, time, timedelta, timezone

from sqlalchemy import func, select

from app.database import SessionLocal
from app.models import CollectionState, KlineDaily, Stock, Watchlist
from app.services.collection_control import collection_controls, task_collection_enabled
from app.services.event_bus import publish_event
from app.services.ingest_service import record_collection_job
from app.services.market_request_guard import SourceBlockedError
from app.services.market_sources import MarketSourceHub, local_time
from app.services.watch_initial_service import latest_trade_date


DAILY_READY_AT = time(15, 5)
HISTORY_LIMIT = 500
MAX_TARGETS_PER_CYCLE = 4
RETRY_INTERVAL = timedelta(minutes=30)


def _enabled() -> bool:
    return task_collection_enabled("watchlist") and collection_controls()["sina"]


def _store_daily(db, stock_id: int, bars: dict) -> int:
    existing = {
        row.trade_date: row
        for row in db.scalars(select(KlineDaily).where(
            KlineDaily.stock_id == stock_id, KlineDaily.trade_date.in_(bars),
        ))
    }
    saved = 0
    for day, item in bars.items():
        row = existing.get(day)
        if row and row.is_final and all(getattr(row, field) is not None for field in ("open", "high", "low", "close")):
            continue
        if row is None:
            row = KlineDaily(stock_id=stock_id, trade_date=day)
            db.add(row)
        row.open, row.high, row.low, row.close = (item[key] for key in ("open", "high", "low", "close"))
        row.volume = int(item["volume"]) if item["volume"] is not None else None
        row.amount = item["amount"]
        row.source, row.adjustment, row.is_final = "sina", "none", True
        row.source_time = row.amplitude = row.change_pct = row.turnover_rate = None
        saved += 1
    return saved


def run_watch_daily_cycle(
    code: str | None = None, now: datetime | None = None, hub: MarketSourceHub | None = None, retry: bool = False,
) -> None:
    from app.services import minute_market_service as market

    if not _enabled():
        return
    now = local_time(now or datetime.now(timezone.utc))
    with market._exclusive_cycle() as acquired:
        if not acquired:
            return
        market._running = True
        try:
            with SessionLocal() as db:
                query = select(Stock, Watchlist.id).join(Watchlist).where(Stock.security_type == "stock").order_by(Stock.code)
                targets = db.execute(query.where(Stock.code == code.upper()) if code else query).all()
                if not targets:
                    return
                hub = hub or MarketSourceHub()
                day = latest_trade_date(db, hub, now, DAILY_READY_AT)
                attempts = 0
                for stock, watch_id in targets:
                    if attempts >= MAX_TARGETS_PER_CYCLE or not _enabled():
                        break
                    state_key = f"watch_daily:{stock.code}"
                    state = db.get(CollectionState, state_key)
                    latest = db.scalar(select(func.max(KlineDaily.trade_date)).where(
                        KlineDaily.stock_id == stock.id, KlineDaily.is_final, KlineDaily.trade_date <= day,
                        KlineDaily.open.is_not(None), KlineDaily.high.is_not(None),
                        KlineDaily.low.is_not(None), KlineDaily.close.is_not(None),
                    ))
                    if state and state.last_success_at and latest == day:
                        continue
                    if not retry and state and state.started_at and (state.summary or {}).get("expected_date") == day.isoformat():
                        if now - market.stored_time(state.started_at) < RETRY_INTERVAL:
                            continue
                    limit = min(HISTORY_LIMIT, max(5, (day - latest).days + 2)) if latest and state and state.last_success_at else HISTORY_LIMIT
                    attempts += 1
                    saved, error, blocked = 0, None, False
                    try:
                        source_rows = hub.daily(stock.code, limit)
                        if not _enabled():
                            break
                        active_watch_id = db.scalar(select(Watchlist.id).where(Watchlist.id == watch_id).with_for_update())
                        if active_watch_id is None:
                            continue
                        bars = {item["trade_date"]: item for item in source_rows}
                        if len(bars) != len(source_rows):
                            raise ValueError("日 K 来源返回重复交易日")
                        bars = {stamp: item for stamp, item in bars.items() if stamp <= day}
                        if not bars:
                            raise ValueError("来源未返回已收盘日 K")
                        saved = _store_daily(db, stock.id, bars)
                        newest = max(bars)
                        latest = max(latest, newest) if latest else newest
                        if latest < day:
                            error = "来源尚未返回最近交易日的日 K，可能停牌或数据延迟"
                        status = "partial_failed" if error else "success"
                    except Exception as exc:
                        db.rollback()
                        status, error, blocked = "failed", str(exc), isinstance(exc, SourceBlockedError)
                    state = market._state(db, state_key)
                    state.status, state.started_at, state.finished_at = status, now.astimezone(timezone.utc), datetime.now(timezone.utc)
                    state.error_message = error
                    if status != "failed":
                        state.last_success_at = state.finished_at
                    state.summary = {"daily_saved": saved, "expected_date": day.isoformat(),
                                     "latest_date": latest.isoformat() if latest else None}
                    record_collection_job(db, "watchlist_daily_kline", "sina", status, state.summary, {"code": stock.code}, error)
                    db.commit()
                    if saved:
                        publish_event("kline.updated", {"codes": [stock.code]})
                    publish_event("jobs.updated", {"job_type": "watchlist_daily_kline"})
                    if blocked:
                        break
        finally:
            market._running = False
