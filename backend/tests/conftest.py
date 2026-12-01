import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest


# Test collection against fakes independently of the local runtime stop switch.
# Individual disabled-mode tests override the setting explicitly.
os.environ.setdefault("DATA_COLLECTION_ENABLED", "true")
# Set the database before any test module can import app.database. Per-module
# assignments happen too late when another module imports the application first.
os.environ["DATABASE_URL"] = "sqlite:///./data/test_market_agent.db"
os.environ["STARTUP_SYNC_ENABLED"] = "false"
os.environ["NEWS_AUTO_SYNC_ENABLED"] = "false"
os.environ["PUSH_MESSAGE_ENABLED"] = "false"


@pytest.fixture
def admin_headers(monkeypatch):
    from app.services import paper_trading_service

    token = uuid4().hex
    monkeypatch.setitem(paper_trading_service._admin_session_expires, paper_trading_service._hash_token(token),
                        datetime.now(timezone.utc) + timedelta(minutes=10))
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture(autouse=True)
def isolated_collection_switch(monkeypatch):
    from app.services import collection_control
    path = Path(__file__).resolve().parents[2] / "data/runtime" / ("collection-test-" + uuid4().hex + ".json")
    monkeypatch.setattr(collection_control, "CONTROL_FILE", path)
    collection_control.set_collection_controls({"news": True})
    # API 生命周期测试不能启动真实外部采集；具体调度逻辑使用注入的行情夹具验证。
    from app import main
    from app.services import news_auto_sync_service
    monkeypatch.setattr(news_auto_sync_service, "_task", None)
    monkeypatch.setattr(main, "start_market_sync", lambda: None)
    monkeypatch.setattr(main, "start_news_auto_sync", lambda **kwargs: None)
    from app.api import router
    monkeypatch.setattr(router, "run_watch_initial_cycle", lambda **kwargs: None)
    monkeypatch.setattr(router, "run_watch_daily_cycle", lambda **kwargs: None)
    yield
    for candidate in [path, path.with_suffix(".tmp")]:
        if candidate.exists():
            candidate.unlink()
