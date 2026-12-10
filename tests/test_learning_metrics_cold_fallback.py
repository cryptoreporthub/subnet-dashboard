"""Cold-start /api/learning-metrics must not 500 on snapshot_guard._COLD_FALLBACK."""

from __future__ import annotations

import threading

from fastapi.testclient import TestClient

import internal.snapshot_guard as guard
from internal.learning import routes
from server import app


def _force_cold_patched(monkeypatch) -> None:
    monkeypatch.setattr(guard, "_ORIG", lambda: {"engine_stats": {}})
    monkeypatch.setattr(guard, "_LOCK", threading.Lock())
    monkeypatch.setattr(guard, "_BUILDING", threading.Event())
    monkeypatch.setattr(guard, "_LAST_GOOD", {"at": 0.0, "data": None, "cold": True})
    guard._BUILDING.set()
    monkeypatch.setattr(routes, "_learning_snapshot", guard._patched)


def test_compute_learning_metrics_accepts_cold_fallback():
    metrics = routes._compute_learning_metrics(guard._COLD_FALLBACK)
    assert metrics["recent_resolutions"] == []


def test_cold_fallback_shape_includes_recent():
    assert isinstance(guard._COLD_FALLBACK.get("recent"), list)


def test_api_learning_metrics_cold_path_returns_empty_recent(monkeypatch):
    _force_cold_patched(monkeypatch)
    resp = TestClient(app).get("/api/learning-metrics")
    assert resp.status_code == 200
    body = resp.json()
    assert body["recent_resolutions"] == []


def test_api_learning_metrics_warm_path_keeps_recent_resolutions_key():
    resp = TestClient(app).get("/api/learning-metrics")
    assert resp.status_code == 200
    assert "recent_resolutions" in resp.json()
