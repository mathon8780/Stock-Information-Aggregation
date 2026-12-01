from __future__ import annotations

import asyncio
import json
import re
from datetime import date, datetime, time, timezone
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, FiniteFloat, StrictBool
from sqlalchemy import and_, desc, func, or_, select
from sqlalchemy.orm import Session

from app.config import settings
from app.schemas import responses as out
from app.database import SessionLocal, get_db
from app.models import CollectionJob, KlineDaily, KlineIntraday, MarketSnapshot, News, Notification, PaperWatchlist, Stock, TradingAdvice, WatchSnapshot, Watchlist
from app.schemas import AddWatchRequest, NewsLlmConfigRequest, PaperAccountRequest, PaperAdminAccountUpdateRequest, PaperAdminLoginRequest, PaperCaptchaRequest, PaperLoginRequest, PaperOrderRequest, UpdateWatchRequest
from app.services.analysis_service import analyze_stock, analyze_watchlist
from app.services.event_bus import publish_event, subscribe, unsubscribe
from app.services.ingest_service import normalize_code, record_collection_job
from app.services.news_auto_sync_service import trigger_news_simplification
from app.services.news_llm_config_service import news_llm_config_dict, save_news_llm_config, validate_news_llm_config_status
from app.services.paper_trading_service import (
    CN_TZ,
    admin_get_account,
    admin_update_account_status,
    admin_from_token,
    account_from_token,
    account_dict,
    cancel_order,
    clear_all_accounts,
    create_account,
    create_account_captcha,
    list_accounts,
    list_cash_flows,
    list_orders,
    list_positions,
    list_trades,
    login_admin,
    login_account,
    paper_equity,
    paper_admin_overview,
    paper_quote,
    performance_by_stock,
    performance_calendar,
    performance_summary,
    place_order,
    portfolio_summary,
    record_risk_notification,
    reset_account,
    revoke_admin_session,
    revoke_session,
    run_matching,
)
from app.services.news_collector_service import NewsCollector
from app.services.real_collector_service import AkshareCollector, DEFAULT_WATCHLIST
from app.services.serializers import advice_dict, intraday_kline_dict, job_dict, kline_dict, news_dict, notification_dict, paper_watchlist_dict, snapshot_dict, stock_dict, watchlist_dict
from app.services.watch_stock_sync_service import enqueue_watch_stock_sync, run_watch_stock_sync_job
from app.services.collection_control import set_data_collection_enabled, set_collection_controls, task_collection_enabled
from app.services.minute_market_service import collection_status, run_market_cycle, sync_subscriptions, subscription_condition
from app.services.closing_snapshot_service import run_closing_snapshot
from app.services.watch_daily_service import run_watch_daily_cycle
from app.services.watch_initial_service import run_watch_initial_cycle
from app.services.news_auto_sync_service import start_news_auto_sync, stop_news_auto_sync
from app.services.startup_sync_service import stop_startup_sync


router = APIRouter(prefix="/api/v1")
bearer = HTTPBearer(auto_error=False)


def _paper_token(credentials: HTTPAuthorizationCredentials | None = Depends(bearer)) -> str:
    if credentials is None or not credentials.credentials.strip():
        raise HTTPException(status_code=401, detail="请先登录")
    return credentials.credentials.strip()


def _paper_account(token: str = Depends(_paper_token), db: Session = Depends(get_db)):
    return account_from_token(db, token)


def _paper_admin(token: str = Depends(_paper_token)):
    return admin_from_token(token)


class DataCollectionRequest(BaseModel):
    enabled: StrictBool


class CollectionControlsRequest(BaseModel):
    model_config = {"extra": "forbid"}
    indices: StrictBool | None = None
    watchlist: StrictBool | None = None
    closing_snapshot: StrictBool | None = None
    news: StrictBool | None = None
    sina: StrictBool | None = None
    tencent: StrictBool | None = None


@router.get("/settings/collection", response_model=None, responses=out.contract(out.Collection))
def get_collection_status(db: Session = Depends(get_db)):
    return collection_status(db)


@router.put("/settings/collection", dependencies=[Depends(_paper_admin)], response_model=None, responses=out.contract(out.Collection, 401))
async def update_collection_controls(request: CollectionControlsRequest, db: Session = Depends(get_db)):
    changes = request.model_dump(exclude_none=True)
    set_collection_controls(changes)
    if task_collection_enabled("news"):
        start_news_auto_sync(run_immediately=False)
    else:
        await stop_news_auto_sync()
    publish_event("settings.updated", changes)
    return collection_status(db)


@router.post("/settings/collection/run", dependencies=[Depends(_paper_admin)], response_model=None, responses=out.contract(out.Status, 401, 409, 503))
def run_collection(background_tasks: BackgroundTasks, task: str = Query("all", pattern="^(all|indices|watchlist|closing_snapshot)$")):
    from app.services.collection_control import require_data_collection
    require_data_collection()
    tasks = ("indices", "watchlist") if task == "all" else (task,)
    if not any(task_collection_enabled(name) for name in tasks):
        raise HTTPException(status_code=409, detail="所选采集任务已关闭")
    if task == "closing_snapshot":
        from app.services.closing_snapshot_service import CLOSING_SNAPSHOT_TIME
        from app.services.market_sources import CHINA
        if datetime.now(CHINA).time() < CLOSING_SNAPSHOT_TIME:
            raise HTTPException(status_code=409, detail="全市场快照在交易日15:35后执行")
        background_tasks.add_task(run_closing_snapshot, retry=True)
    else:
        if task in {"all", "watchlist"}:
            background_tasks.add_task(run_watch_initial_cycle, retry=True)
            background_tasks.add_task(run_watch_daily_cycle, retry=True)
        background_tasks.add_task(run_market_cycle, None if task == "all" else task, today=True)
    return {"status": "scheduled"}


