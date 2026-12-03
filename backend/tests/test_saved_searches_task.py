"""Saved searches run in their own task, every 30 minutes by default.

They used to ride on the daily ``url_scraping`` job. A search only reads the
engine's /search (no playback session), so it can run far more often than the
playlists without touching the box's few engine sessions.
"""
import threading
from unittest.mock import Mock

import pytest

import main
from app.services.config_service import ConfigService
from app.services.task_service import TaskService
from app.repositories.settings_repository import SettingsRepository


def test_the_task_runs_the_reserved_targets_and_returns_the_aggregate(monkeypatch):
    from app.tasks import saved_searches_task as task
    calls = []
    monkeypatch.setattr(task, 'run_reserved_batch', lambda targets, shutdown: calls.append(targets) or {'searches': len(targets)})
    assert task.run_saved_searches_task([{'a': 1}, {'a': 2}]) == {'searches': 2}
    assert calls == [[{'a': 1}, {'a': 2}]]


def test_the_task_without_reservations_runs_nothing(monkeypatch):
    from app.tasks import saved_searches_task as task
    monkeypatch.setattr(task, 'run_reserved_batch', lambda targets, shutdown: {'searches': len(targets)})
    assert task.run_saved_searches_task() == {'searches': 0}


def test_a_failing_batch_notifies_and_raises(monkeypatch):
    from app.tasks import saved_searches_task as task
    failed = []
    def boom(targets, shutdown):
        raise RuntimeError('engine gone')
    monkeypatch.setattr(task, 'run_reserved_batch', boom)
    monkeypatch.setattr(task.notification_service, 'task_failed', lambda name, exc: failed.append(name))
    with pytest.raises(RuntimeError):
        task.run_saved_searches_task([])
    assert failed == ['saved_searches']


def test_url_scraping_no_longer_runs_saved_searches(monkeypatch, alembic_backend_runtime):
    from app.tasks import url_scraping_task
    from app.services import saved_search_service
    monkeypatch.setattr(url_scraping_task.notification_service, 'scraping_completed', lambda result: None)
    monkeypatch.setattr(url_scraping_task.ScraperService, 'get_enabled_urls', lambda self: [])
    monkeypatch.setattr(saved_search_service, 'run_reserved_batch',
                        lambda *a, **k: pytest.fail('url_scraping must not run saved searches'))
    assert 'saved_searches' not in url_scraping_task.run_url_scraping_task()


def test_the_interval_defaults_to_30_minutes_and_is_bounded(db_session):
    config = ConfigService(SettingsRepository(db_session))
    assert config.get_saved_search_interval() == 30
    assert config.set_saved_search_interval(45)
    assert config.get_saved_search_interval() == 45
    for bad in (0, -5, 1441):
        with pytest.raises(Exception):
            config.set_saved_search_interval(bad)
    assert config.get_saved_search_interval() == 45
    config.settings_repo.set_setting(SettingsRepository.SAVED_SEARCH_INTERVAL, 'junk', 'x')
    assert config.get_saved_search_interval() == 30


def test_the_interval_setting_persists_and_reschedules(client, monkeypatch):
    from app.api.endpoints.config import task_service
    reschedule = Mock()
    monkeypatch.setattr(task_service, 'reschedule_task', reschedule)
    url = '/api/v1/config/saved_search_interval'
    assert client.get(url).json() == {'key': 'saved_search_interval', 'value': '30'}
    assert client.put(url, json={'value': '15'}).status_code == 200
    assert client.get(url).json()['value'] == '15'
    reschedule.assert_called_once_with('saved_searches', 900)
    for value in ('0', '-1', '1441', '1.5', 'nan', '', 'abc'):
        assert client.put(url, json={'value': value}).status_code == 422
    assert client.get(url).json()['value'] == '15'


def test_catch_up_includes_saved_searches():
    assert 'saved_searches' in TaskService.CATCH_UP_JOBS


def test_saved_searches_and_url_scraping_do_not_share_reservations_or_overlap():
    """Both are maintenance jobs: the FIFO runs one at a time, and a search
    reserved by one is not reserved again by the other."""
    service = TaskService()
    order, seen = [], []
    service.register_maintenance_targets('saved_searches', snapshot=lambda: [('saved_search:1', {'id': 1})],
        prepare=lambda run_id, target: dict(target, run_id=run_id), finish=lambda _: None, argument='saved_search_targets')
    def searches(saved_search_targets):
        seen.append(saved_search_targets)
        assert len(service._maintenance_queue) == 1  # nobody else is queued
        order.append('searches')
    def urls():
        order.append('urls')
    service._instrument_task('url_scraping', urls, maintenance=True)()
    service._instrument_task('saved_searches', searches, maintenance=True)()
    assert order == ['urls', 'searches']
    assert len(seen[0]) == 1
    assert not service._target_reservations and not service._maintenance_queue
