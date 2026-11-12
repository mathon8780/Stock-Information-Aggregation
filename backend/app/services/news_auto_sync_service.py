from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import datetime, timezone

from app.config import settings
from app.database import SessionLocal
from app.services.news_collector_service import NewsCollector
from app.services.news_llm_config_service import get_effective_news_llm_config
from app.services.collection_control import task_collection_enabled
from app.models import CollectionState


_task: asyncio.Task[None] | None = None
_stop_event: asyncio.Event | None = None
_simplify_event: asyncio.Event | None = None


def start_news_auto_sync(run_immediately: bool = True) -> None:
    global _task, _stop_event, _simplify_event
    if not task_collection_enabled("news") or settings.news_auto_sync_interval_seconds <= 0:
        return
    if _task is not None and not _task.done():
        return
    _stop_event = asyncio.Event()
    _simplify_event = asyncio.Event()
    _task = asyncio.create_task(_run_loop(run_immediately), name="news-auto-sync")


async def stop_news_auto_sync() -> None:
    global _task
    if _stop_event is not None:
        _stop_event.set()
    if _task is not None:
        _task.cancel()
        with suppress(asyncio.CancelledError):
            await _task
    _task = None


def trigger_news_simplification() -> bool:
    if not settings.data_collection_enabled:
        return False
    if _simplify_event is None:
        return False
    _simplify_event.set()
    return True


async def _run_loop(run_immediately: bool) -> None:
    assert _stop_event is not None
    assert _simplify_event is not None
    first_run = True
    while not _stop_event.is_set():
        if run_immediately or not first_run:
            await asyncio.to_thread(run_news_auto_sync_once)
        first_run = False
        try:
            await asyncio.wait_for(_simplify_event.wait(), timeout=settings.news_auto_sync_interval_seconds)
        except TimeoutError:
            continue
        _simplify_event.clear()
        await asyncio.to_thread(run_pending_simplification_once)


def run_news_auto_sync_once(collector=None, limit: int | None = None) -> dict[str, object]:
    if not task_collection_enabled("news"):
        return {"status": "disabled"}
    with SessionLocal() as db:
        state = db.get(CollectionState, "news") or CollectionState(task="news")
        state.status, state.started_at = "running", datetime.now(timezone.utc)
        db.add(state)
        db.commit()
        try:
            result = (collector or NewsCollector()).collect(db, limit=limit or settings.news_auto_sync_limit)
            state.status = "partial_failed" if result.get("failed") or result.get("failed_items") else "success"
            state.error_message = None
            state.summary = result
            if state.status == "success":
                state.last_success_at = datetime.now(timezone.utc)
        except Exception as exc:
            db.rollback()
            state.status, state.error_message = "failed", str(exc)
            result = {"status": "failed", "error": str(exc)}
        state.finished_at = datetime.now(timezone.utc)
        db.commit()
        return result


def run_pending_simplification_once() -> dict[str, object]:
    with SessionLocal() as db:
        config = get_effective_news_llm_config(db)
        if not config.api_key_configured:
            return {"processed": 0, "simplified": 0, "failed": 0, "skipped": 0, "reason": "NEWS_LLM_API_KEY is not configured"}
        return NewsCollector().simplify_pending(db, limit=settings.news_auto_simplify_limit)