@router.put("/settings/data-collection", dependencies=[Depends(_paper_admin)], response_model=None, responses=out.contract(out.Enabled, 401))
async def update_data_collection(request: DataCollectionRequest) -> dict[str, bool]:
    set_data_collection_enabled(request.enabled)
    if request.enabled:
        start_news_auto_sync(run_immediately=False)
    else:
        await stop_startup_sync()
        await stop_news_auto_sync()
    publish_event("settings.updated", {"data_collection_enabled": request.enabled})
    return {"enabled": request.enabled}


def _queue_watch_sync(db: Session, background_tasks: BackgroundTasks, code: str, *, global_watch: bool = False):
    sync_subscriptions(db)
    if task_collection_enabled("watchlist"):
        background_tasks.add_task(run_watch_initial_cycle, code=code)
        if global_watch:
            background_tasks.add_task(run_watch_daily_cycle, code=code)
    return None


@router.get("/health", response_model=None, responses=out.contract(out.Health))
def health() -> dict[str, Any]:
    return {"status": "ok", "time": datetime.now(timezone.utc).isoformat(), "env": settings.app_env}


def _stream_identity(token: str) -> tuple[int | None, bool]:
    try:
        admin_from_token(token)
        return None, True
    except HTTPException:
        with SessionLocal() as db:
            return account_from_token(db, token).id, False


@router.get("/events", response_class=StreamingResponse, responses={**out.contract(out.Status, 401), 200: {
    "content": {"text/event-stream": {"schema": {"type": "string"}}},
}}, openapi_extra={"security": [{}, {"HTTPBearer": []}]})
def events(request: Request, credentials: HTTPAuthorizationCredentials | None = Depends(bearer)) -> StreamingResponse:
    token = _paper_token(credentials) if credentials is not None else None
    account_id, is_admin = _stream_identity(token) if token else (None, False)

    async def stream():
        subscriber = subscribe(account_id=account_id, is_admin=is_admin)
        try:
            yield _sse({"type": "connected", "payload": {}, "timestamp": datetime.now(timezone.utc).isoformat()})
            while not await request.is_disconnected():
                try:
                    event = await asyncio.wait_for(subscriber.queue.get(), timeout=25)
                except asyncio.TimeoutError:
                    event = None
                if token:
                    try:
                        if await asyncio.to_thread(_stream_identity, token) != (account_id, is_admin):
                            break
                    except HTTPException:
                        break
                yield _sse(event) if event is not None else ": keepalive\n\n"
        finally:
            unsubscribe(subscriber.id)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )


def _sse(event: dict[str, Any]) -> str:
    return f"data: {json.dumps(event, ensure_ascii=False)}\n\n"


@router.get("/settings", response_model=None, responses=out.contract(out.Settings))
def get_settings(db: Session = Depends(get_db)) -> dict[str, Any]:
    news_config = news_llm_config_dict(db)
    return {
        "app_env": settings.app_env,
        "data_collection_enabled": settings.data_collection_enabled,
        "collection": collection_status(db),
        "database": "sqlite" if settings.database_url.startswith("sqlite") else "postgresql",
        "auto_seed_demo_data": settings.auto_seed_demo_data,
        "market_data_primary": settings.market_data_primary,
        "default_watchlist": [],
        "collector_intervals": {"market_snapshot_seconds": settings.market_snapshot_interval_seconds, "watch_snapshot_seconds": settings.watch_snapshot_interval_seconds, "news_seconds": settings.news_interval_seconds, "news_auto_sync_seconds": settings.news_auto_sync_interval_seconds, "advice_seconds": settings.advice_interval_seconds},
        "risk_control": {"request_min_interval_seconds": settings.request_min_interval_seconds, "fetch_failure_downgrade_threshold": settings.fetch_failure_downgrade_threshold, "max_watchlist_size": settings.max_watchlist_size},
        "news": {
            "source": "newsnow",
            "llm_provider": news_config["provider"],
            "api_base_url": news_config["api_base_url"],
            "api_key_configured": news_config["api_key_configured"],
            "model": news_config["model"],
            "prompt_preset": news_config["prompt_preset"],
            "custom_prompt_configured": news_config["custom_prompt_configured"],
            "auto_sync_enabled": task_collection_enabled("news"),
            "auto_sync_interval_seconds": settings.news_auto_sync_interval_seconds,
            "llm_timeout_seconds": settings.news_llm_timeout_seconds,
            "llm_max_concurrency": settings.news_llm_max_concurrency,
        },
        "qqbot": {
            "target": settings.qqbot_target,
            "webhook_configured": bool(settings.qqbot_webhook_url),
            "price_alert": settings.qqbot_enable_price_alert,
            "strategy_alert": settings.qqbot_enable_strategy_alert,
            "news_digest": settings.qqbot_enable_news_digest,
            "daily_summary": settings.qqbot_enable_daily_summary,
            "job_failed_alert": settings.qqbot_enable_job_failed_alert,
            "batch_size": settings.qqbot_batch_size,
            "max_retry": settings.qqbot_max_retry,
        },
        "push_message": {"enabled": settings.push_message_enabled, "dir": settings.push_message_dir},
        "analysis_engine": settings.analysis_engine,
    }


@router.get("/news-llm-config", response_model=None, responses=out.contract(out.NewsLlmConfig))
def get_news_llm_config(db: Session = Depends(get_db)) -> dict[str, Any]:
    return news_llm_config_dict(db)


@router.put("/news-llm-config", dependencies=[Depends(_paper_admin)], response_model=None, responses=out.contract(out.NewsLlmConfig, 401))
def update_news_llm_config(request: NewsLlmConfigRequest, db: Session = Depends(get_db)) -> dict[str, Any]:
    save_news_llm_config(db, request.model_dump())
    config = news_llm_config_dict(db)
    publish_event("settings.updated", {"section": "news_llm_config"})
    if config["api_key_configured"]:
        config["simplification_triggered"] = trigger_news_simplification()
    return config


