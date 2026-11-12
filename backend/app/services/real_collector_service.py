from __future__ import annotations

import importlib
import math
import re
import time
from datetime import date, datetime, time as wall_time, timedelta, timezone
from typing import Any, Callable, Iterable

import requests
from sqlalchemy import exists, select
from sqlalchemy.orm import Session

from app.analysis import calculate_indicators
from app.config import settings
from app.database import Base, engine, init_db
from app.models import KlineDaily, PaperWatchlist, Stock, Watchlist
from app.services.analysis_service import analyze_watchlist
from app.services.event_bus import publish_event
from app.services.ingest_service import ingest_intraday_kline_payload, ingest_kline_payload, ingest_market_payload, record_collection_job
from app.services.market_request_guard import install_akshare_request_guard, is_rate_limit_error
from app.services.collection_control import require_data_collection
from app.services.market_history_lock import exclusive_history_import


DEFAULT_WATCHLIST = [
    {"code": "300308.SZ", "name": "中际旭创", "market": "SZ", "security_type": "stock", "industry": "CPO/光模块"},
    {"code": "300502.SZ", "name": "新易盛", "market": "SZ", "security_type": "stock", "industry": "CPO/光模块"},
    {"code": "300394.SZ", "name": "天孚通信", "market": "SZ", "security_type": "stock", "industry": "CPO/光模块"},
    {"code": "601138.SH", "name": "工业富联", "market": "SH", "security_type": "stock", "industry": "AI算力"},
    {"code": "000977.SZ", "name": "浪潮信息", "market": "SZ", "security_type": "stock", "industry": "AI算力"},
]

MAIN_INDICES = [
    {"code": "000001.SH", "symbol": "000001", "name": "上证指数", "market": "INDEX", "security_type": "index", "industry": "指数"},
    {"code": "399001.SZ", "symbol": "399001", "name": "深证成指", "market": "INDEX", "security_type": "index", "industry": "指数"},
    {"code": "399006.SZ", "symbol": "399006", "name": "创业板指", "market": "INDEX", "security_type": "index", "industry": "指数"},
    {"code": "000300.SH", "symbol": "000300", "name": "沪深300", "market": "INDEX", "security_type": "index", "industry": "指数"},
    {"code": "000905.SH", "symbol": "000905", "name": "中证500", "market": "INDEX", "security_type": "index", "industry": "指数"},
]

INDEX_SPOT_GROUPS = ["沪深重要指数", "上证系列指数", "深证系列指数", "中证系列指数"]
EASTMONEY_QUOTE_URL = "https://push2.eastmoney.com/api/qt/ulist.np/get"
EASTMONEY_A_SPOT_URL = "https://push2.eastmoney.com/api/qt/clist/get"
EASTMONEY_A_SPOT_FIELDS = "f1,f2,f3,f4,f5,f6,f7,f8,f9,f10,f12,f13,f14,f15,f16,f17,f18,f20,f21,f23,f24,f25,f22,f11,f62,f128,f136,f115,f152"
EASTMONEY_A_SPOT_FS = "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23,m:0+t:81+s:2048"
SINA_QUOTE_URL = "https://hq.sinajs.cn/list="
EASTMONEY_INDEX_SECIDS = {
    "000001": "1.000001",
    "399001": "0.399001",
    "399006": "0.399006",
    "000300": "1.000300",
    "000905": "1.000905",
}
BACKOFF_SECONDS = [60, 120, 300]


