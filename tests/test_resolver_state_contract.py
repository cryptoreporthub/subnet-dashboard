"""Resolver state endpoint stays useful when the cross-process probe fails."""

from __future__ import annotations

from fastapi.testclient import TestClient

from internal.learning import routes as learning_routes
from server import app


def test_resolver_state_error_returns_bounded_memory_fallback(monkeypatch):
    async def _boom(*_args, **_kwargs):
        raise RuntimeError("volume unavailable")

    # Process-global resolver caches can hold a persisted tick from an earlier test.
    # Clear them for this test only (monkeypatch restores them afterwards).
    from internal.learning import loop_health
    for cache in (loop_health._RESOLVER_LIVENESS_CACHE, learning_routes._RESOLVER_STATE_CACHE):
        monkeypatch.setitem(cache, "payload", None)
        monkeypatch.setitem(cache, "at", 0.0)
    monkeypatch.setattr(learning_routes, "_to_thread_timeout", _boom)
    monkeypatch.setattr(
        learning_routes,
        "get_prediction_resolver_scheduler_state",
        lambda: {"running": False, "last_run_at": None},
    )

    response = TestClient(app).get("/api/predictions/resolver")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "success"
    assert body["data"]["source"] == "memory"
    assert body["data"]["error"] == "state_unavailable"
    assert body["data"]["running"] is False