@router.post("/news-llm-config/validate", dependencies=[Depends(_paper_admin)], response_model=None, responses=out.contract(out.NewsLlmValidation, 401))
def validate_news_llm_config(db: Session = Depends(get_db)) -> dict[str, Any]:
    return validate_news_llm_config_status(db)


@router.post("/paper/accounts", response_model=None, responses=out.contract(out.Account, 400))
def create_paper_account(request: PaperAccountRequest, db: Session = Depends(get_db)) -> dict[str, Any]:
    return create_account(db, request.owner_name, request.password, request.phone, request.captcha_id, request.captcha_code)


@router.post("/paper/account-captchas", response_model=None, responses=out.contract(out.Captcha, 400))
def create_paper_account_captcha(request: PaperCaptchaRequest, db: Session = Depends(get_db)) -> dict[str, Any]:
    return create_account_captcha(db, request.phone)


@router.get("/paper/accounts", response_model=None, responses=out.contract(out.Page[out.AccountEntry]))
def list_paper_accounts(db: Session = Depends(get_db)) -> dict[str, Any]:
    return list_accounts(db)


@router.post("/paper/sessions", response_model=None, responses=out.contract(out.AccountSession, 401))
def create_paper_session(request: PaperLoginRequest, db: Session = Depends(get_db)) -> dict[str, Any]:
    return login_account(db, request.owner_name, request.password)


@router.delete("/paper/sessions/current", response_model=None, responses=out.contract(out.Status, 401))
def delete_paper_session(token: str = Depends(_paper_token), db: Session = Depends(get_db)) -> dict[str, str]:
    return revoke_session(db, token)


@router.post("/paper/admin/sessions", response_model=None, responses=out.contract(out.AdminSession, 401))
def create_paper_admin_session(request: PaperAdminLoginRequest) -> dict[str, Any]:
    return login_admin(request.username, request.password)


@router.delete("/paper/admin/sessions/current", response_model=None, responses=out.contract(out.Status, 401))
def delete_paper_admin_session(token: str = Depends(_paper_token)) -> dict[str, str]:
    return revoke_admin_session(token)