class AkshareCollector:
    def __init__(
        self,
        ak_module: Any | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        request_interval_seconds: float | None = None,
        backoff_seconds: Iterable[float] | None = None,
        daily_source: str = "auto",
    ):
        require_data_collection()
        if daily_source not in {"auto", "tencent"}:
            raise ValueError(f"Unsupported daily source: {daily_source}")
        self.daily_source = daily_source
        self.ak = ak_module or importlib.import_module("akshare")
        self.sleep = sleep_fn
        self.request_interval_seconds = (
            settings.request_min_interval_seconds if request_interval_seconds is None else request_interval_seconds
        )
        self.backoff_seconds = list(BACKOFF_SECONDS if backoff_seconds is None else backoff_seconds)
        self.http_throttle = install_akshare_request_guard(max(3, self.request_interval_seconds)) if ak_module is None else None

    def bootstrap(self, db: Session, reset: bool = True) -> dict[str, Any]:
        if reset:
            Base.metadata.drop_all(bind=engine)
            Base.metadata.create_all(bind=engine)
            init_db()

        watch_summary = ensure_default_watchlist(db)
        market_summary = self.collect_market_snapshot(db)
        history_summary = self.collect_history(db)
        try:
            advice_rows = analyze_watchlist(db)
            advice_summary = {"analyzed": len(advice_rows)}
        except Exception as exc:  # strategy failure should not hide successful data sync
            record_collection_job(
                db,
                "analysis",
                "rule_engine",
                "failed",
                {"analyzed": 0},
                {"scope": "watchlist"},
                str(exc),
            )
            db.commit()
            advice_summary = {"analyzed": 0, "error": str(exc)}
        return {
            "market": market_summary,
            "watchlist": watch_summary,
            "history": history_summary,
            "advice": advice_summary,
        }

    def collect_market_snapshot(self, db: Session) -> dict[str, Any]:
        try:
            now = datetime.now(timezone.utc)
            stock_items: list[dict[str, Any]] = []
            failed_items: list[dict[str, Any]] = []
            try:
                stock_items = self._build_stock_spot_items(now, _watchlist_stock_targets(db))
            except Exception as exc:
                failed_items.append({"code": "A_SHARE", "name": "全市场股票", "error": str(exc)})
            try:
                index_items, index_failed_items = self._build_index_spot_items(now)
                failed_items.extend(index_failed_items)
            except Exception as exc:
                index_items = []
                failed_items.append({"code": "INDEX", "name": "主要指数", "error": str(exc)})
            if not stock_items and not index_items:
                raise RuntimeError("; ".join(item["error"] for item in failed_items) or "no market snapshot rows returned")
            payload = {
                "job_type": "market_snapshot",
                "source": "akshare",
                "fetched_at": now.isoformat(),
                "items": stock_items + index_items,
                "failed_items": failed_items,
            }
            return ingest_market_payload(db, payload)
        except Exception as exc:
            record_collection_job(db, "market_snapshot", "akshare", "failed", {"inserted_market": 0, "failed": 1}, {}, str(exc))
            db.commit()
            return {"inserted_market": 0, "inserted_watch": 0, "skipped": 0, "failed": 1, "error": str(exc)}

    def collect_history(self, db: Session, days: int = 365) -> dict[str, Any]:
        end = date.today()
        start = end - timedelta(days=days)
        items: list[dict[str, Any]] = []
        failed_items: list[dict[str, Any]] = []
        targets = _unique_targets([*_watchlist_stock_targets(db), *MAIN_INDICES])

        for idx, target in enumerate(targets):
            if idx:
                self.sleep(self.request_interval_seconds)
            try:
                rows = self._call_with_backoff(lambda t=target: self._history_rows_for_target(t, start, end), target["code"])
                items.extend(rows)
            except Exception as exc:
                failed_items.append({"code": target["code"], "name": target["name"], "error": str(exc)})

        if not items:
            record_collection_job(
                db,
                "daily_kline",
                "akshare",
                "failed",
                {"inserted": 0, "updated": 0, "failed": len(failed_items)},
                {"days": days, "targets": [item["code"] for item in targets]},
                "; ".join(item["error"] for item in failed_items[:3]),
            )
            db.commit()
            return {"inserted": 0, "updated": 0, "failed": len(failed_items), "failed_items": failed_items}

        payload = {
            "job_type": "daily_kline",
            "source": "akshare",
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "items": items,
            "failed_items": failed_items,
        }
        summary = ingest_kline_payload(db, payload)
        summary["failed_items"] = failed_items
        return summary

    def collect_stock_history(self, db: Session, code: str, days: int = 365) -> dict[str, Any]:
        normalized_code = normalize_a_code(code)
        stock = db.execute(select(Stock).where(Stock.code == normalized_code)).scalar_one_or_none()
        if stock is None:
            raise ValueError(f"stock {normalized_code} is not found")
        end = date.today()
        start = end - timedelta(days=days)
        target = _stock_target(stock)
        try:
            rows = self._call_with_backoff(lambda: self._history_rows_for_target(target, start, end), target["code"])
        except Exception as exc:
            record_collection_job(
                db,
                "daily_kline",
                "akshare",
                "failed",
                {"inserted": 0, "updated": 0, "failed": 1},
                {"code": target["code"], "days": days},
                str(exc),
            )
            db.commit()
            return {"inserted": 0, "updated": 0, "failed": 1, "failed_items": [{"code": target["code"], "name": target["name"], "error": str(exc)}]}

        payload = {
            "job_type": "daily_kline",
            "source": "akshare",
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "items": rows,
            "failed_items": [],
        }
        summary = ingest_kline_payload(db, payload)
        summary["code"] = target["code"]
        summary["days"] = days
        summary["failed_items"] = []
        return summary

    @exclusive_history_import
    def collect_full_market_history(
        self,
        db: Session,
        days: int = 365,
        batch_size: int = 30,
        limit: int | None = None,
    ) -> dict[str, Any]:
        end = date.today()
        start = end - timedelta(days=days)
        targets = self._full_market_stock_targets()
        if limit is not None:
            targets = targets[:limit]

        result: dict[str, Any] = {
            "total_targets": len(targets),
            "processed": 0,
            "inserted": 0,
            "updated": 0,
            "failed": 0,
            "failed_items": [],
        }
        batch: list[dict[str, Any]] = []
        batch_targets = 0
        consecutive_failures = 0

        def flush_batch() -> None:
            nonlocal batch, batch_targets
            if not batch:
                batch_targets = 0
                return
            summary = ingest_kline_payload(
                db,
                {
                    "job_type": "full_market_daily_kline",
                    "source": "akshare",
                    "fetched_at": datetime.now(timezone.utc).isoformat(),
                    "items": batch,
                    "failed_items": [],
                },
            )
            result["inserted"] += summary.get("inserted", 0)
            result["updated"] += summary.get("updated", 0)
            batch = []
            batch_targets = 0

        for idx, target in enumerate(targets):
            if idx:
                self.sleep(self.request_interval_seconds)
            try:
                rows = self._call_with_backoff(lambda t=target: self._history_rows_for_target(t, start, end, prefer_bulk_daily=True), target["code"])
                batch.extend(rows)
                batch_targets += 1
                consecutive_failures = 0
            except Exception as exc:
                result["failed_items"].append({"code": target["code"], "name": target["name"], "error": str(exc)})
                consecutive_failures += 1
                if is_rate_limit_error(exc) or consecutive_failures >= settings.fetch_failure_downgrade_threshold:
                    result["stop_reason"] = str(exc)
            result["processed"] += 1
            if batch_targets >= batch_size:
                flush_batch()
            if "stop_reason" in result:
                break

        flush_batch()
        result["failed"] = len(result["failed_items"])
        result["unprocessed"] = len(targets) - result["processed"]
        record_collection_job(
            db,
            "full_market_daily_kline",
            "akshare",
            "success" if result["failed"] == 0 else "partial_failed",
            {key: value for key, value in result.items() if key != "failed_items"},
            {"days": days, "batch_size": batch_size, "limit": limit, "total_targets": len(targets)},
            None if result["failed"] == 0 else f"{result['failed']} targets failed",
        )
        db.commit()
        return result

    @exclusive_history_import
    def collect_missing_daily_kline(
        self,
        db: Session,
        days: int = 365,
        batch_size: int = 30,
        limit: int | None = None,
    ) -> dict[str, Any]:
        end = date.today()
        start = end - timedelta(days=days)
        targets = self._missing_daily_kline_targets(db)
        if limit is not None:
            targets = targets[:limit]

        result: dict[str, Any] = {
            "total_targets": len(targets),
            "processed": 0,
            "inserted": 0,
            "updated": 0,
            "failed": 0,
            "failed_items": [],
        }
        batch: list[dict[str, Any]] = []
        batch_targets = 0
        consecutive_failures = 0

        def flush_batch() -> None:
            nonlocal batch, batch_targets
            if not batch:
                batch_targets = 0
                return
            summary = ingest_kline_payload(
                db,
                {
                    "job_type": "missing_daily_kline",
                    "source": "akshare",
                    "fetched_at": datetime.now(timezone.utc).isoformat(),
                    "items": batch,
                    "failed_items": [],
                },
            )
            result["inserted"] += summary.get("inserted", 0)
            result["updated"] += summary.get("updated", 0)
            batch = []
            batch_targets = 0

        for idx, target in enumerate(targets):
            if idx:
                self.sleep(self.request_interval_seconds)
            try:
                rows = self._call_with_backoff(lambda t=target: self._history_rows_for_target(t, start, end, prefer_bulk_daily=True), target["code"])
                if rows:
                    batch.extend(rows)
                    batch_targets += 1
                    consecutive_failures = 0
                else:
                    result["failed_items"].append({"code": target["code"], "name": target["name"], "error": "no daily kline rows returned"})
                result["processed"] += 1
            except Exception as exc:
                result["failed_items"].append({"code": target["code"], "name": target["name"], "error": str(exc)})
                result["processed"] += 1
                consecutive_failures += 1
                if is_rate_limit_error(exc) or consecutive_failures >= settings.fetch_failure_downgrade_threshold:
                    result["stop_reason"] = str(exc)
            if batch_targets >= batch_size:
                flush_batch()
            if "stop_reason" in result:
                break

        flush_batch()
        result["failed"] = len(result["failed_items"])
        result["unprocessed"] = len(targets) - result["processed"]
        record_collection_job(
            db,
            "missing_daily_kline",
            "akshare",
            "success" if result["failed"] == 0 else "partial_failed",
            {key: value for key, value in result.items() if key != "failed_items"},
            {"days": days, "batch_size": batch_size, "limit": limit, "total_targets": len(targets)},
            None if result["failed"] == 0 else f"{result['failed']} targets failed",
        )
        db.commit()
        publish_event("jobs.updated", {"job_type": "missing_daily_kline", "status": "success" if result["failed"] == 0 else "partial_failed"})
        return result

    def collect_intraday(self, db: Session, trading_days: int = 10, period_minutes: int = 5) -> dict[str, Any]:
        if period_minutes not in {1, 5, 15, 30, 60}:
            raise ValueError("period_minutes must be one of 1, 5, 15, 30, 60")
        targets = _watchlist_stock_targets(db)
        start_dt, end_dt = _intraday_window(trading_days)
        items: list[dict[str, Any]] = []
        failed_items: list[dict[str, Any]] = []

        for idx, target in enumerate(targets):
            if idx:
                self.sleep(self.request_interval_seconds)
            try:
                rows = self._call_with_backoff(
                    lambda t=target: self._intraday_rows_for_target(t, start_dt, end_dt, trading_days, period_minutes),
                    target["code"],
                )
                items.extend(rows)
            except Exception as exc:
                failed_items.append({"code": target["code"], "name": target["name"], "error": str(exc)})

        if not items:
            record_collection_job(
                db,
                "intraday_kline",
                "akshare",
                "failed",
                {"inserted": 0, "updated": 0, "failed": len(failed_items)},
                {"trading_days": trading_days, "period_minutes": period_minutes, "targets": [item["code"] for item in targets]},
                "; ".join(item["error"] for item in failed_items[:3]),
            )
            db.commit()
            return {"inserted": 0, "updated": 0, "failed": len(failed_items), "failed_items": failed_items}

        payload = {
            "job_type": "intraday_kline",
            "source": "akshare",
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "period_minutes": period_minutes,
            "items": items,
            "failed_items": failed_items,
        }
        summary = ingest_intraday_kline_payload(db, payload)
        summary["failed_items"] = failed_items
        return summary

    def collect_stock_intraday(self, db: Session, code: str, trading_days: int = 1, period_minutes: int = 1) -> dict[str, Any]:
        if period_minutes not in {1, 5, 15, 30, 60}:
            raise ValueError("period_minutes must be one of 1, 5, 15, 30, 60")
        normalized_code = normalize_a_code(code)
        stock = db.execute(select(Stock).where(Stock.code == normalized_code)).scalar_one_or_none()
        if stock is None:
            raise ValueError(f"stock {normalized_code} is not found")
        target = {
            "code": stock.code,
            "name": stock.name,
            "market": stock.market,
            "security_type": stock.security_type,
            "industry": stock.industry or "",
        }
        start_dt, end_dt = _intraday_window(trading_days)
        try:
            items = self._call_with_backoff(
                lambda: self._intraday_rows_for_target(target, start_dt, end_dt, trading_days, period_minutes),
                target["code"],
            )
        except Exception as exc:
            record_collection_job(
                db,
                "intraday_kline",
                "akshare",
                "failed",
                {"inserted": 0, "updated": 0, "failed": 1},
                {"code": target["code"], "trading_days": trading_days, "period_minutes": period_minutes},
                str(exc),
            )
            db.commit()
            return {"inserted": 0, "updated": 0, "failed": 1, "failed_items": [{"code": target["code"], "name": target["name"], "error": str(exc)}]}

        summary = ingest_intraday_kline_payload(
            db,
            {
                "job_type": "intraday_kline",
                "source": "akshare",
                "fetched_at": datetime.now(timezone.utc).isoformat(),
                "period_minutes": period_minutes,
                "items": items,
                "failed_items": [],
            },
        )
        summary["code"] = target["code"]
        summary["trading_days"] = trading_days
        summary["period_minutes"] = period_minutes
        return summary

    def collect_stock_snapshot(self, db: Session, code: str) -> dict[str, Any]:
        normalized_code = normalize_a_code(code)
        now = datetime.now(timezone.utc)
        items = [item for item in self._build_stock_spot_items(now, _watchlist_stock_targets(db)) if item["code"] == normalized_code]
        if not items:
            record_collection_job(
                db,
                "market_snapshot",
                "akshare",
                "failed",
                {"inserted_market": 0, "inserted_watch": 0, "skipped": 0, "failed": 1},
                {"code": normalized_code},
                f"stock {normalized_code} is not found in AKShare spot data",
            )
            db.commit()
            return {"inserted_market": 0, "inserted_watch": 0, "skipped": 0, "failed": 1, "code": normalized_code}
        payload = {
            "job_type": "market_snapshot",
            "source": "akshare",
            "fetched_at": now.isoformat(),
            "items": items,
            "failed_items": [],
        }
        summary = ingest_market_payload(db, payload)
        summary["code"] = normalized_code
        return summary

    def resolve_stock_target(self, query: str) -> dict[str, str] | None:
        keyword = query.strip()
        if not keyword:
            return None
        normalized_code = normalize_a_code(keyword)
        keyword_lower = keyword.lower()
        targets = self._full_market_stock_targets()
        for target in targets:
            if target["code"] == normalized_code or target["code"].split(".")[0] == keyword:
                return target
        for target in targets:
            if keyword_lower in target["name"].lower() or keyword_lower in str(target.get("industry") or "").lower():
                return target
        return None

    def _build_stock_spot_items(self, now: datetime, watch_targets: list[dict[str, str]] | None = None) -> list[dict[str, Any]]:
        source_rows: list[dict[str, Any]]
        try:
            source_rows = _records(self._stock_spot_frame())
        except Exception as exc:
            if is_rate_limit_error(exc):
                raise
            if not watch_targets:
                raise
            source_rows = self._sina_quote_rows_for_targets(watch_targets)
            if not source_rows:
                raise
        items: list[dict[str, Any]] = []
        watch_targets = DEFAULT_WATCHLIST if watch_targets is None else watch_targets
        watch_codes = {item["code"] for item in watch_targets}
        watch_meta = {item["code"]: item for item in watch_targets}
        for row in source_rows:
            raw_code = str(_value(row, "代码", "code") or "").strip()
            if not raw_code:
                continue
            code = normalize_a_code(raw_code)
            meta = watch_meta.get(code)
            items.append(
                {
                    "code": code,
                    "name": str(_value(row, "名称", "name") or (meta or {}).get("name") or code),
                    "market": infer_market_from_code(code),
                    "security_type": "stock",
                    "industry": (meta or {}).get("industry"),
                    "price": _float(row, "最新价"),
                    "change_pct": _float(row, "涨跌幅"),
                    "change_amount": _float(row, "涨跌额"),
                    "volume": _int(row, "成交量"),
                    "amount": _float(row, "成交额"),
                    "open": _float(row, "今开", "开盘"),
                    "high": _float(row, "最高"),
                    "low": _float(row, "最低"),
                    "amplitude": _float(row, "振幅"),
                    "turnover_rate": _float(row, "换手率"),
                    "volume_ratio": _float(row, "量比"),
                    "pe": _float(row, "市盈率-动态", "市盈率"),
                    "pb": _float(row, "市净率"),
                    "total_mv": _float(row, "总市值"),
                    "circ_mv": _float(row, "流通市值"),
                    "is_watch": code in watch_codes,
                    "idempotency_key": f"akshare:market:{code}:{now.isoformat(timespec='minutes')}",
                    "watch_idempotency_key": f"akshare:watch:{code}:{now.isoformat(timespec='minutes')}",
                }
            )
        return items

    def _stock_spot_frame(self) -> Any:
        errors: list[str] = []
        if hasattr(self.ak, "stock_zh_a_spot_em"):
            try:
                return self.ak.stock_zh_a_spot_em()
            except Exception as exc:
                if is_rate_limit_error(exc):
                    raise
                errors.append(f"stock_zh_a_spot_em: {exc}")
        try:
            return self._eastmoney_a_spot_rows()
        except Exception as exc:
            if is_rate_limit_error(exc):
                raise
            errors.append(f"eastmoney_a_spot: {exc}")
        if hasattr(self.ak, "stock_zh_a_spot"):
            try:
                return self.ak.stock_zh_a_spot()
            except Exception as exc:
                if is_rate_limit_error(exc):
                    raise
                errors.append(f"stock_zh_a_spot: {exc}")
        raise RuntimeError("; ".join(errors) or "AKShare stock spot interface is unavailable")

    def _build_index_spot_items(self, now: datetime) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        wanted = {item["symbol"]: item for item in MAIN_INDICES}
        found: dict[str, dict[str, Any]] = {}
        errors: list[str] = []
        for idx, group in enumerate(INDEX_SPOT_GROUPS):
            if idx:
                self.sleep(min(self.request_interval_seconds, 1))
            try:
                df = self.ak.stock_zh_index_spot_em(symbol=group)
            except Exception as exc:
                if is_rate_limit_error(exc):
                    raise
                errors.append(f"stock_zh_index_spot_em({group}): {exc}")
                continue
            for row in _records(df):
                symbol = _index_symbol(_value(row, "代码", "code"))
                if symbol in wanted:
                    found[symbol] = row
        if len(found) < len(wanted) and hasattr(self.ak, "stock_zh_index_spot_sina"):
            try:
                df = self.ak.stock_zh_index_spot_sina()
                for row in _records(df):
                    symbol = _index_symbol(_value(row, "代码", "code"))
                    if symbol in wanted:
                        found[symbol] = row
            except Exception as exc:
                if is_rate_limit_error(exc):
                    raise
                errors.append(f"stock_zh_index_spot_sina: {exc}")
        if len(found) < len(wanted):
            try:
                for row in self._eastmoney_index_spot_rows():
                    symbol = _index_symbol(_value(row, "代码", "code"))
                    if symbol in wanted:
                        found[symbol] = row
            except Exception as exc:
                if is_rate_limit_error(exc):
                    raise
                errors.append(f"eastmoney_index_spot: {exc}")
        if len(found) < len(wanted):
            try:
                for row in self._sina_quote_rows_for_targets(MAIN_INDICES):
                    symbol = _index_symbol(_value(row, "代码", "code"))
                    if symbol in wanted:
                        found[symbol] = row
            except Exception as exc:
                if is_rate_limit_error(exc):
                    raise
                errors.append(f"sina_index_spot: {exc}")

        items: list[dict[str, Any]] = []
        failed_items: list[dict[str, Any]] = []
        for symbol, meta in wanted.items():
            row = found.get(symbol)
            if row is None:
                failed_items.append(
                    {
                        "code": meta["code"],
                        "name": meta["name"],
                        "error": "; ".join(errors[-2:]) or "index spot row not found",
                    }
                )
                continue
            items.append(
                {
                    **meta,
                    "price": _float(row, "最新价", "最新"),
                    "change_pct": _float(row, "涨跌幅"),
                    "change_amount": _float(row, "涨跌额"),
                    "volume": _int(row, "成交量"),
                    "amount": _float(row, "成交额"),
                    "open": _float(row, "今开", "开盘"),
                    "high": _float(row, "最高"),
                    "low": _float(row, "最低"),
                    "amplitude": _float(row, "振幅"),
                    "volume_ratio": _float(row, "量比"),
                    "idempotency_key": f"akshare:market:{meta['code']}:{now.isoformat(timespec='minutes')}",
                }
            )
        return items, failed_items

    def _eastmoney_index_spot_rows(self) -> list[dict[str, Any]]:
        symbols = [item["symbol"] for item in MAIN_INDICES]
        data = self._eastmoney_get(
            EASTMONEY_QUOTE_URL,
            params={
                "fltt": "2",
                "invt": "2",
                "fields": "f12,f14,f2,f3,f4,f5,f6,f7,f10,f15,f16,f17",
                "secids": ",".join(EASTMONEY_INDEX_SECIDS[symbol] for symbol in symbols),
            },
        )
        rows = []
        for item in ((data.get("data") or {}).get("diff") or []):
            code = str(item.get("f12") or "").strip()
            if not code:
                continue
            rows.append(
                {
                    "代码": code,
                    "名称": item.get("f14"),
                    "最新价": item.get("f2"),
                    "涨跌幅": item.get("f3"),
                    "涨跌额": item.get("f4"),
                    "成交量": item.get("f5"),
                    "成交额": item.get("f6"),
                    "振幅": item.get("f7"),
                    "量比": item.get("f10"),
                    "最高": item.get("f15"),
                    "最低": item.get("f16"),
                    "今开": item.get("f17"),
                }
            )
        if not rows:
            raise RuntimeError("empty Eastmoney index response")
        return rows

    def _eastmoney_a_spot_rows(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        page = 1
        page_size = 500
        total: int | None = None
        while total is None or len(rows) < total:
            data = self._eastmoney_get(
                EASTMONEY_A_SPOT_URL,
                params={
                    "pn": str(page),
                    "pz": str(page_size),
                    "po": "1",
                    "np": "1",
                    "ut": "bd1d9ddb04089700cf9c27f6f7426281",
                    "fltt": "2",
                    "invt": "2",
                    "fid": "f12",
                    "fs": EASTMONEY_A_SPOT_FS,
                    "fields": EASTMONEY_A_SPOT_FIELDS,
                },
            )
            payload = data.get("data") or {}
            total = int(payload.get("total") or 0)
            diff = payload.get("diff") or []
            if not diff:
                break
            for item in diff:
                code = str(item.get("f12") or "").strip()
                if not code:
                    continue
                rows.append(
                    {
                        "代码": code,
                        "名称": item.get("f14"),
                        "最新价": item.get("f2"),
                        "涨跌幅": item.get("f3"),
                        "涨跌额": item.get("f4"),
                        "成交量": item.get("f5"),
                        "成交额": item.get("f6"),
                        "振幅": item.get("f7"),
                        "换手率": item.get("f8"),
                        "市盈率-动态": item.get("f9"),
                        "量比": item.get("f10"),
                        "最高": item.get("f15"),
                        "最低": item.get("f16"),
                        "今开": item.get("f17"),
                        "总市值": item.get("f20"),
                        "流通市值": item.get("f21"),
                        "市净率": item.get("f23"),
                    }
                )
            page += 1
        if not rows:
            raise RuntimeError("empty Eastmoney A-share spot response")
        return rows

    def _eastmoney_get(self, url: str, params: dict[str, str]) -> dict[str, Any]:
        return self._public_quote_get(url, params=params).json()

    def _public_quote_get(self, url: str, **kwargs: Any) -> Any:
        with requests.Session() as session:
            session.trust_env = False
            kwargs.setdefault("headers", {"User-Agent": "Mozilla/5.0"})
            kwargs.setdefault("timeout", 15)
            response = self.http_throttle.call(session.get, url, **kwargs) if self.http_throttle else session.get(url, **kwargs)
            response.raise_for_status()
            return response

    def _sina_quote_rows_for_targets(self, targets: list[dict[str, str]]) -> list[dict[str, Any]]:
        symbols = [_sina_symbol(target["code"]) for target in targets]
        symbols = [symbol for symbol in symbols if symbol]
        if not symbols:
            return []
        response = self._public_quote_get(
            f"{SINA_QUOTE_URL}{','.join(symbols)}",
            headers={"User-Agent": "Mozilla/5.0", "Referer": "https://finance.sina.com.cn"},
            timeout=15,
        )
        text = response.content.decode("gb18030", errors="replace")
        rows: list[dict[str, Any]] = []
        for match in re.finditer(r'var hq_str_(?P<symbol>[a-z]{2}\d{6})="(?P<body>[^"]*)";', text):
            values = match.group("body").split(",")
            if len(values) < 32 or not values[0]:
                continue
            price = _to_float(values[3])
            prev_close = _to_float(values[2])
            change_amount = price - prev_close if price is not None and prev_close not in (None, 0) else None
            change_pct = (change_amount / prev_close * 100) if change_amount is not None and prev_close else None
            rows.append(
                {
                    "代码": _code_from_sina_symbol(match.group("symbol")),
                    "名称": values[0],
                    "最新价": price,
                    "涨跌幅": change_pct,
                    "涨跌额": change_amount,
                    "成交量": _to_float(values[8]),
                    "成交额": _to_float(values[9]),
                    "今开": _to_float(values[1]),
                    "最高": _to_float(values[4]),
                    "最低": _to_float(values[5]),
                }
            )
        return rows

    def _full_market_stock_targets(self) -> list[dict[str, str]]:
        exchange_targets = self._exchange_stock_info_targets()
        if exchange_targets:
            return exchange_targets
        return self._spot_stock_targets()

    def _missing_daily_kline_targets(self, db: Session) -> list[dict[str, str]]:
        existing_kline_codes = set(
            db.execute(select(Stock.code).join(KlineDaily, KlineDaily.stock_id == Stock.id).distinct()).scalars().all()
        )
        missing_by_code: dict[str, dict[str, str]] = {}
        for target in self._full_market_stock_targets():
            if target["code"] not in existing_kline_codes:
                missing_by_code[target["code"]] = target

        local_missing = db.execute(
            select(Stock)
            .where(
                Stock.security_type == "stock",
                Stock.is_active.is_(True),
                ~exists().where(KlineDaily.stock_id == Stock.id),
            )
            .order_by(Stock.code)
        ).scalars().all()
        for stock in local_missing:
            missing_by_code.setdefault(stock.code, _stock_target(stock))
        return list(missing_by_code.values())

    def _exchange_stock_info_targets(self) -> list[dict[str, str]]:
        sources = [
            ("stock_info_sh_name_code", {"symbol": "主板A股"}, "证券代码", "证券简称", "所属行业"),
            ("stock_info_sh_name_code", {"symbol": "科创板"}, "证券代码", "证券简称", "所属行业"),
            ("stock_info_sz_name_code", {}, "A股代码", "A股简称", "所属行业"),
            ("stock_info_bj_name_code", {}, "证券代码", "证券简称", "所属行业"),
        ]
        targets: list[dict[str, str]] = []
        seen: set[str] = set()
        errors: list[str] = []
        for function_name, kwargs, code_field, name_field, industry_field in sources:
            if not hasattr(self.ak, function_name):
                continue
            try:
                df = getattr(self.ak, function_name)(**kwargs)
                if df.empty:
                    raise RuntimeError("empty stock list")
            except Exception as exc:
                if is_rate_limit_error(exc):
                    raise
                errors.append(f"{function_name} {kwargs}: {exc}")
                continue
            valid_codes = 0
            for row in _records(df):
                raw_code = str(_value(row, code_field, "代码", "code") or "").strip()
                if not raw_code:
                    continue
                code = normalize_a_code(raw_code)
                if not _is_a_share_code(code):
                    continue
                valid_codes += 1
                if code in seen:
                    continue
                seen.add(code)
                targets.append(
                    {
                        "code": code,
                        "name": str(_value(row, name_field, "名称", "name") or code),
                        "market": infer_market_from_code(code),
                        "security_type": "stock",
                        "industry": str(_value(row, industry_field, "行业", "板块") or ""),
                    }
                )
            if not valid_codes:
                errors.append(f"{function_name} {kwargs}: no valid A-share codes")
        if errors:
            raise RuntimeError("股票名单不完整，停止全市场采集：" + "; ".join(errors))
        return targets

    def _spot_stock_targets(self) -> list[dict[str, str]]:
        df = self._stock_spot_frame()
        targets: list[dict[str, str]] = []
        seen: set[str] = set()
        for row in _records(df):
            raw_code = str(_value(row, "代码", "code") or "").strip()
            if not raw_code:
                continue
            code = normalize_a_code(raw_code)
            if not _is_a_share_code(code) or code in seen:
                continue
            seen.add(code)
            targets.append(
                {
                    "code": code,
                    "name": str(_value(row, "名称", "name") or code),
                    "market": infer_market_from_code(code),
                    "security_type": "stock",
                    "industry": str(_value(row, "行业", "所属行业", "板块") or ""),
                }
            )
        return targets

    def _history_rows_for_target(self, target: dict[str, str], start: date, end: date, prefer_bulk_daily: bool = False) -> list[dict[str, Any]]:
        start_text = start.strftime("%Y%m%d")
        end_text = end.strftime("%Y%m%d")
        symbol = target.get("symbol") or target["code"].split(".")[0]
        if target["security_type"] == "index":
            df = self._index_history_frame(target, start_text, end_text)
        else:
            df = self._stock_history_frame(target, symbol, start_text, end_text, prefer_bulk_daily=prefer_bulk_daily)

        rows: list[dict[str, Any]] = []
        for row in sorted(_records(df), key=lambda item: str(_value(item, "日期", "date"))):
            trade_date = _as_date(_value(row, "日期", "date"))
            if not trade_date:
                continue
            if trade_date < start or trade_date > end:
                continue
            rows.append(
                {
                    **target,
                    "trade_date": trade_date.isoformat(),
                    "open": _float(row, "开盘", "open"),
                    "high": _float(row, "最高", "high"),
                    "low": _float(row, "最低", "low"),
                    "close": _float(row, "收盘", "close"),
                    "volume": _int(row, "成交量", "volume"),
                    "amount": _float(row, "成交额", "成交金额", "amount"),
                    "amplitude": _float(row, "振幅", "amplitude"),
                    "change_pct": _float(row, "涨跌幅", "change_pct"),
                    "turnover_rate": _turnover_rate(row),
                }
            )
        if not rows:
            raise RuntimeError(f"{target['code']}: no daily kline rows returned in {start}..{end}")
        if len({row["trade_date"] for row in rows}) != len(rows):
            raise ValueError(f"{target['code']}: duplicate daily kline dates")
        for row in rows:
            if any(row[field] is None or not math.isfinite(row[field]) for field in ("open", "high", "low", "close")):
                raise ValueError(f"{target['code']}: invalid daily OHLC values on {row['trade_date']}")
            if row["high"] < max(row["open"], row["close"], row["low"]) or row["low"] > min(row["open"], row["close"]):
                raise ValueError(f"{target['code']}: inconsistent daily OHLC values on {row['trade_date']}")
        return rows

    def _stock_history_frame(self, target: dict[str, str], symbol: str, start_text: str, end_text: str, prefer_bulk_daily: bool = False) -> Any:
        errors: list[str] = []

        def try_stock_zh_a_hist() -> Any:
            if not hasattr(self.ak, "stock_zh_a_hist"):
                raise RuntimeError("stock_zh_a_hist is unavailable")
            return self.ak.stock_zh_a_hist(
                symbol=symbol,
                period="daily",
                start_date=start_text,
                end_date=end_text,
                adjust="qfq",
            )

        def try_stock_zh_a_daily() -> Any:
            if not hasattr(self.ak, "stock_zh_a_daily"):
                raise RuntimeError("stock_zh_a_daily is unavailable")
            market_symbol = _market_symbol(target["code"], symbol)
            return self.ak.stock_zh_a_daily(
                symbol=market_symbol,
                start_date=start_text,
                end_date=end_text,
                adjust="qfq",
            )

        def try_stock_zh_a_hist_tx() -> Any:
            if not hasattr(self.ak, "stock_zh_a_hist_tx"):
                raise RuntimeError("stock_zh_a_hist_tx is unavailable")
            market_symbol = _market_symbol(target["code"], symbol)
            return self.ak.stock_zh_a_hist_tx(
                symbol=market_symbol,
                start_date=start_text,
                end_date=end_text,
                adjust="qfq",
            )

        attempts = (
            (("stock_zh_a_hist", try_stock_zh_a_hist), ("stock_zh_a_hist_tx", try_stock_zh_a_hist_tx))
            if prefer_bulk_daily
            else (("stock_zh_a_hist", try_stock_zh_a_hist), ("stock_zh_a_daily", try_stock_zh_a_daily), ("stock_zh_a_hist_tx", try_stock_zh_a_hist_tx))
        )
        if self.daily_source == "tencent":
            attempts = (("stock_zh_a_hist_tx", try_stock_zh_a_hist_tx),)

        for label, attempt in attempts:
            if not hasattr(self.ak, label):
                continue
            try:
                frame = attempt()
                if frame is None or frame.empty:
                    errors.append(f"{label}: empty daily kline response")
                    continue
                if label != "stock_zh_a_hist" and "volume" in frame.columns:
                    frame = frame.copy()
                    frame["volume"] = frame["volume"] / 100
                return frame
            except Exception as exc:
                if self.daily_source == "tencent" or is_rate_limit_error(exc):
                    raise
                errors.append(f"{label}: {exc}")
        raise RuntimeError("; ".join(errors) or "AKShare stock history interface is unavailable")

    def _index_history_frame(self, target: dict[str, str], start_text: str, end_text: str) -> Any:
        symbol = target.get("symbol") or target["code"].split(".")[0]
        errors: list[str] = []
        if hasattr(self.ak, "index_zh_a_hist"):
            try:
                return self.ak.index_zh_a_hist(symbol=symbol, period="daily", start_date=start_text, end_date=end_text)
            except Exception as exc:
                if is_rate_limit_error(exc):
                    raise
                errors.append(f"index_zh_a_hist: {exc}")

        market_symbol = f"{'sh' if target['code'].endswith('.SH') else 'sz'}{symbol}"
        for function_name in ("stock_zh_index_daily", "stock_zh_index_daily_tx"):
            if not hasattr(self.ak, function_name):
                continue
            try:
                return getattr(self.ak, function_name)(symbol=market_symbol)
            except Exception as exc:
                if is_rate_limit_error(exc):
                    raise
                errors.append(f"{function_name}: {exc}")
        raise RuntimeError("; ".join(errors) or "AKShare index history interface is unavailable")

    def _intraday_rows_for_target(
        self,
        target: dict[str, str],
        start_dt: datetime,
        end_dt: datetime,
        trading_days: int,
        period_minutes: int,
    ) -> list[dict[str, Any]]:
        symbol = target["code"].split(".")[0]
        df = self._intraday_frame(symbol, start_dt, end_dt, period_minutes)
        raw_rows: list[tuple[datetime, dict[str, Any]]] = []
        for row in _records(df):
            bar_time = _as_datetime(_value(row, "时间", "day", "time", "datetime"))
            if bar_time is None:
                continue
            if bar_time < start_dt or bar_time > end_dt:
                continue
            raw_rows.append((bar_time, row))
        raw_rows.sort(key=lambda item: item[0])
        keep_dates = set(sorted({bar_time.date() for bar_time, _ in raw_rows})[-trading_days:])
        rows = [
            {
                **target,
                "bar_time": bar_time.isoformat(timespec="seconds"),
                "period_minutes": period_minutes,
                "open": _float(row, "开盘", "open"),
                "high": _float(row, "最高", "high"),
                "low": _float(row, "最低", "low"),
                "close": _float(row, "收盘", "close"),
                "volume": _int(row, "成交量", "volume"),
                "amount": _float(row, "成交额", "amount"),
                "amplitude": _float(row, "振幅", "amplitude"),
                "change_pct": _float(row, "涨跌幅", "change_pct"),
                "change_amount": _float(row, "涨跌额", "change_amount"),
                "turnover_rate": _turnover_rate(row),
            }
            for bar_time, row in raw_rows
            if bar_time.date() in keep_dates
        ]
        if not rows:
            raise RuntimeError("no intraday rows returned")
        return rows

    def _intraday_frame(self, symbol: str, start_dt: datetime, end_dt: datetime, period_minutes: int) -> Any:
        errors: list[str] = []
        if hasattr(self.ak, "stock_zh_a_hist_min_em"):
            try:
                return self.ak.stock_zh_a_hist_min_em(
                    symbol=symbol,
                    start_date=start_dt.strftime("%Y-%m-%d %H:%M:%S"),
                    end_date=end_dt.strftime("%Y-%m-%d %H:%M:%S"),
                    period=str(period_minutes),
                    adjust="",
                )
            except Exception as exc:
                if is_rate_limit_error(exc):
                    raise
                errors.append(f"stock_zh_a_hist_min_em: {exc}")
        if hasattr(self.ak, "stock_zh_a_minute"):
            market_symbol = f"{'sh' if symbol.startswith(('600', '601', '603', '605', '688', '689')) else 'sz'}{symbol}"
            try:
                return self.ak.stock_zh_a_minute(symbol=market_symbol, period=str(period_minutes), adjust="")
            except Exception as exc:
                if is_rate_limit_error(exc):
                    raise
                errors.append(f"stock_zh_a_minute: {exc}")
        raise RuntimeError("; ".join(errors) or "AKShare intraday interface is unavailable")

    def _call_with_backoff(self, func: Callable[[], list[dict[str, Any]]], label: str) -> list[dict[str, Any]]:
        last_error: Exception | None = None
        for attempt in range(len(self.backoff_seconds) + 1):
            try:
                return func()
            except Exception as exc:
                last_error = exc
                if is_rate_limit_error(exc):
                    raise
                if attempt < len(self.backoff_seconds):
                    self.sleep(self.backoff_seconds[attempt])
        raise RuntimeError(f"{label} failed after retries: {last_error}") from last_error


def ensure_default_watchlist(db: Session) -> dict[str, Any]:
    inserted = 0
    for order, item in enumerate(DEFAULT_WATCHLIST, start=1):
        stock = db.execute(select(Stock).where(Stock.code == item["code"])).scalar_one_or_none()
        if stock is None:
            stock = Stock(**item)
            db.add(stock)
            db.flush()
        else:
            stock.name = item["name"]
            stock.market = item["market"]
            stock.security_type = item["security_type"]
            stock.industry = item["industry"]
        existing = db.execute(select(Watchlist).where(Watchlist.stock_id == stock.id)).scalar_one_or_none()
        if existing is None:
            db.add(Watchlist(stock_id=stock.id, display_order=order, alert_threshold_pct=3.0))
            inserted += 1
        else:
            existing.display_order = order
    db.commit()
    return {"default_watchlist_size": len(DEFAULT_WATCHLIST), "inserted": inserted}


def _stock_target(stock: Stock) -> dict[str, str]:
    return {
        "code": stock.code,
        "name": stock.name,
        "market": stock.market,
        "security_type": stock.security_type,
        "industry": stock.industry or "",
    }


def _global_watchlist_stock_targets(db: Session) -> list[dict[str, str]]:
    rows = db.execute(select(Watchlist).join(Stock).order_by(Watchlist.display_order, Stock.code)).scalars().all()
    return [_stock_target(item.stock) for item in rows]


def _paper_watchlist_stock_targets(db: Session) -> list[dict[str, str]]:
    rows = (
        db.execute(
            select(PaperWatchlist)
            .join(Stock, PaperWatchlist.stock_id == Stock.id)
            .order_by(Stock.code, PaperWatchlist.account_id, PaperWatchlist.display_order)
        )
        .scalars()
        .all()
    )
    return [_stock_target(item.stock) for item in rows]


def _watchlist_stock_targets(db: Session) -> list[dict[str, str]]:
    return _unique_targets([*_global_watchlist_stock_targets(db), *_paper_watchlist_stock_targets(db)])


def _unique_targets(targets: list[dict[str, str]]) -> list[dict[str, str]]:
    seen: set[str] = set()
    result: list[dict[str, str]] = []
    for target in targets:
        code = target["code"]
        if code in seen:
            continue
        seen.add(code)
        result.append(target)
    return result


def build_indicator_preview(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    return calculate_indicators(list(rows))


def normalize_a_code(raw_code: str) -> str:
    code = raw_code.strip().upper().split(".")[0]
    if len(code) >= 8 and code[:2] in {"SH", "SZ", "BJ"} and code[2:].isdigit():
        return f"{code[2:]}.{code[:2]}"
    if code.startswith(("600", "601", "603", "605", "688", "689", "900")):
        return f"{code}.SH"
    if code.startswith(("000", "001", "002", "003", "300", "301", "200")):
        return f"{code}.SZ"
    if code.startswith(("430", "8", "4", "920")):
        return f"{code}.BJ"
    return raw_code.strip().upper()


def infer_market_from_code(code: str) -> str:
    if code.endswith(".SH"):
        return "SH"
    if code.endswith(".SZ"):
        return "SZ"
    if code.endswith(".BJ"):
        return "BJ"
    return "UNKNOWN"


def _is_a_share_code(code: str) -> bool:
    if code.endswith(".SH"):
        return code.startswith(("600", "601", "603", "605", "688", "689"))
    if code.endswith(".SZ"):
        return code.startswith(("000", "001", "002", "003", "300", "301"))
    if code.endswith(".BJ"):
        return code.startswith(("430", "8", "4", "920"))
    return False


def _market_symbol(code: str, symbol: str) -> str:
    if code.endswith(".SH"):
        return f"sh{symbol}"
    if code.endswith(".SZ"):
        return f"sz{symbol}"
    if code.endswith(".BJ"):
        return f"bj{symbol}"
    return symbol


def _sina_symbol(code: str) -> str | None:
    symbol = code.split(".")[0]
    if code.endswith(".SH"):
        return f"sh{symbol}"
    if code.endswith(".SZ"):
        return f"sz{symbol}"
    if code.endswith(".BJ"):
        return f"bj{symbol}"
    return None


def _code_from_sina_symbol(symbol: str) -> str:
    prefix = symbol[:2].lower()
    code = symbol[2:].upper()
    if prefix == "sh":
        return f"{code}.SH"
    if prefix == "sz":
        return f"{code}.SZ"
    if prefix == "bj":
        return f"{code}.BJ"
    return code


def _records(df: Any) -> list[dict[str, Any]]:
    if df is None:
        return []
    if hasattr(df, "to_dict"):
        return list(df.to_dict("records"))
    return list(df)


def _value(row: dict[str, Any], *names: str) -> Any:
    for name in names:
        if name in row:
            value = row[name]
            if value is not None and not (isinstance(value, float) and math.isnan(value)):
                return value
    return None


def _index_symbol(raw_code: Any) -> str:
    raw = str(raw_code or "").strip().lower()
    if len(raw) >= 8 and raw[:2] in {"sh", "sz", "bj"}:
        return raw[2:8]
    return raw.split(".")[0]


def _as_date(value: Any) -> date | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value)[:10]
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _as_datetime(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    text = str(value).replace("T", " ")[:19]
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(str(value)).replace(tzinfo=None)
    except ValueError:
        return None


def _float(row: dict[str, Any], *names: str) -> float | None:
    value = _value(row, *names)
    return _to_float(value)


def _to_float(value: Any) -> float | None:
    if value in (None, "", "-"):
        return None
    try:
        number = float(str(value).replace(",", ""))
    except ValueError:
        return None
    if math.isnan(number):
        return None
    return number


def _int(row: dict[str, Any], *names: str) -> int | None:
    value = _float(row, *names)
    return None if value is None else int(value)


def _turnover_rate(row: dict[str, Any]) -> float | None:
    value = _float(row, "换手率", "turnover_rate")
    if value is not None:
        return value
    value = _float(row, "turnover")
    if value is not None:
        return value * 100
    return value


def _intraday_window(trading_days: int) -> tuple[datetime, datetime]:
    calendar_days = max(trading_days * 3, 20)
    now = datetime.now().replace(tzinfo=None)
    market_close = datetime.combine(date.today(), wall_time(15, 0))
    end_dt = min(now, market_close)
    start_dt = datetime.combine(date.today() - timedelta(days=calendar_days), wall_time(9, 30))
    return start_dt, end_dt
