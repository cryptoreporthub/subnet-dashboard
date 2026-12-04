"""Resolver trigger guard when web serves HTTP only (issue #1631, #1634 Decision 18)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from internal.council import resolver
from internal.rate_limit import get_limiter

_WRITE_TOKEN = "guard-test-token"
_AUTH_HEADERS = {"Authorization": f"Bearer {_WRITE_TOKEN}"}
_READ_ONLY_DETAIL = "POST /api/predictions/resolver/run"


@pytest.fixture(autouse=True)
def _sync_and_clear_rate_limit_counters():
    import server

    lim = get_limiter()
    if lim is not None and hasattr(server.app, "state"):
        server.app.state.limiter = lim
        lim.reset()
    yield
    lim = get_limiter()
    if lim is not None and hasattr(server.app, "state"):
        server.app.state.limiter = lim
        lim.reset()


def _test_client() -> TestClient:
    """Use live ``server.app`` so tests survive ``importlib.reload(server)`` in other modules."""
    import server

    return TestClient(server.app)


def _count_resolve_calls(monkeypatch) -> dict[str, int]:
    calls = {"resolve_due": 0, "load_pick": 0}

    def _spy_resolve(*_a, **_k):
        calls["resolve_due"] += 1
        return {"resolved": [], "stats": {}, "pending": []}

    def _spy_pick():
        calls["load_pick"] += 1
        return []

    import internal.subnets.feed as feed

    monkeypatch.setattr(resolver, "resolve_due_predictions", _spy_resolve)
    monkeypatch.setattr(feed, "load_pick_subnets", _spy_pick)
    return calls


def _web_background_off(monkeypatch) -> None:
    monkeypatch.setenv("RUN_MODE", "web")
    monkeypatch.setenv("BACKGROUND_ON_WEB", "off")
    monkeypatch.delenv("INLINE_WORKER", raising=False)
    monkeypatch.setenv("WRITE_API_TOKEN", _WRITE_TOKEN)


def _resolver_allowed_env(monkeypatch) -> None:
    monkeypatch.setenv("RUN_MODE", "web")
    monkeypatch.setenv("BACKGROUND_ON_WEB", "on")
    monkeypatch.setenv("WRITE_API_TOKEN", _WRITE_TOKEN)


def _worker_mode(monkeypatch) -> None:
    monkeypatch.setenv("RUN_MODE", "worker")
    monkeypatch.delenv("BACKGROUND_ON_WEB", raising=False)
    monkeypatch.setenv("WRITE_API_TOKEN", _WRITE_TOKEN)


def _stub_get_resolved(monkeypatch) -> None:
    monkeypatch.setattr(
        resolver,
        "get_resolved_predictions",
        lambda: {"resolved": [], "stats": {}},
    )


def test_learning_trigger_503_when_background_off_web(monkeypatch):
    _web_background_off(monkeypatch)
    res = _test_client().post("/api/learning/trigger", headers=_AUTH_HEADERS)
    assert res.status_code == 503
    assert "worker" in res.json()["detail"].lower()


def test_predictions_resolver_run_503_when_background_off_web(monkeypatch):
    _web_background_off(monkeypatch)
    res = _test_client().post("/api/predictions/resolver/run", headers=_AUTH_HEADERS)
    assert res.status_code == 503


@pytest.mark.parametrize(
    "env_setup",
    [_web_background_off, _worker_mode, _resolver_allowed_env],
    ids=["web-off", "worker", "web-on"],
)
@pytest.mark.parametrize("headers", [None, _AUTH_HEADERS], ids=["no-token", "with-token"])
def test_resolve_predictions_get_404_no_side_effects(monkeypatch, env_setup, headers):
    env_setup(monkeypatch)
    calls = _count_resolve_calls(monkeypatch)
    res = _test_client().get("/api/resolve-predictions", headers=headers or {})
    assert res.status_code == 404
    assert calls["resolve_due"] == 0
    assert calls["load_pick"] == 0


@pytest.mark.parametrize(
    "query",
    [
        "resolve=true",
        "resolve=1",
        "resolve=on",
        "resolve=t",
        "resolve=Y",
        "resolve=TRUE",
        "resolve=false&resolve=true",
    ],
)
@pytest.mark.parametrize(
    "env_setup",
    [_web_background_off, _worker_mode, _resolver_allowed_env],
    ids=["web-off", "worker", "web-on"],
)
@pytest.mark.parametrize("headers", [None, _AUTH_HEADERS], ids=["no-token", "with-token"])
def test_predictions_resolved_truthy_resolve_400(monkeypatch, env_setup, query, headers):
    env_setup(monkeypatch)
    calls = _count_resolve_calls(monkeypatch)
    res = _test_client().get(f"/api/predictions/resolved?{query}", headers=headers or {})
    assert res.status_code == 400
    assert _READ_ONLY_DETAIL in res.json()["detail"]
    assert calls["resolve_due"] == 0
    assert calls["load_pick"] == 0


@pytest.mark.parametrize(
    "query",
    ["", "resolve=false", "resolve=0"],
    ids=["bare", "resolve-false", "resolve-0"],
)
@pytest.mark.parametrize(
    "env_setup",
    [_web_background_off, _worker_mode],
    ids=["web-off", "worker"],
)
def test_predictions_resolved_read_only_200(monkeypatch, env_setup, query):
    env_setup(monkeypatch)
    calls = _count_resolve_calls(monkeypatch)
    _stub_get_resolved(monkeypatch)
    path = "/api/predictions/resolved" + (f"?{query}" if query else "")
    res = _test_client().get(path)
    assert res.status_code == 200
    body = res.json()
    assert body.get("status") == "ok"
    assert body.get("triggered_resolution") is False
    assert calls["resolve_due"] == 0
    assert calls["load_pick"] == 0