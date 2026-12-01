"""统一调度盘中行情、收藏初始化和收盘任务。"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager, suppress
from datetime import datetime, time, timedelta, timezone
from threading import Lock
from typing import Any

from sqlalchemy import or_, select, text

from app.database import SessionLocal, engine
from app.models import CollectionState, KlineDaily, KlineIntraday, MarketSnapshot, MarketSubscription, PaperWatchlist, Stock, TradingCalendar, Watchlist
from app.services.collection_control import TASKS, collection_controls, task_collection_enabled
from app.services.event_bus import publish_event
from app.services.ingest_service import get_or_create_stock, record_collection_job
from app.services.market_sources import CAPABILITIES, CHINA, MarketSourceHub, local_time, latest_market_time
from app.services.real_collector_service import MAIN_INDICES


_task: asyncio.Task | None = None
_cycle_lock = Lock()
_running = False
_next_run_at: str | None = None


def stored_time(value: datetime) -> datetime:
    # SQLite 测试库不保留时区；订阅和任务时间统一以 UTC 写入。
    return local_time(value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value)


def ensure_indices(db) -> None:
    for item in MAIN_INDICES:
        get_or_create_stock(db, item)
    db.commit()


def sync_subscriptions(db) -> None:
    """收藏配置是当前真相，订阅区间独立保留，避免删除收藏丢失时间边界。"""
    db.flush()
    wanted = {("global", row.stock_id): row.added_at for row in db.scalars(select(Watchlist))}
    wanted.update({(f"paper:{row.account_id}", row.stock_id): row.added_at for row in db.scalars(select(PaperWatchlist))})
    active = {(row.scope, row.stock_id): row for row in db.scalars(select(MarketSubscription).where(MarketSubscription.ended_at.is_(None)))}
    for key, stamp in wanted.items():
        if key not in active:
            db.add(MarketSubscription(scope=key[0], stock_id=key[1], started_at=stored_time(stamp).astimezone(timezone.utc)))
    for key, row in active.items():
        if key not in wanted:
            row.ended_at = datetime.now(timezone.utc)
    db.flush()


def subscription_condition(db, stock_id: int, scope: str):
    rows = db.scalars(select(MarketSubscription).where(MarketSubscription.stock_id == stock_id, MarketSubscription.scope == scope)).all()
    conditions = []
    for row in rows:
        start = stored_time(row.started_at).replace(tzinfo=None) + timedelta(minutes=1)
        condition = KlineIntraday.bar_time >= start
        if row.initial_trade_date is not None:
            condition = or_(condition, (KlineIntraday.bar_time >= datetime.combine(row.initial_trade_date, time(9, 31))) &
                            (KlineIntraday.bar_time <= datetime.combine(row.initial_trade_date, time(15))))
        if row.ended_at:
            condition &= KlineIntraday.bar_time <= stored_time(row.ended_at).replace(tzinfo=None)
        conditions.append(condition)
    return or_(*conditions) if conditions else KlineIntraday.stock_id == -1


def eligible_minute(end: datetime, now: datetime, intervals: list[MarketSubscription] | None = None) -> bool:
    end = local_time(end)
    start = end - timedelta(minutes=1)
    if end.date() != now.date() or end > now or end.second or end.microsecond:
        return False
    if not (time(9, 31) <= end.time() <= time(11, 30) or time(13, 1) <= end.time() <= time(15)):
        return False
    return intervals is None or any((row.initial_trade_date == end.date() or start >= stored_time(row.started_at)) and
                                    (row.ended_at is None or end <= stored_time(row.ended_at)) for row in intervals)


def collection_window(now: datetime) -> bool:
    return now.weekday() < 5 and (time(9, 30) <= now.time() < time(11, 31) or time(13) <= now.time() < time(15, 2))


def _is_trading_day(db, hub: MarketSourceHub, now: datetime) -> bool:
    row = db.get(TradingCalendar, now.date())
    if row:
        return row.is_open
    dates = hub.calendar()
    if not dates or not dates[0] <= now.date() <= dates[-1]:
        raise RuntimeError("交易日历未覆盖当前日期，暂停行情采集")
    opened = set(dates)
    day = now.date().replace(month=1, day=1)
    stop = min(dates[-1], now.date().replace(month=12, day=31))
    while day <= stop:
        if db.get(TradingCalendar, day) is None:
            db.add(TradingCalendar(trade_date=day, is_open=day in opened))
        day += timedelta(days=1)
    db.commit()
    return now.date() in opened


@contextmanager
def _exclusive_cycle():
    if not _cycle_lock.acquire(blocking=False):
        yield False
        return
    connection = None
    locked = False
    try:
        if engine.dialect.name == "postgresql":
            connection = engine.connect()
            locked = bool(connection.scalar(text("SELECT pg_try_advisory_lock(73192401)")))
            if not locked:
                yield False
                return
        yield True
    finally:
        if connection is not None:
            if locked:
                connection.execute(text("SELECT pg_advisory_unlock(73192401)"))
            connection.close()
        _cycle_lock.release()


def _state(db, name: str) -> CollectionState:
    row = db.get(CollectionState, name)
    if row is None:
        row = CollectionState(task=name)
        db.add(row)
    return row


def _store_minutes(db, stock_id: int, accepted: dict) -> None:
    for end, item in sorted(accepted.items()):
        key = (stock_id, 1, end.replace(tzinfo=None))
        row = db.get(KlineIntraday, key)
        if row is None:
            row = KlineIntraday(stock_id=stock_id, period_minutes=1, bar_time=key[2])
            db.add(row)
        for field in ("open", "high", "low", "close", "volume", "amount"):
            setattr(row, field, int(item[field]) if field == "volume" and item[field] is not None else item[field])
        row.source = item["source"]
        row.source_time = end.astimezone(timezone.utc)
        row.updated_at = datetime.now(timezone.utc)
        row.is_final = True
        row.adjustment = "none"


def _missing_index_minutes(db, stock_id: int, now: datetime) -> list[str]:
    cutoff = latest_market_time(now).replace(second=0, microsecond=0)
    if collection_window(now) and now.time() < time(15):
        cutoff -= timedelta(minutes=2)
    existing = set(db.scalars(select(KlineIntraday.bar_time).where(
        KlineIntraday.stock_id == stock_id, KlineIntraday.period_minutes == 1,
        KlineIntraday.bar_time >= datetime.combine(now.date(), time(9, 31)),
        KlineIntraday.bar_time <= cutoff.replace(tzinfo=None),
    )).all())
    missing = []
    for start, stop in ((time(9, 31), time(11, 30)), (time(13, 1), time(15))):
        minute = datetime.combine(now.date(), start)
        end = min(datetime.combine(now.date(), stop), cutoff.replace(tzinfo=None))
        while minute <= end:
            if minute not in existing:
                missing.append(minute.isoformat())
            minute += timedelta(minutes=1)
    return missing


def _collect_indices(db, hub: MarketSourceHub, now: datetime, today: bool = False) -> dict:
    codes = [item["code"] for item in MAIN_INDICES]
    if task_collection_enabled("watchlist"):
        codes += db.scalars(select(Stock.code).join(MarketSubscription).where(MarketSubscription.ended_at.is_(None), Stock.security_type == "stock").distinct()).all()
    failures = []
    try:
        quotes = hub.quotes(codes, now, allow_closed=True) if today else hub.quotes(codes, now)
    except Exception as exc:
        quotes = {}
        failures.append({"data": "quote", "error": str(exc)})
    count = 0
    for item in MAIN_INDICES:
        if not task_collection_enabled("indices"):
            break
        quote = quotes.get(item["code"])
        if quote is None:
            failures.append(item["code"])
            continue
        stock = db.scalar(select(Stock).where(Stock.code == item["code"]))
        row = db.get(KlineDaily, (stock.id, now.date()))
        if row is None:
            row = KlineDaily(stock_id=stock.id, trade_date=now.date())
            db.add(row)
        if row.source_time and stored_time(row.source_time) > quote["source_time"]:
            continue
        for field in ("open", "high", "low", "close", "volume", "amount"):
            setattr(row, field, int(quote[field]) if field == "volume" and quote[field] is not None else quote[field])
        row.source = quote["source"]
        row.source_time = quote["source_time"].astimezone(timezone.utc)
        row.updated_at = datetime.now(timezone.utc)
        row.is_final = quote["source_time"].time() >= time(15)
        row.adjustment = "none"
        previous = quote["previous_close"]
        row.change_pct = (quote["close"] / previous - 1) * 100 if previous else None
        _save_snapshot(db, stock.id, quote["source_time"], quote["close"], quote)
        count += 1
    if task_collection_enabled("watchlist"):
        for code in codes[5:]:
            quote = quotes.get(code)
            if quote:
                stock = db.scalar(select(Stock).where(Stock.code == code))
                if quote.get("name"):
                    stock.name = quote["name"]
                _save_snapshot(db, stock.id, quote["source_time"], quote["close"], quote)
    db.commit()
    minute_count = 0
    latest = {}
    missing_minutes = {}
    for item in MAIN_INDICES:
        if not task_collection_enabled("indices"):
            break
        stock = db.scalar(select(Stock).where(Stock.code == item["code"]))
        try:
            last = db.scalar(select(KlineIntraday.bar_time).where(KlineIntraday.stock_id == stock.id, KlineIntraday.period_minutes == 1).order_by(KlineIntraday.bar_time.desc()).limit(1))
            since = datetime.combine(now.date(), time(9, 30), CHINA)
            if last and last.date() == now.date():
                since = max(since, local_time(last) - timedelta(minutes=2))
            if latest_market_time(now) < datetime.combine(now.date(), time(9, 31), CHINA):
                continue
            rows = hub.minutes(stock.code, max(5, math_ceil_minutes(latest_market_time(now) - since) + 2))
            if not task_collection_enabled("indices"):
                break
            accepted = {row["bar_time"]: row for row in rows if eligible_minute(row["bar_time"], now)}
            if not accepted:
                raise RuntimeError("暂无当日完整指数分钟 K")
            _store_minutes(db, stock.id, accepted)
            db.commit()
            minute_count += len(accepted)
            latest[stock.code] = max(accepted).isoformat()
            if (latest_market_time(now) - max(accepted)).total_seconds() > 180:
                failures.append({"code": stock.code, "data": "1m", "error": "指数分钟数据延迟超过三分钟"})
            missing = _missing_index_minutes(db, stock.id, now)
            if missing:
                missing_minutes[stock.code] = missing
                failures.append({"code": stock.code, "data": "1m", "error": f"分钟源未返回 {len(missing)} 个分钟区间", "missing": missing})
        except Exception as exc:
            db.rollback()
            failures.append({"code": stock.code, "data": "1m", "error": str(exc)})
    publish_event("kline.updated", {"codes": [index["code"] for index in MAIN_INDICES if index["code"] in quotes]})
    publish_event("intraday.updated", {"period_minutes": 1, "codes": list(latest)})
    publish_event("market.updated", {"scope": "all"})
    return {"saved": count + minute_count, "daily_saved": count, "minute_saved": minute_count,
            "failed_codes": failures, "source": sorted({q["source"] for q in quotes.values()} | ({"sina"} if minute_count else set())),
            "latest_bars": latest, "missing_minutes": missing_minutes}


def _save_snapshot(db, stock_id, stamp, close, quote=None):
    key = f"minute-market:{stock_id}:{stamp.isoformat()}"
    if db.scalar(select(MarketSnapshot.id).where(MarketSnapshot.idempotency_key == key)):
        return
    fields = {key: quote[key] for key in ("open", "high", "low", "volume", "amount")} if quote else {}
    if fields.get("volume") is not None:
        fields["volume"] = int(fields["volume"])
    previous = quote["previous_close"] if quote else None
    db.add(MarketSnapshot(stock_id=stock_id, snapshot_time=stamp, trade_date=stamp.date(), source=quote["source"] if quote else "unknown",
                         source_time=stamp, price=close, idempotency_key=key,
                         change_pct=(close / previous - 1) * 100 if previous else None, **fields))


def _collect_watchlist(db, hub: MarketSourceHub, now: datetime, today: bool = False) -> dict:
    targets = db.scalars(select(Stock).join(MarketSubscription).where(MarketSubscription.ended_at.is_(None), Stock.security_type == "stock").distinct().order_by(Stock.code)).all()
    saved = 0
    failures = []
    latest = {}
    public_codes = set()
    paper_codes: dict[int, set[str]] = {}
    pending_names = [stock for stock in targets if "名称待确认" in stock.name]
    if pending_names and task_collection_enabled("watchlist"):
        try:
            codes = [stock.code for stock in pending_names]
            quotes = hub.quotes(codes, now, allow_closed=True) if today else hub.quotes(codes, now)
            for stock in pending_names:
                quote = quotes.get(stock.code)
                if quote and quote.get("name"):
                    stock.name = quote["name"]
            db.commit()
        except Exception:
            db.rollback()
    for stock in targets:
        if not task_collection_enabled("watchlist"):
            break
        intervals = db.scalars(select(MarketSubscription).where(MarketSubscription.stock_id == stock.id, MarketSubscription.ended_at.is_(None))).all()
        if not intervals:
            continue
        # 已初始化当天的收藏继续接下一根分钟，不再受首次收藏的完整分钟边界阻挡。
        first = min(stored_time(row.started_at) for row in intervals)
        initialized_today = any(row.initial_trade_date == now.date() for row in intervals)
        if not initialized_today and first.replace(second=0, microsecond=0) + timedelta(minutes=2 if first.second or first.microsecond else 1) > now:
            continue
        try:
            last = db.scalar(select(KlineIntraday.bar_time).where(KlineIntraday.stock_id == stock.id, KlineIntraday.period_minutes == 1).order_by(KlineIntraday.bar_time.desc()).limit(1))
            since = max(first, datetime.combine(now.date(), time(9, 30), CHINA))
            if last and last.date() == now.date():
                since = max(since, local_time(last) - timedelta(minutes=2))
            limit = max(5, math_ceil_minutes(now - since) + 2)
            rows = hub.minutes(stock.code, limit)
            if not task_collection_enabled("watchlist"):
                break
            # 网络返回后重新核对收藏，关闭/移出后不继续写在途结果。
            db.expire_all()
            sync_subscriptions(db)
            intervals = db.scalars(select(MarketSubscription).where(MarketSubscription.stock_id == stock.id)).all()
            accepted = {}
            for item in rows:
                end = item["bar_time"]
                if eligible_minute(end, now, intervals):
                    accepted[end] = item
            _store_minutes(db, stock.id, accepted)
            if accepted:
                end = max(accepted)
                _save_snapshot(db, stock.id, end, accepted[end]["close"])
                if (latest_market_time(now) - end).total_seconds() > 180:
                    failures.append({"code": stock.code, "error": "分钟数据延迟超过三分钟，可能停牌或渠道延迟"})
            else:
                failures.append({"code": stock.code, "error": "暂无符合订阅区间的当日完整分钟 K，可能停牌或数据延迟"})
            db.commit()
            if accepted:
                saved += len(accepted)
                latest[stock.code] = max(accepted).isoformat()
                for interval in intervals:
                    if interval.ended_at is not None or not any(eligible_minute(end, now, [interval]) for end in accepted):
                        continue
                    if interval.scope == "global":
                        public_codes.add(stock.code)
                    elif interval.scope.startswith("paper:"):
                        account_id = int(interval.scope.split(":", 1)[1])
                        paper_codes.setdefault(account_id, set()).add(stock.code)
        except Exception as exc:
            db.rollback()
            failures.append({"code": stock.code, "error": str(exc)})
    if public_codes:
        publish_event("intraday.updated", {"period_minutes": 1, "codes": sorted(public_codes)})
        publish_event("watchlist.updated", {"codes": sorted(public_codes)})
    for account_id, codes in paper_codes.items():
        publish_event("paper_watchlist.updated", {"action": "synced", "codes": sorted(codes)}, account_id=account_id)
    return {"saved": saved, "targets": len(targets), "failed_codes": failures, "latest_bars": latest}


def math_ceil_minutes(delta: timedelta) -> int:
    return max(0, int((delta.total_seconds() + 59) // 60))


def run_market_cycle(task: str | None = None, now: datetime | None = None, hub: MarketSourceHub | None = None, today: bool = False) -> dict:
    global _running
    now = local_time(now or datetime.now(timezone.utc))
    controls = collection_controls()
    if not controls["enabled"]:
        return {"status": "disabled"}
    if not collection_window(now) and not (today and now.weekday() < 5 and now.time() >= time(9, 30)):
        return {"status": "waiting_session"}
    with _exclusive_cycle() as acquired:
        if not acquired:
            return {"status": "already_running"}
        _running = True
        try:
            with SessionLocal() as db:
                ensure_indices(db)
                sync_subscriptions(db)
                db.commit()
                hub = hub or MarketSourceHub()
                names = [name for name in ("indices", "watchlist") if (task is None or task == name) and controls[name]]
                if not names:
                    return {"status": "disabled"}
                try:
                    if not _is_trading_day(db, hub, now):
                        return {"status": "waiting_session"}
                except Exception as exc:
                    for name in names:
                        state = _state(db, name)
                        state.status, state.error_message = "failed", str(exc)
                        state.finished_at = datetime.now(timezone.utc)
                    db.commit()
                    return {"status": "failed", "error": str(exc)}
                results = {}
                for name in names:
                    if not task_collection_enabled(name):
                        continue
                    state = _state(db, name)
                    state.status, state.started_at = "running", datetime.now(timezone.utc)
                    state.error_message = None
                    db.commit()
                    publish_event("collection.updated", {"task": name})
                    try:
                        collect = _collect_indices if name == "indices" else _collect_watchlist
                        result = collect(db, hub, now, today=True) if today else collect(db, hub, now)
                        status = "partial_failed" if result.get("failed_codes") else "success"
                        error = str(result["failed_codes"]) if result.get("failed_codes") else None
                    except Exception as exc:
                        db.rollback()
                        result, status, error = {}, "failed", str(exc)
                    state = _state(db, name)
                    state.status, state.summary, state.error_message = status, result, error
                    state.finished_at = datetime.now(timezone.utc)
                    if status == "success":
                        state.last_success_at = state.finished_at
                    record_collection_job(db, "minute_" + name, "market_hub", status, result, {"date": now.date().isoformat(), "period_minutes": 1, "manual_today": today}, error)
                    db.commit()
                    results[name] = {"status": status, "error": error, **result}
                publish_event("collection.updated", {})
                publish_event("jobs.updated", {})
                return {"status": "completed", "tasks": results}
        finally:
            _running = False


def collection_status(db) -> dict:
    controls = collection_controls()
    now = datetime.now(CHINA)
    calendar = db.get(TradingCalendar, now.date())
    active = db.scalars(select(MarketSubscription).where(MarketSubscription.ended_at.is_(None))).all()
    tasks = {}
    for name in TASKS:
        state = db.get(CollectionState, name)
        tasks[name] = {"enabled": controls[name], "status": state.status if state else "idle",
                       "started_at": state.started_at if state else None, "finished_at": state.finished_at if state else None,
                       "last_success_at": state.last_success_at if state else None, "error_message": state.error_message if state else None,
                       "summary": state.summary if state else None}
    initial = {name: sum(row.initial_status == name for row in active) for name in ("pending", "running", "failed", "success", "partial_failed")}
    initial["errors"] = [{"scope": "global" if row.scope == "global" else "paper", "error": row.initial_error}
                         for row in active if row.initial_error]
    tasks["watchlist"]["initialization"] = initial
    sources = {}
    for name, capabilities in CAPABILITIES.items():
        state = db.get(CollectionState, "source:" + name)
        sources[name] = {"enabled": controls[name], "capabilities": capabilities,
                         "status": state.status if state else "idle", "last_success_at": state.last_success_at if state else None,
                         "error_message": state.error_message if state else None, "summary": state.summary if state else None,
                         "min_interval_seconds": 5, "cooldown_seconds": 2700}
    news_running = controls["enabled"] and controls["news"] and tasks["news"]["status"] == "running"
    return {"controls": controls, "tasks": tasks, "sources": sources, "running": _running or news_running,
            "market_running": _running, "next_run_at": _next_run_at,
            "scheduler_running": _task is not None and not _task.done(),
            "session": "trading" if collection_window(now) and calendar and calendar.is_open else "waiting_session",
            "calendar_ready": calendar is not None, "interval_seconds": 60, "period_minutes": 1,
            "watch_stock_count": len({row.stock_id for row in active}), "indices": MAIN_INDICES}


def start_market_sync() -> None:
    global _task
    if _task is None or _task.done():
        _task = asyncio.create_task(_loop(), name="minute-market-sync")


async def stop_market_sync() -> None:
    global _task, _next_run_at
    if _task:
        _task.cancel()
        with suppress(asyncio.CancelledError):
            await _task
    _task, _next_run_at = None, None


async def _loop():
    global _next_run_at
    while True:
        try:
            await asyncio.to_thread(run_scheduled_cycle)
        except asyncio.CancelledError:
            raise
        except Exception:
            # 单轮故障不能使调度器退出，详细任务故障由采集状态记录。
            import logging
            logging.getLogger(__name__).exception("分钟采集调度失败")
        now = datetime.now(timezone.utc)
        next_run = now.replace(second=3, microsecond=0)
        if next_run <= now:
            next_run += timedelta(minutes=1)
        _next_run_at = next_run.isoformat()
        await asyncio.sleep((next_run - now).total_seconds())


def run_scheduled_cycle():
    from app.services.closing_snapshot_service import run_closing_snapshot
    from app.services.watch_daily_service import run_watch_daily_cycle
    from app.services.watch_initial_service import run_watch_initial_cycle
    run_watch_initial_cycle()
    run_market_cycle()
    run_closing_snapshot()
    run_watch_daily_cycle()
