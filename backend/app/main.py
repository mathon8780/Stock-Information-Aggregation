from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api.router import router
from app.api.market_boards import router as market_boards_router
from app.config import settings
from app.schemas import responses as out
from app.database import engine, init_db, SessionLocal
from app.migrate import check_schema_revision
from app.services.collection_control import DataCollectionDisabled, collection_controls, task_collection_enabled
from app.services.news_auto_sync_service import start_news_auto_sync, stop_news_auto_sync
from app.services.minute_market_service import ensure_indices, sync_subscriptions, start_market_sync, stop_market_sync


@asynccontextmanager
async def lifespan(app: FastAPI):
    if engine.dialect.name == "sqlite":
        init_db()
    else:
        check_schema_revision()
    with SessionLocal() as db:
        ensure_indices(db)
        sync_subscriptions(db)
        db.commit()
    start_market_sync()
    start_news_auto_sync(run_immediately=False)
    try:
        yield
    finally:
        await stop_market_sync()
        await stop_news_auto_sync()


app = FastAPI(title="Market Agent API", description="Local A-share market monitor, alert and rule-based strategy API.", version="0.1.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware, allow_origins=list(settings.cors_origins),
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"], allow_headers=["Authorization", "Content-Type"],
)
app.include_router(router)
app.include_router(market_boards_router)


@app.exception_handler(DataCollectionDisabled)
async def collection_disabled_error(request: Request, exc: DataCollectionDisabled):
    return JSONResponse(status_code=503, content={"detail": str(exc), "code": "data_collection_disabled"})


@app.middleware("http")
async def block_disabled_collection(request: Request, call_next):
    path = request.url.path
    if path in {"/api/v1/collector/real/news", "/api/v1/news/simplify-pending"} and not task_collection_enabled("news"):
        return JSONResponse(status_code=503, content={"detail": "新闻采集任务已关闭", "code": "data_collection_disabled"})
    if path.startswith("/api/v1/market/boards") and not collection_controls()["eastmoney"]:
        return JSONResponse(status_code=503, content={"detail": "东财渠道已停用，板块数据暂不采集", "code": "source_disabled"})
    if path.startswith("/api/v1/collector/real/") and path != "/api/v1/collector/real/news" and settings.data_collection_enabled:
        return JSONResponse(status_code=410, content={"detail": "历史与旧行情采集入口已停用，请在系统设置使用统一采集任务", "code": "collector_retired"})
    if not settings.data_collection_enabled and (
        path.startswith("/api/v1/collector/")
        or path.startswith("/api/v1/market/boards")
        or path == "/api/v1/news/simplify-pending"
    ):
        return JSONResponse(status_code=503, content={"detail": "数据采集已关闭，当前仅使用已入库数据", "code": "data_collection_disabled"})
    return await call_next(request)


@app.get("/", response_model=None, responses=out.contract(out.IndexPage))
def root() -> dict[str, str]:
    return {"name": "Market Agent API", "docs": "/docs", "health": "/api/v1/health"}
