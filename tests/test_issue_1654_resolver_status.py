"""Resolver POST routes return real HTTP failure codes (issue #1654)."""

from __future__ import annotations

import logging

import pytest
from fastapi.testclient import TestClient

import internal.learning.routes as learning_routes
from internal.rate_limit import get_limiter

_TOKEN = "issue-1654-token"
_HEADERS = {"Authorization": f"Bearer {_TOKEN}"}
_ROUTES = [
    ("/api/learning/trigger", "resolver_cycle_failed"),
    ("/api/predictions/resolver/run", "resolver_run_failed"),
]
_ROUTE_IDS = ["trigger", "resolver_run"]


class _Scheduler:
    def __init__(self, outcome):
        self._outcome = outcome

    def run_once(self):
        if isinstance(self._outcome, BaseException):
            raise self._outcome
        return self._outcome


@pytest.fixture(autouse=True)
def _worker_env(monkeypatch):
    import server

    monkeypatch.setenv("RUN_MODE", "worker")
    monkeypatch.delenv("BACKGROUND_ON_WEB", raising=False)
    monkeypatch.setenv("WRITE_API_TOKEN", _TOKEN)
    monkeypatch.setattr(
        learning_routes, "get_prediction_resolver_scheduler_state", lambda: {"running": True}
    )
    has_state = hasattr(server.app, "state")
    had_limiter = has_state and hasattr(server.app.state, "limiter")
    prior_limiter = server.app.state.limiter if had_limiter else None
    lim = get_limiter()
    if lim is not None and has_state:
        server.app.state.limiter = lim
        lim.reset()
    yield
    lim = get_limiter()
    if lim is not None and has_state:
        lim.reset()
    if has_state:
        if had_limiter:
            server.app.state.limiter = prior_limiter
        elif hasattr(server.app.state, "limiter"):
            del server.app.state.limiter
    if had_limiter:
        assert server.app.state.limiter is prior_limiter
    else:
        assert not hasattr(server.app.state, "limiter")


def _post(monkeypatch, path, scheduler):
    import server

    monkeypatch.setattr(learning_routes, "_ensure_resolver_scheduler", lambda: scheduler)
    return TestClient(server.app).post(path, headers=_HEADERS)


def _error_records(caplog):
    return [r for r in caplog.records if r.levelno >= logging.ERROR]


@pytest.mark.parametrize("path,code", _ROUTES, ids=_ROUTE_IDS)
def test_run_once_raising_returns_500_without_leak(monkeypatch, caplog, path, code):
    caplog.set_level(logging.ERROR)
    resp = _post(monkeypatch, path, _Scheduler(RuntimeError("secret_canary")))
    assert resp.status_code == 500
    assert resp.json() == {"status": "error", "error": code}
    assert "secret_canary" not in resp.text
    records = _error_records(caplog)
    assert len(records) == 1
    assert records[0].exc_info is not None


@pytest.mark.parametrize("path,code", _ROUTES, ids=_ROUTE_IDS)
@pytest.mark.parametrize("raw_error", ["ledger_unreadable_secret", "cycle_timeout_360s"])
def test_error_dict_returns_500_without_leak(monkeypatch, caplog, path, code, raw_error):
    caplog.set_level(logging.ERROR)
    resp = _post(monkeypatch, path, _Scheduler({"ok": False, "error": raw_error}))
    assert resp.status_code == 500
    assert resp.json() == {"status": "error", "error": code}
    assert raw_error not in resp.text
    assert len(_error_records(caplog)) >= 1


@pytest.mark.parametrize("path,code", _ROUTES, ids=_ROUTE_IDS)
def test_missing_scheduler_returns_503(monkeypatch, path, code):
    resp = _post(monkeypatch, path, None)
    assert resp.status_code == 503
    assert resp.json() == {
        "status": "error",
        "error": "resolver_scheduler_unavailable",
        "message": "prediction resolver scheduler is not initialized",
    }


@pytest.mark.parametrize("path,code", _ROUTES, ids=_ROUTE_IDS)
@pytest.mark.parametrize(
    "skipped",
    ["cycle_in_flight", "previous_cycle_inflight", "heavy_job_busy", "persist_skipped", "abandoned_work_running"],
)
def test_benign_skip_returns_200(monkeypatch, caplog, path, code, skipped):
    caplog.set_level(logging.ERROR)
    resp = _post(monkeypatch, path, _Scheduler({"ok": False, "skipped": skipped}))
    assert resp.status_code == 200
    assert resp.json()["status"] == "success"
    assert _error_records(caplog) == []


@pytest.mark.parametrize("path,code", _ROUTES, ids=_ROUTE_IDS)
@pytest.mark.parametrize("skipped", ["cycle_abandoned", "abandoned_cycle_persist"])
def test_unfinished_cycle_skip_returns_500(monkeypatch, path, code, skipped):
    resp = _post(monkeypatch, path, _Scheduler({"ok": False, "skipped": skipped}))
    assert resp.status_code == 500
    assert resp.json() == {"status": "error", "error": code}


@pytest.mark.parametrize("path,code", _ROUTES, ids=_ROUTE_IDS)
def test_failed_cycle_without_skip_reason_returns_500(monkeypatch, path, code):
    resp = _post(monkeypatch, path, _Scheduler({"ok": False, "outcome": "refused"}))
    assert resp.status_code == 500
    assert resp.json() == {"status": "error", "error": code}


@pytest.mark.parametrize("path,code", _ROUTES, ids=_ROUTE_IDS)
def test_non_dict_cycle_returns_500(monkeypatch, caplog, path, code):
    caplog.set_level(logging.ERROR)
    resp = _post(monkeypatch, path, _Scheduler(None))
    assert resp.status_code == 500
    assert resp.json() == {"status": "error", "error": code}
    assert len(_error_records(caplog)) >= 1


@pytest.mark.parametrize("path,code", _ROUTES, ids=_ROUTE_IDS)
def test_normal_run_returns_200(monkeypatch, path, code):
    resp = _post(
        monkeypatch,
        path,
        _Scheduler({"ok": True, "resolved_now": 1, "expired_now": 0, "pending": 2}),
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "success"


def test_selector_startup_error_is_logged_and_scheduler_returned(monkeypatch, caplog):
    import internal.council.selector_scheduler as selector

    resolver_scheduler = object()
    monkeypatch.setattr(
        learning_routes, "get_prediction_resolver_scheduler", lambda: resolver_scheduler
    )

    def _boom():
        raise RuntimeError("selector_down")

    monkeypatch.setattr(selector, "get_selector_scheduler_state", _boom)
    caplog.set_level(logging.ERROR)
    assert learning_routes._ensure_resolver_scheduler() is resolver_scheduler
    records = _error_records(caplog)
    assert len(records) == 1
    assert records[0].exc_info is not None
