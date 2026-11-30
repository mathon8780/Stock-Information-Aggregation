from fastapi import BackgroundTasks
from fastapi.testclient import TestClient
import pytest

from app.api import router as routes
from app.main import app
from app.config import settings
from app.services import collection_control, news_auto_sync_service, startup_sync_service, watch_stock_sync_service
from app.services.collection_control import DataCollectionDisabled, set_data_collection_enabled
from app.services.market_board_service import MarketBoardService
from app.services.market_request_guard import RequestThrottle
from app.services.news_collector_service import NewsCollector
from app.services.real_collector_service import AkshareCollector


def test_switch_persists_and_invalid_state_stops_collection():
    set_data_collection_enabled(False)
    assert settings.data_collection_enabled is False
    set_data_collection_enabled(True)
    assert settings.data_collection_enabled is True
    collection_control.CONTROL_FILE.write_text('{broken', encoding='utf-8')
    assert settings.data_collection_enabled is False


def test_disabled_services_do_not_execute_network_or_database_work():
    set_data_collection_enabled(False)
    def unexpected(*args, **kwargs):
        raise AssertionError('Disabled collection reached an external operation')
    with pytest.raises(DataCollectionDisabled):
        AkshareCollector(ak_module=object())
    throttle = RequestThrottle()
    with pytest.raises(DataCollectionDisabled):
        throttle.call(unexpected)
    assert throttle.requests == 0
    with pytest.raises(DataCollectionDisabled):
        MarketBoardService(fetch=unexpected).boards('industry')
    with pytest.raises(DataCollectionDisabled):
        NewsCollector(fetcher=unexpected).collect(None)
    with pytest.raises(DataCollectionDisabled):
        NewsCollector().simplify_pending(None)
    assert startup_sync_service.start_startup_sync() is False
    news_auto_sync_service.start_news_auto_sync()
    assert news_auto_sync_service._task is None
    assert watch_stock_sync_service.run_pending_watch_stock_syncs()['status'] == 'disabled'
    assert watch_stock_sync_service.run_watch_stock_sync_job(123)['status'] == 'disabled'


@pytest.mark.parametrize('path', [
    '/collector/real/bootstrap', '/collector/real/market',
    '/collector/real/full-market-history/start', '/collector/real/missing-daily-kline/start',
    '/collector/real/intraday/300308.SZ', '/collector/real/news', '/news/simplify-pending',
])
def test_disabled_collection_http_requests_are_blocked_before_side_effects(path):
    set_data_collection_enabled(False)
    client = TestClient(app)
    response = client.post('/api/v1' + path)
    assert response.status_code == 503
    assert response.json()['code'] == 'data_collection_disabled'
    assert client.get('/api/v1/health').status_code == 200


def test_setting_endpoint_can_enable_disable_and_reject_invalid_values(admin_headers, monkeypatch):
    calls = []
    monkeypatch.setattr(routes, 'start_news_auto_sync', lambda **kwargs: calls.append(kwargs))
    client = TestClient(app, headers=admin_headers)
    assert TestClient(app).put('/api/v1/settings/data-collection', json={'enabled': True}).status_code == 401
    set_data_collection_enabled(False)
    assert client.put('/api/v1/settings/data-collection', json={'enabled': True}).json() == {'enabled': True}
    assert settings.data_collection_enabled is True
    assert calls == [{'run_immediately': False}]
    assert client.put('/api/v1/settings/data-collection', json={'enabled': False}).json() == {'enabled': False}
    assert settings.data_collection_enabled is False
    assert client.put('/api/v1/settings/data-collection', json={'enabled': 'yes'}).status_code == 422


def test_disabled_watch_sync_does_not_enqueue_a_job(monkeypatch):
    set_data_collection_enabled(False)
    def unexpected(*args, **kwargs):
        raise AssertionError('A disabled sync was queued')
    monkeypatch.setattr(routes, 'enqueue_watch_stock_sync', unexpected)
    tasks = BackgroundTasks()
    monkeypatch.setattr(routes, 'sync_subscriptions', lambda db: None)
    assert routes._queue_watch_sync(None, tasks, '300308.SZ', 'watchlist_add') is None
    assert tasks.tasks == []
