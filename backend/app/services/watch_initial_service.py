"""每次收藏先初始化最近一个交易日的完整分钟区间。"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone

from sqlalchemy import select

from app.database import SessionLocal
from app.models import MarketSubscription, Stock, TradingCalendar
from app.services.collection_control import require_task_collection, task_collection_enabled, collection_controls
from app.services.event_bus import publish_event
from app.services.ingest_service import record_collection_job
from app.services.market_sources import CHINA, MarketSourceHub, local_time


def latest_trade_date(db, hub, now: datetime, ready_at: time) -> date:
    """当日数据尚未就绪或休市时，使用最近开市日。"""
    stop = now.date()
    start = stop - timedelta(days=31)
    calendar = {row.trade_date: row.is_open for row in db.scalars(select(TradingCalendar).where(
        TradingCalendar.trade_date >= start, TradingCalendar.trade_date <= stop))}
    if len(calendar) != (stop - start).days + 1:
        dates = hub.calendar()
        if not dates or dates[0] > start or dates[-1] < stop:
            raise ValueError("交易日历未覆盖最近交易日")
        opened = set(dates)
        day = start
        while day <= stop:
            if day not in calendar:
                db.add(TradingCalendar(trade_date=day, is_open=day in opened))
                calendar[day] = day in opened
            day += timedelta(days=1)
        db.commit()
    cutoff = stop if now.time() >= ready_at else stop - timedelta(days=1)
    days = [day for day, is_open in calendar.items() if is_open and day <= cutoff]
    if not days:
        raise ValueError("最近31天没有可用交易日")
    return max(days)


def run_watch_initial_cycle(code: str | None = None, now: datetime | None = None, hub: MarketSourceHub | None = None, retry: bool = False):
    from app.services import minute_market_service as market

    if not task_collection_enabled("watchlist"):
        return {"status": "disabled"}
    now = local_time(now or datetime.now(timezone.utc))
    with market._exclusive_cycle() as acquired:
        if not acquired:
            # 收藏已持久化，下轮调度继续处理，不丢弃排队请求。
            return {"status": "already_running"}
        market._running = True
        try:
            with SessionLocal() as db:
                market.sync_subscriptions(db)
                db.commit()
                pairs = db.execute(select(MarketSubscription, Stock).join(Stock).where(
                    MarketSubscription.ended_at.is_(None), Stock.security_type == "stock").order_by(Stock.code)).all()
                pending = {}
                for sub, stock in pairs:
                    if code and stock.code != code.upper():
                        continue
                    if sub.initial_status in {"success", "partial_failed"}:
                        continue
                    if not retry and sub.initial_attempted_at and now - market.stored_time(sub.initial_attempted_at) < timedelta(minutes=5):
                        continue
                    pending.setdefault(stock.code, []).append(sub.id)
                if not pending:
                    return {"status": "idle"}
                state = market._state(db, "watchlist")
                state.status, state.started_at = "running", now.astimezone(timezone.utc)
                state.error_message = None
                db.commit()
                hub = hub or MarketSourceHub()
                result = {"saved": 0, "initial_saved": 0, "initial_dates": {}, "latest_bars": {}, "failed_codes": [], "missing_minutes": {}}
                try:
                    require_task_collection("watchlist")
                    if not collection_controls()["sina"]:
                        raise RuntimeError("新浪渠道已关闭")
                    day = latest_trade_date(db, hub, now, time(9, 31))
                except Exception as exc:
                    for ids in pending.values():
                        for sub in db.scalars(select(MarketSubscription).where(MarketSubscription.id.in_(ids))):
                            sub.initial_status, sub.initial_error = "failed", str(exc)
                            sub.initial_attempted_at = now.astimezone(timezone.utc)
                    result["failed_codes"] = [{"code": key, "error": str(exc)} for key in pending]
                    db.commit()
                else:
                    reference = now if day == now.date() else datetime.combine(day, time(15), CHINA)
                    for stock_code, ids in pending.items():
                        if not task_collection_enabled("watchlist"):
                            break
                        for sub in db.scalars(select(MarketSubscription).where(MarketSubscription.id.in_(ids))):
                            sub.initial_status, sub.initial_error = "running", None
                            sub.initial_attempted_at = now.astimezone(timezone.utc)
                        db.commit()
                        publish_event("collection.updated", {"task": "watchlist"})
                        try:
                            rows = hub.minutes(stock_code, 240)
                            require_task_collection("watchlist")
                            if not collection_controls()["sina"]:
                                raise RuntimeError("新浪渠道已关闭，丢弃在途结果")
                            db.expire_all()
                            market.sync_subscriptions(db)
                            active = db.scalars(select(MarketSubscription).where(
                                MarketSubscription.id.in_(ids), MarketSubscription.ended_at.is_(None))).all()
                            if not active:
                                for sub in db.scalars(select(MarketSubscription).where(MarketSubscription.id.in_(ids))):
                                    sub.initial_status = "cancelled"
                                db.commit()
                                continue
                            accepted = {row["bar_time"]: row for row in rows if market.eligible_minute(row["bar_time"], reference)}
                            if not accepted:
                                raise ValueError(f"分钟源未返回{day}的有效数据，可能停牌或渠道延迟")
                            stock = db.scalar(select(Stock).where(Stock.code == stock_code))
                            market._store_minutes(db, stock.id, accepted)
                            db.flush()
                            missing = market._missing_index_minutes(db, stock.id, reference)
                            warning = f"分钟源缺少{len(missing)}个区间，已保留有效数据" if missing else None
                            for sub in active:
                                sub.initial_trade_date = day
                                sub.initial_status = "partial_failed" if missing else "success"
                                sub.initial_error = warning
                            db.commit()
                            result["saved"] += len(accepted)
                            result["initial_saved"] += len(accepted)
                            result["initial_dates"][stock_code] = day.isoformat()
                            result["latest_bars"][stock_code] = max(accepted).isoformat()
                            if missing:
                                result["missing_minutes"][stock_code] = missing
                                result["failed_codes"].append({"code": stock_code, "error": warning})
                            if any(sub.scope == "global" for sub in active):
                                publish_event("intraday.updated", {"code": stock_code, "period_minutes": 1})
                                publish_event("watchlist.updated", {"code": stock_code, "action": "synced"})
                            for scope in {sub.scope for sub in active if sub.scope.startswith("paper:")}:
                                publish_event("paper_watchlist.updated", {"code": stock_code, "action": "synced"},
                                              account_id=int(scope.split(":", 1)[1]))
                        except Exception as exc:
                            db.rollback()
                            for sub in db.scalars(select(MarketSubscription).where(MarketSubscription.id.in_(ids))):
                                sub.initial_status, sub.initial_error = "failed", str(exc)
                            db.commit()
                            result["failed_codes"].append({"code": stock_code, "error": str(exc)})
                state = market._state(db, "watchlist")
                state.status = "partial_failed" if result["failed_codes"] else "success"
                state.summary = result
                state.finished_at = datetime.now(timezone.utc)
                state.error_message = str(result["failed_codes"]) if result["failed_codes"] else None
                if state.status == "success":
                    state.last_success_at = state.finished_at
                record_collection_job(db, "watch_initial_1m", "sina", state.status, result,
                                      {"codes": list(pending), "subscription_ids": [sid for ids in pending.values() for sid in ids]})
                db.commit()
                publish_event("collection.updated", {"task": "watchlist"})
                publish_event("jobs.updated", {})
                return {"status": state.status, **result}
        finally:
            market._running = False