@router.get("/paper/admin/overview", response_model=None, responses=out.contract(out.AdminOverview, 401))
def get_paper_admin_overview(
    account_id: int | None = Query(None, ge=1),
    flow_type: str | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(100, ge=1, le=500),
    _admin=Depends(_paper_admin),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return paper_admin_overview(db, account_id=account_id, flow_type=flow_type, page=page, page_size=page_size)


@router.patch("/paper/admin/accounts/{account_id}", response_model=None, responses=out.contract(out.Account, 401, 404))
def update_paper_admin_account(
    account_id: int,
    request: PaperAdminAccountUpdateRequest,
    _admin=Depends(_paper_admin),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    account = admin_update_account_status(db, account_id, request.status)
    publish_event("paper_admin.account.updated", {"account_id": account_id, "status": request.status}, account_id=account_id)
    return account


@router.post("/paper/admin/accounts/{account_id}/reset", response_model=None, responses=out.contract(out.AccountSummary, 401, 404))
def reset_paper_admin_account(account_id: int, _admin=Depends(_paper_admin), db: Session = Depends(get_db)) -> dict[str, Any]:
    account = admin_get_account(db, account_id)
    summary = reset_account(db, account)
    publish_event("paper_account.reset", {"account_id": account_id, "source": "admin"}, account_id=account_id)
    return summary


@router.delete("/paper/admin/accounts", response_model=None, responses=out.contract(out.ClearedAccounts, 401))
def delete_all_paper_accounts(_admin=Depends(_paper_admin), db: Session = Depends(get_db)) -> dict[str, Any]:
    result = clear_all_accounts(db)
    publish_event("paper_accounts.cleared", result["deleted"])
    return result


@router.get("/paper/account", response_model=None, responses=out.contract(out.Account, 401))
def get_paper_account(account=Depends(_paper_account)) -> dict[str, Any]:
    return account_dict(account)


@router.get("/paper/summary", response_model=None, responses=out.contract(out.AccountSummary, 401))
def get_paper_summary(account=Depends(_paper_account), db: Session = Depends(get_db)) -> dict[str, Any]:
    return portfolio_summary(db, account)


@router.get("/paper/performance/summary", response_model=None, responses=out.contract(out.Performance, 401))
def get_paper_performance_summary(account=Depends(_paper_account), db: Session = Depends(get_db)) -> dict[str, Any]:
    return performance_summary(db, account)


@router.get("/paper/performance/by-stock", response_model=None, responses=out.contract(out.Page[out.StockPerformance], 401))
def get_paper_performance_by_stock(account=Depends(_paper_account), db: Session = Depends(get_db)) -> dict[str, Any]:
    return performance_by_stock(db, account)


@router.get("/paper/performance/calendar", response_model=None, responses=out.contract(out.Page[out.PerformanceDay], 401))
def get_paper_performance_calendar(limit: int = Query(30, ge=1, le=365), account=Depends(_paper_account), db: Session = Depends(get_db)) -> dict[str, Any]:
    return performance_calendar(db, account, limit)


@router.get("/paper/equity", response_model=None, responses=out.contract(out.Page[out.Equity], 401))
def get_paper_equity(account=Depends(_paper_account), db: Session = Depends(get_db)) -> dict[str, Any]:
    return paper_equity(db, account)


@router.get("/paper/quote", response_model=None, responses=out.contract(out.Quote, 400, 401, 404))
def get_paper_quote(code: str = Query(..., min_length=1), account=Depends(_paper_account), db: Session = Depends(get_db)) -> dict[str, Any]:
    return paper_quote(db, code)


@router.post("/paper/account/reset", response_model=None, responses=out.contract(out.AccountSummary, 401))
def reset_paper_account(account=Depends(_paper_account), db: Session = Depends(get_db)) -> dict[str, Any]:
    summary = reset_account(db, account)
    publish_event("paper_account.reset", {"account_id": account.id}, account_id=account.id)
    return summary


@router.get("/paper/positions", response_model=None, responses=out.contract(out.Page[out.Position], 401))
def get_paper_positions(account=Depends(_paper_account), db: Session = Depends(get_db)) -> dict[str, Any]:
    return list_positions(db, account)


@router.post("/paper/orders", response_model=None, responses=out.contract(out.Order, 400, 401, 404, 409))
def create_paper_order(request: PaperOrderRequest, account=Depends(_paper_account), db: Session = Depends(get_db)) -> dict[str, Any]:
    try:
        order = place_order(db, account, request.code, request.side, request.order_type, request.quantity, request.limit_price, request.trigger_price)
    except HTTPException as exc:
        db.rollback()
        record_risk_notification(db, account, request.code, request.side, request.order_type, request.quantity, str(exc.detail))
        raise
    publish_event("paper_trade.filled" if order["status"] == "filled" else "paper_order.updated",
                  {"order_id": order["id"], "code": order["code"], "status": order["status"]}, account_id=account.id)
    return order


@router.get("/paper/orders", response_model=None, responses=out.contract(out.Page[out.Order], 401))
def get_paper_orders(
    code: str | None = None,
    side: str | None = None,
    order_type: str | None = None,
    status: str | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    account=Depends(_paper_account),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return list_orders(db, account, code=code, side=side, order_type=order_type, status=status, page=page, page_size=page_size)


@router.post("/paper/orders/{order_id}/cancel", response_model=None, responses=out.contract(out.Order, 400, 401, 404))
def cancel_paper_order(order_id: int, account=Depends(_paper_account), db: Session = Depends(get_db)) -> dict[str, Any]:
    order = cancel_order(db, account, order_id)
    publish_event("paper_order.updated", {"order_id": order["id"], "code": order["code"], "status": order["status"]}, account_id=account.id)
    return order


@router.get("/paper/trades", response_model=None, responses=out.contract(out.Page[out.Trade], 401))
def get_paper_trades(account=Depends(_paper_account), db: Session = Depends(get_db)) -> dict[str, Any]:
    return list_trades(db, account)


@router.get("/paper/cash-flows", response_model=None, responses=out.contract(out.Page[out.CashFlow], 401))
def get_paper_cash_flows(
    flow_type: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    account=Depends(_paper_account),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    if date_from is not None and date_to is not None and date_from > date_to:
        raise HTTPException(status_code=422, detail="开始日期不能晚于结束日期")
    start_at = datetime.combine(date_from, time.min, tzinfo=CN_TZ).astimezone(timezone.utc) if date_from else None
    end_at = datetime.combine(date_to, time.max, tzinfo=CN_TZ).astimezone(timezone.utc) if date_to else None
    return list_cash_flows(db, account, flow_type=flow_type, date_from=start_at, date_to=end_at, page=page, page_size=page_size)


@router.post("/paper/match/run", response_model=None, responses=out.contract(out.Matching, 401))
def run_paper_matching(account=Depends(_paper_account), db: Session = Depends(get_db)) -> dict[str, Any]:
    result = run_matching(db, account)
    if result["filled"] or result["triggered"]:
        publish_event("paper_order.updated", {"account_id": account.id, **result}, account_id=account.id)
    return result


@router.get("/paper/watchlist", response_model=None, responses=out.contract(out.WatchPage[out.PaperWatch], 401))
def get_paper_watchlist(account=Depends(_paper_account), db: Session = Depends(get_db)) -> dict[str, Any]:
    rows = db.execute(
        select(PaperWatchlist)
        .join(Stock, PaperWatchlist.stock_id == Stock.id)
        .where(PaperWatchlist.account_id == account.id)
        .order_by(PaperWatchlist.display_order, Stock.code)
    ).scalars().all()
    items = []
    for row in rows:
        snapshot = _latest_snapshot(db, row.stock_id)
        advice = _latest_advice(db, row.stock_id)
        items.append(paper_watchlist_dict(row, snapshot_dict(snapshot, row.stock) if snapshot else None, advice_dict(advice, row.stock) if advice else None))
    return {"items": items, "total": len(items), "max_size": settings.max_watchlist_size}


@router.post("/paper/watchlist", response_model=None, responses=out.contract(out.PaperWatchResult, 400, 401))
def add_paper_watch(request: AddWatchRequest, background_tasks: BackgroundTasks, account=Depends(_paper_account), db: Session = Depends(get_db)) -> dict[str, Any]:
    current_count = db.execute(select(func.count()).select_from(PaperWatchlist).where(PaperWatchlist.account_id == account.id)).scalar_one()
    if current_count >= settings.max_watchlist_size:
        raise HTTPException(status_code=400, detail="模拟账户自选股已达上限")
    stock = _resolve_stock_for_watch(db, request.code)
    existing = db.execute(select(PaperWatchlist).where(PaperWatchlist.account_id == account.id, PaperWatchlist.stock_id == stock.id)).scalar_one_or_none()
    if existing is not None:
        snapshot = _latest_snapshot(db, existing.stock_id)
        advice = _latest_advice(db, existing.stock_id)
        job = _queue_watch_sync(db, background_tasks, stock.code)
        db.commit()
        return {
            "status": "exists",
            "item": paper_watchlist_dict(existing, snapshot_dict(snapshot, existing.stock) if snapshot else None, advice_dict(advice, existing.stock) if advice else None),
            "sync_status": "scheduled" if task_collection_enabled("watchlist") else "disabled",
            "sync_job_id": job.id if job else None,
        }
    row = PaperWatchlist(account_id=account.id, stock_id=stock.id, display_order=current_count + 1)
    db.add(row)
    job = _queue_watch_sync(db, background_tasks, stock.code)
    db.commit()
    db.refresh(row)
    publish_event("paper_watchlist.updated", {"account_id": account.id, "code": stock.code, "action": "created"}, account_id=account.id)
    snapshot = _latest_snapshot(db, row.stock_id)
    advice = _latest_advice(db, row.stock_id)
    return {
        "status": "created",
        "item": paper_watchlist_dict(row, snapshot_dict(snapshot, row.stock) if snapshot else None, advice_dict(advice, row.stock) if advice else None),
        "sync_status": "scheduled" if task_collection_enabled("watchlist") else "disabled",
        "sync_job_id": job.id if job else None,
    }


@router.delete("/paper/watchlist/{code}", response_model=None, responses=out.contract(out.Acknowledgement, 401, 404))
def delete_paper_watch(code: str, account=Depends(_paper_account), db: Session = Depends(get_db)) -> dict[str, Any]:
    stock = _get_stock_or_404(db, code)
    row = db.execute(select(PaperWatchlist).where(PaperWatchlist.account_id == account.id, PaperWatchlist.stock_id == stock.id)).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="模拟账户自选股不存在")
    db.delete(row)
    sync_subscriptions(db)
    db.commit()
    publish_event("paper_watchlist.updated", {"account_id": account.id, "code": stock.code, "action": "deleted"}, account_id=account.id)
    return {"status": "deleted", "code": stock.code}


@router.get("/stocks", response_model=None, responses=out.contract(out.Page[out.Stock]))
def list_stocks(q: str | None = None, security_type: str | None = None, db: Session = Depends(get_db)) -> dict[str, Any]:
    stmt = select(Stock).where(Stock.is_active.is_(True)).order_by(Stock.security_type, Stock.code)
    if q:
        like = f"%{q.strip()}%"
        stmt = stmt.where(or_(Stock.code.ilike(like), Stock.name.ilike(like), Stock.industry.ilike(like)))
    if security_type:
        stmt = stmt.where(Stock.security_type == security_type)
    rows = db.execute(stmt.limit(300)).scalars().all()
    return {"items": [stock_dict(row) for row in rows], "total": len(rows)}


@router.get("/stocks/{code}", response_model=None, responses=out.contract(out.StockDetails, 404))
def get_stock(code: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    stock = _get_stock_or_404(db, code)
    snapshot = _latest_snapshot(db, stock.id)
    advice = _latest_advice(db, stock.id)
    return {**stock_dict(stock), "latest_snapshot": snapshot_dict(snapshot, stock) if snapshot else None, "latest_advice": advice_dict(advice, stock) if advice else None, "is_watched": _watch_item(db, stock.id) is not None}


@router.get("/stocks/{code}/kline", response_model=None, responses=out.contract(out.StockPage[out.DailyCandle], 404))
def get_kline(code: str, limit: int = Query(90, ge=1, le=500), db: Session = Depends(get_db)) -> dict[str, Any]:
    stock = _get_stock_or_404(db, code)
    rows = list(reversed(db.execute(select(KlineDaily).where(KlineDaily.stock_id == stock.id).order_by(desc(KlineDaily.trade_date)).limit(limit)).scalars().all()))
    return {"stock": stock_dict(stock), "items": [kline_dict(row) for row in rows], "total": len(rows)}


@router.get("/stocks/{code}/intraday", response_model=None, responses=out.contract(out.MinutePage, 404))
def get_intraday_kline(code: str, period: int = Query(1, ge=1, le=1), days: int = Query(30, ge=1, le=30), db: Session = Depends(get_db)) -> dict[str, Any]:
    stock = _get_stock_or_404(db, code)
    rows_desc = db.execute(
        select(KlineIntraday)
        .where(KlineIntraday.stock_id == stock.id, KlineIntraday.period_minutes == period,
               True if stock.security_type == "index" else subscription_condition(db, stock.id, "global"))
        .order_by(desc(KlineIntraday.bar_time))
        .limit(_intraday_query_limit(days, period))
    ).scalars().all()
    keep_dates: list[Any] = []
    for row in rows_desc:
        trade_date = row.bar_time.date()
        if trade_date not in keep_dates:
            keep_dates.append(trade_date)
        if len(keep_dates) >= days:
            break
    keep = set(keep_dates)
    rows = [row for row in rows_desc if row.bar_time.date() in keep]
    rows.sort(key=lambda row: row.bar_time)
    return {"stock": stock_dict(stock), "period_minutes": period, "days": days, "items": [intraday_kline_dict(row) for row in rows], "total": len(rows)}


@router.get("/paper/stocks/{code}/intraday", response_model=None, responses=out.contract(out.StockPage[out.MinuteCandle], 401, 404))
def get_paper_intraday(code: str, account=Depends(_paper_account), db: Session = Depends(get_db)):
    stock = _get_stock_or_404(db, code)
    rows = list(reversed(db.scalars(select(KlineIntraday).where(
        KlineIntraday.stock_id == stock.id, KlineIntraday.period_minutes == 1,
        True if stock.security_type == "index" else subscription_condition(db, stock.id, f"paper:{account.id}"),
    ).order_by(KlineIntraday.bar_time.desc()).limit(7200)).all()))
    return {"stock": stock_dict(stock), "items": [intraday_kline_dict(row) for row in rows], "total": len(rows)}


@router.get("/stocks/{code}/snapshot", response_model=None, responses=out.contract(out.Snapshot, 404))
def get_stock_snapshot(code: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    stock = _get_stock_or_404(db, code)
    snapshot = _latest_snapshot(db, stock.id)
    if snapshot is None:
        raise HTTPException(status_code=404, detail="No snapshot found")
    return snapshot_dict(snapshot, stock)


@router.get("/stocks/{code}/snapshots", response_model=None, responses=out.contract(out.StockPage[out.Snapshot], 404))
def get_stock_snapshots(code: str, limit: int = Query(120, ge=1, le=1000), db: Session = Depends(get_db)) -> dict[str, Any]:
    stock = _get_stock_or_404(db, code)
    rows = list(reversed(db.execute(select(WatchSnapshot).where(WatchSnapshot.stock_id == stock.id).order_by(desc(WatchSnapshot.snapshot_time)).limit(limit)).scalars().all()))
    if not rows:
        market_rows = db.execute(select(MarketSnapshot).where(MarketSnapshot.stock_id == stock.id).order_by(desc(MarketSnapshot.snapshot_time)).limit(limit)).scalars().all()
        return {"stock": stock_dict(stock), "items": [snapshot_dict(row, stock) for row in reversed(market_rows)], "total": len(market_rows)}
    return {"stock": stock_dict(stock), "items": [snapshot_dict(row, stock) for row in rows], "total": len(rows)}


@router.get("/market/snapshot", response_model=None, responses=out.contract(out.Page[out.Snapshot]))
def market_snapshot(page: int = Query(1, ge=1), page_size: int = Query(50, ge=1, le=300), q: str | None = None, market: str | None = None, industry: str | None = None, change_min: FiniteFloat | None = None, change_max: FiniteFloat | None = None, sort_by: str = "change_pct", sort_order: str = Query("desc", pattern="(?i)^(asc|desc)$"), db: Session = Depends(get_db)) -> dict[str, Any]:
    if change_min is not None and change_max is not None and change_min > change_max:
        raise HTTPException(status_code=422, detail="最低涨跌幅不能大于最高涨跌幅")
    subq = select(MarketSnapshot.id, func.row_number().over(
        partition_by=MarketSnapshot.stock_id,
        order_by=(MarketSnapshot.snapshot_time.desc(), MarketSnapshot.id.desc()),
    ).label("recency")).subquery()
    stmt = (
        select(MarketSnapshot, Stock)
        .join(Stock, MarketSnapshot.stock_id == Stock.id)
        .join(subq, and_(MarketSnapshot.id == subq.c.id, subq.c.recency == 1))
    )
    if q:
        needle = q.lower().strip()
        like = f"%{needle}%"
        stmt = stmt.where(or_(Stock.code.ilike(like), Stock.name.ilike(like), Stock.industry.ilike(like)))
    if market:
        stmt = stmt.where(Stock.market == market)
    if industry:
        stmt = stmt.where(Stock.industry == industry)
    if change_min is not None:
        stmt = stmt.where(MarketSnapshot.change_pct >= change_min)
    if change_max is not None:
        stmt = stmt.where(MarketSnapshot.change_pct <= change_max)
    sort_column = _market_sort_column(sort_by)
    sort_expr = sort_column.asc() if sort_order.lower() == "asc" else sort_column.desc()
    stmt = stmt.order_by(sort_expr.nulls_last(), Stock.code)
    total = db.execute(select(func.count()).select_from(stmt.subquery())).scalar_one()
    rows = db.execute(stmt.offset((page - 1) * page_size).limit(page_size)).all()
    return {"items": [snapshot_dict(snapshot, stock) for snapshot, stock in rows], "total": total, "page": page, "page_size": page_size}


@router.get("/news", response_model=None, responses=out.contract(out.Page[out.News], 404))
def list_news(code: str | None = None, scope: str | None = None, sentiment: str | None = None, limit: int = Query(50, ge=1, le=300), db: Session = Depends(get_db)) -> dict[str, Any]:
    stmt = select(News, Stock).join(Stock, News.stock_id == Stock.id, isouter=True).order_by(desc(News.published_at), desc(News.id))
    if code:
        stmt = stmt.where(News.stock_id == _get_stock_or_404(db, code).id)
    if scope:
        stmt = stmt.where(News.scope == scope)
    if sentiment:
        stmt = stmt.where(News.sentiment == sentiment)
    rows = db.execute(stmt.limit(limit)).all()
    return {"items": [news_dict(news, stock) for news, stock in rows], "total": len(rows)}


@router.post("/news/simplify-pending", dependencies=[Depends(_paper_admin)], response_model=None, responses=out.contract(out.NewsSimplification, 401, 503))
def simplify_pending_news(limit: int = Query(30, ge=1, le=100), db: Session = Depends(get_db)) -> dict[str, Any]:
    return NewsCollector().simplify_pending(db, limit=limit)


@router.get("/news/{news_id}", response_model=None, responses=out.contract(out.News, 404))
def get_news(news_id: int, db: Session = Depends(get_db)) -> dict[str, Any]:
    row = db.execute(select(News, Stock).join(Stock, News.stock_id == Stock.id, isouter=True).where(News.id == news_id)).one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="News not found")
    return news_dict(row[0], row[1])


@router.get("/stocks/{code}/news", response_model=None, responses=out.contract(out.StockPage[out.News], 404))
def stock_news(code: str, limit: int = Query(20, ge=1, le=100), db: Session = Depends(get_db)) -> dict[str, Any]:
    stock = _get_stock_or_404(db, code)
    rows = db.execute(select(News).where(News.stock_id == stock.id).order_by(desc(News.published_at)).limit(limit)).scalars().all()
    return {"stock": stock_dict(stock), "items": [news_dict(row, stock) for row in rows], "total": len(rows)}


@router.get("/advice", response_model=None, responses=out.contract(out.Page[out.Advice]))
def advice_summary(signal: str | None = None, db: Session = Depends(get_db)) -> dict[str, Any]:
    latest = select(TradingAdvice.stock_id, func.max(TradingAdvice.id).label("latest_id")).group_by(TradingAdvice.stock_id).subquery()
    stmt = (
        select(TradingAdvice, Stock)
        .join(Stock, TradingAdvice.stock_id == Stock.id)
        .join(latest, TradingAdvice.id == latest.c.latest_id)
        .where(Stock.security_type == "stock")
    )
    if signal:
        stmt = stmt.where(TradingAdvice.signal == signal)
    rows = [advice_dict(row, stock) for row, stock in db.execute(stmt).all()]
    rows.sort(key=lambda item: item["confidence"], reverse=True)
    return {"items": rows, "total": len(rows)}


@router.get("/advice/{code}", response_model=None, responses=out.contract(out.Advice, 404))
def latest_advice(code: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    stock = _get_stock_or_404(db, code)
    advice = _latest_advice(db, stock.id) or analyze_stock(db, stock.code)
    return advice_dict(advice, stock)


@router.get("/advice/{code}/history", response_model=None, responses=out.contract(out.StockPage[out.Advice], 404))
def advice_history(code: str, limit: int = Query(20, ge=1, le=100), db: Session = Depends(get_db)) -> dict[str, Any]:
    stock = _get_stock_or_404(db, code)
    rows = db.execute(select(TradingAdvice).where(TradingAdvice.stock_id == stock.id).order_by(desc(TradingAdvice.created_at)).limit(limit)).scalars().all()
    return {"stock": stock_dict(stock), "items": [advice_dict(row, stock) for row in rows], "total": len(rows)}


@router.post("/analysis/watchlist", response_model=None, responses=out.contract(out.Page[out.Advice]))
def trigger_watchlist_analysis(db: Session = Depends(get_db)) -> dict[str, Any]:
    rows = analyze_watchlist(db)
    return {"items": [advice_dict(row, row.stock) for row in rows], "total": len(rows)}


@router.post("/analysis/{code}", response_model=None, responses=out.contract(out.Advice, 404))
def trigger_analysis(code: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    stock = _get_stock_or_404(db, code)
    return advice_dict(analyze_stock(db, stock.code), stock)


@router.get("/watchlist", response_model=None, responses=out.contract(out.WatchPage[out.Watch]))
def get_watchlist(db: Session = Depends(get_db)) -> dict[str, Any]:
    rows = db.execute(select(Watchlist).join(Stock).order_by(Watchlist.display_order, Stock.code)).scalars().all()
    items = []
    for row in rows:
        snapshot = _latest_snapshot(db, row.stock_id)
        advice = _latest_advice(db, row.stock_id)
        items.append(watchlist_dict(row, snapshot_dict(snapshot, row.stock) if snapshot else None, advice_dict(advice, row.stock) if advice else None))
    return {"items": items, "total": len(items), "max_size": settings.max_watchlist_size}


@router.post("/watchlist", response_model=None, responses=out.contract(out.WatchResult, 400))
def add_watch(request: AddWatchRequest, background_tasks: BackgroundTasks, db: Session = Depends(get_db)) -> dict[str, Any]:
    current_count = db.execute(select(func.count()).select_from(Watchlist)).scalar_one()
    if current_count >= settings.max_watchlist_size:
        raise HTTPException(status_code=400, detail="Watchlist size limit reached")
    stock = _resolve_stock_for_watch(db, request.code)
    if _watch_item(db, stock.id) is not None:
        advice = _latest_advice(db, stock.id)
        job = _queue_watch_sync(db, background_tasks, stock.code, global_watch=True)
        db.commit()
        return {"status": "exists", "item": stock_dict(stock), "analysis_status": "skipped", "sync_status": "scheduled" if task_collection_enabled("watchlist") else "disabled", "sync_job_id": job.id if job else None, "latest_advice": advice_dict(advice, stock) if advice else None}
    db.add(Watchlist(stock_id=stock.id, display_order=current_count + 1, alert_enabled=request.alert_enabled, alert_threshold_pct=Decimal(str(request.alert_threshold_pct)), strategy_push_enabled=request.strategy_push_enabled))
    job = _queue_watch_sync(db, background_tasks, stock.code, global_watch=True)
    db.commit()
    analysis_status = "success"
    latest_advice = None
    analysis_error = None
    try:
        latest_advice = advice_dict(analyze_stock(db, stock.code), stock)
    except Exception as exc:
        db.rollback()
        analysis_status = "failed"
        analysis_error = str(exc)
    publish_event("watchlist.updated", {"code": stock.code, "action": "created"})
    return {"status": "created", "item": stock_dict(stock), "analysis_status": analysis_status, "sync_status": "scheduled" if task_collection_enabled("watchlist") else "disabled", "sync_job_id": job.id if job else None, "latest_advice": latest_advice, "analysis_error": analysis_error}


@router.patch("/watchlist/{code}", response_model=None, responses=out.contract(out.WatchResult, 404))
def update_watch(code: str, request: UpdateWatchRequest, db: Session = Depends(get_db)) -> dict[str, Any]:
    stock = _get_stock_or_404(db, code)
    row = _watch_item(db, stock.id)
    if row is None:
        raise HTTPException(status_code=404, detail="Watchlist item not found")
    for field, value in request.model_dump(exclude_unset=True).items():
        setattr(row, field, Decimal(str(value)) if field == "alert_threshold_pct" and value is not None else value)
    db.commit()
    publish_event("watchlist.updated", {"code": stock.code, "action": "updated"})
    return {"status": "updated", "item": stock_dict(stock)}


@router.delete("/watchlist/{code}", response_model=None, responses=out.contract(out.Acknowledgement, 404))
def delete_watch(code: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    stock = _get_stock_or_404(db, code)
    row = _watch_item(db, stock.id)
    if row is None:
        raise HTTPException(status_code=404, detail="Watchlist item not found")
    db.delete(row)
    sync_subscriptions(db)
    db.commit()
    publish_event("watchlist.updated", {"code": stock.code, "action": "deleted"})
    return {"status": "deleted", "code": stock.code}






















@router.post("/collector/real/news", dependencies=[Depends(_paper_admin)], response_model=None, responses=out.contract(out.NewsCollection, 401, 502, 503))
def collect_real_news(limit: int = Query(30, ge=1, le=100), db: Session = Depends(get_db)) -> dict[str, Any]:
    from app.services.news_auto_sync_service import run_news_auto_sync_once
    result = run_news_auto_sync_once(collector=NewsCollector(), limit=limit)
    if result.get("status") == "disabled":
        raise HTTPException(status_code=503, detail="新闻采集任务已关闭")
    if result.get("status") == "failed":
        raise HTTPException(status_code=502, detail="新闻采集失败，详见采集状态")
    return result


@router.get("/collection-jobs", response_model=None, responses=out.contract(out.Page[out.Job]))
def collection_jobs(limit: int = Query(50, ge=1, le=200), db: Session = Depends(get_db)) -> dict[str, Any]:
    rows = db.execute(select(CollectionJob).order_by(desc(CollectionJob.started_at)).limit(limit)).scalars().all()
    return {"items": [job_dict(row) for row in rows], "total": len(rows)}


@router.get("/notifications", response_model=None, responses=out.contract(out.Page[out.Notification], 401),
            openapi_extra={"security": [{}, {"HTTPBearer": []}]})
def notifications(notification_type: str | None = None, limit: int = Query(100, ge=1, le=300),
                  credentials: HTTPAuthorizationCredentials | None = Depends(bearer), db: Session = Depends(get_db)) -> dict[str, Any]:
    stmt = select(Notification).order_by(desc(Notification.created_at))
    if credentials is not None:
        _paper_admin(_paper_token(credentials))
    else:
        if notification_type and notification_type.startswith("paper_"):
            raise HTTPException(status_code=401, detail="模拟交易通知需要管理员登录")
        stmt = stmt.where(~Notification.notification_type.startswith("paper_", autoescape=True))
    if notification_type:
        stmt = stmt.where(Notification.notification_type == notification_type)
    rows = db.execute(stmt.limit(limit)).scalars().all()
    return {"items": [notification_dict(row) for row in rows], "total": len(rows)}


def _get_stock_or_404(db: Session, code: str) -> Stock:
    stock = db.execute(select(Stock).where(Stock.code == normalize_code(code))).scalar_one_or_none()
    if stock is None:
        raise HTTPException(status_code=404, detail="Stock not found")
    return stock


def _resolve_stock_for_watch(db: Session, value: str) -> Stock:
    query = value.strip()
    if not query:
        raise HTTPException(status_code=400, detail="请输入股票代码或名称")
    normalized_code = normalize_code(query)
    stock = db.execute(select(Stock).where(Stock.code == normalized_code)).scalar_one_or_none()
    if stock is not None:
        return stock
    if "." not in query:
        stock = db.execute(select(Stock).where(Stock.code.like(f"{query.upper()}.%"))).scalar_one_or_none()
        if stock is not None:
            return stock
    if re.fullmatch(r"(?:[489]\d{5})", query):
        normalized_code = query + ".BJ"
    if not re.fullmatch(r"\d{6}\.(SH|SZ|BJ)", normalized_code):
        raise HTTPException(status_code=400, detail="请输入完整股票代码；当前不自动下载全市场名单或从外部搜索名称")
    stock = Stock(code=normalized_code, name=f"{normalized_code}（名称待确认）", market=normalized_code.split(".")[1], security_type="stock")
    db.add(stock)
    db.flush()
    return stock


def _watch_item(db: Session, stock_id: int) -> Watchlist | None:
    return db.execute(select(Watchlist).where(Watchlist.stock_id == stock_id)).scalar_one_or_none()


def _latest_snapshot(db: Session, stock_id: int) -> MarketSnapshot | None:
    return db.execute(select(MarketSnapshot).where(MarketSnapshot.stock_id == stock_id).order_by(desc(MarketSnapshot.snapshot_time)).limit(1)).scalar_one_or_none()


def _latest_advice(db: Session, stock_id: int) -> TradingAdvice | None:
    return db.execute(select(TradingAdvice).where(TradingAdvice.stock_id == stock_id).order_by(desc(TradingAdvice.created_at)).limit(1)).scalar_one_or_none()


def _latest_market_rows(db: Session) -> list[tuple[MarketSnapshot, Stock]]:
    subq = select(MarketSnapshot.stock_id, func.max(MarketSnapshot.snapshot_time).label("max_time")).group_by(MarketSnapshot.stock_id).subquery()
    stmt = select(MarketSnapshot, Stock).join(Stock, MarketSnapshot.stock_id == Stock.id).join(subq, and_(MarketSnapshot.stock_id == subq.c.stock_id, MarketSnapshot.snapshot_time == subq.c.max_time))
    return list(db.execute(stmt).all())


def _intraday_query_limit(days: int, period_minutes: int) -> int:
    bars_per_day = max(120, (300 // max(1, period_minutes)) + 20)
    return days * bars_per_day






def _market_sort_column(sort_by: str) -> Any:
    stock_columns = {"code": Stock.code, "name": Stock.name, "market": Stock.market, "industry": Stock.industry}
    if sort_by in stock_columns:
        return stock_columns[sort_by]
    snapshot_columns = {
        "price": MarketSnapshot.price,
        "change_pct": MarketSnapshot.change_pct,
        "change_amount": MarketSnapshot.change_amount,
        "volume": MarketSnapshot.volume,
        "amount": MarketSnapshot.amount,
        "turnover_rate": MarketSnapshot.turnover_rate,
        "volume_ratio": MarketSnapshot.volume_ratio,
        "pe": MarketSnapshot.pe,
        "pb": MarketSnapshot.pb,
        "total_mv": MarketSnapshot.total_mv,
        "circ_mv": MarketSnapshot.circ_mv,
    }
    if sort_by not in snapshot_columns:
        raise HTTPException(status_code=422, detail="不支持的排序字段")
    return snapshot_columns[sort_by]
