"""交易日收盘后的全市场快照，每天自动尝试一次。"""
from __future__ import annotations

from datetime import datetime, time, timezone

from sqlalchemy import select

from app.database import SessionLocal
from app.models import CollectionState, MarketSnapshot, Stock
from app.services.collection_control import require_task_collection, task_collection_enabled, collection_controls
from app.services.event_bus import publish_event
from app.services.ingest_service import record_collection_job
from app.services.market_sources import CHINA, MarketSourceHub, local_time


CLOSING_SNAPSHOT_TIME = time(15, 35)


def run_closing_snapshot(now: datetime | None = None, hub: MarketSourceHub | None = None, retry: bool = False) -> dict:
    from app.services import minute_market_service as market

    now = local_time(now or datetime.now(timezone.utc))
    if not task_collection_enabled("closing_snapshot"):
        return {"status": "disabled"}
    if now.weekday() >= 5 or now.time() < CLOSING_SNAPSHOT_TIME:
        return {"status": "waiting_close"}
    with market._exclusive_cycle() as acquired:
        if not acquired:
            return {"status": "already_running"}
        market._running = True
        try:
            with SessionLocal() as db:
                day = now.date().isoformat()
                state = db.get(CollectionState, "closing_snapshot")
                previous = state.summary or {} if state else {}
                if previous.get("trade_date") == day and (not retry or state.status == "success"):
                    if state.status == "running":
                        state.status = "failed"
                        state.error_message = "上次收盘采集被中断，请手动重试"
                        state.finished_at = datetime.now(timezone.utc)
                        db.commit()
                    return {"status": "already_attempted", "result": state.status}
                hub = hub or MarketSourceHub()
                # 缓存日历缺失时也只尝试一次，避免每分钟反复请求失效渠道。
                state = state or CollectionState(task="closing_snapshot")
                state.status, state.started_at = "running", datetime.now(timezone.utc)
                state.finished_at, state.error_message = None, None
                summary = {"trade_date": day, "saved": 0, "received": 0, "rejected": [],
                           "source": "sina", "schedule_time": "15:35", "source_date_available": False}
                state.summary = dict(summary)
                db.add(state)
                db.commit()
                publish_event("collection.updated", {"task": "closing_snapshot"})
                try:
                    if not market._is_trading_day(db, hub, now):
                        status, error = "skipped", None
                        summary["reason"] = "非交易日"
                    else:
                        if not collection_controls()["sina"]:
                            raise RuntimeError("新浪渠道已关闭")
                        # 用带日期的当日指数报价确认渠道已更新到今天。
                        quotes = hub.quotes(["000001.SH"], now, allow_closed=True)
                        benchmark = quotes.get("000001.SH")
                        if not benchmark or local_time(benchmark["source_time"]).date() != now.date():
                            raise ValueError("缺少当日行情日期确认，停止收盘快照")
                        summary["market_date_confirmed"] = True
                        rows = []
                        for page in hub.full_market_pages():
                            require_task_collection("closing_snapshot")
                            if not collection_controls()["sina"]:
                                raise RuntimeError("新浪渠道已关闭")
                            rows.extend(page["rows"])
                            summary.update(expected=page["expected"], page=page["page"], pages=page["pages"], received=len(rows))
                            summary["rejected"].extend(page["rejected"])
                            state.summary = dict(summary)
                            db.commit()
                            publish_event("collection.updated", {"task": "closing_snapshot"})
                        if not rows or len(rows) + len(summary["rejected"]) != summary.get("expected"):
                            raise ValueError("全市场快照覆盖不完整")
                        require_task_collection("closing_snapshot")
                        if not collection_controls()["sina"]:
                            raise RuntimeError("新浪渠道已关闭，丢弃在途结果")
                        if datetime.now(CHINA).date() != now.date():
                            raise ValueError("采集已跨交易日期，丢弃本轮结果")
                        summary["saved"] = _store_snapshots(db, rows, now)
                        summary["no_trade"] = sum(bool(row.get("no_trade")) for row in rows)
                        summary["rejected_count"] = len(summary["rejected"])
                        clocks = sorted(row["source_clock"] for row in rows if row.get("source_clock"))
                        summary["source_clock_min"] = clocks[0] if clocks else None
                        summary["source_clock_max"] = clocks[-1] if clocks else None
                        status = "partial_failed" if summary["rejected"] else "success"
                        error = f"{len(summary['rejected'])}只股票数据无效，详见任务结果" if summary["rejected"] else None
                except Exception as exc:
                    db.rollback()
                    summary["saved"] = 0
                    status, error = "failed", str(exc)
                state = db.get(CollectionState, "closing_snapshot")
                state.status, state.summary, state.error_message = status, dict(summary), error
                state.finished_at = datetime.now(timezone.utc)
                if status == "success":
                    state.last_success_at = state.finished_at
                job = record_collection_job(db, "closing_snapshot", "sina", status, dict(summary), {"trade_date": day, "retry": retry}, error)
                job.started_at = state.started_at
                db.commit()
                publish_event("collection.updated", {"task": "closing_snapshot"})
                publish_event("jobs.updated", {})
                if summary["saved"]:
                    publish_event("market.updated", {"scope": "all", "trade_date": day})
                return {"status": status, "error": error, **summary}
        finally:
            market._running = False


def _store_snapshots(db, rows: list[dict], now: datetime) -> int:
    codes = [row["code"] for row in rows]
    if len(set(codes)) != len(codes):
        raise ValueError("全市场快照存在重复代码")
    stocks = {stock.code: stock for stock in db.scalars(select(Stock).where(Stock.code.in_(codes)))}
    for item in rows:
        stock = stocks.get(item["code"])
        if stock is None:
            stock = Stock(code=item["code"], name=item["name"], market=item["market"], security_type="stock")
            stocks[item["code"]] = stock
            db.add(stock)
        else:
            stock.name = item["name"]
    db.flush()
    prefix = f"closing:sina:{now.date().isoformat()}:"
    existing = {row.idempotency_key: row for row in db.scalars(select(MarketSnapshot).where(MarketSnapshot.idempotency_key.like(prefix + "%")))}
    fields = ("open", "high", "low", "volume", "amount", "change_pct", "change_amount", "amplitude", "turnover_rate", "pe", "pb", "total_mv", "circ_mv")
    for item in rows:
        key = prefix + item["code"]
        row = existing.get(key)
        if row is None:
            row = MarketSnapshot(stock_id=stocks[item["code"]].id, idempotency_key=key)
            db.add(row)
        row.snapshot_time = item["collected_at"]
        row.trade_date, row.source = now.date(), "sina"
        # 新浪列表没有日期字段；只保留原始时钟，source_time不虚构完整时间戳。
        row.source_time, row.source_clock = None, item.get("source_clock")
        row.price = item["close"]
        for field in fields:
            value = item.get(field)
            setattr(row, field, int(value) if field == "volume" and value is not None else value)
    db.flush()
    return len(rows)
