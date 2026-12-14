"""Cold-start /api/learning-metrics must not 500 on snapshot_guard._COLD_FALLBACK."""

from __future__ import annotations

import logging
import threading

from fastapi.testclient import TestClient

import internal.snapshot_guard as guard
from internal.learning import routes
from server import app

_COLD_SHAPE_KEYS = ("recent", "scenario", "resolver_state", "loop_learned")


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


def test_compute_learning_metrics_empty_snapshot_does_not_keyerror():
    metrics = routes._compute_learning_metrics({})
    assert metrics["recent_resolutions"] == []
    assert metrics["expert_weights"] == {}
    assert metrics["accuracy"] == 0.0


def test_cold_fallback_shape_includes_recent():
    for key in _COLD_SHAPE_KEYS:
        assert key in guard._COLD_FALLBACK
    assert isinstance(guard._COLD_FALLBACK["recent"], list)
    assert guard._COLD_FALLBACK["scenario"] is None
    assert guard._COLD_FALLBACK["resolver_state"] is None
    assert guard._COLD_FALLBACK["loop_learned"] is None


def test_api_learning_metrics_cold_path_returns_empty_recent(monkeypatch):
    _force_cold_patched(monkeypatch)
    resp = TestClient(app).get("/api/learning-metrics")
    assert resp.status_code == 200
    body = resp.json()
    assert body["recent_resolutions"] == []
    assert "no-store" in (resp.headers.get("cache-control") or "").lower()


def test_compute_learning_metrics_logs_missing_key(caplog):
    caplog.set_level(logging.WARNING, logger="internal.learning.routes")
    routes._compute_learning_metrics({})
    assert "engine_stats" in caplog.text


def test_api_learning_stats_cold_path_scenario_memory_is_null(monkeypatch):
    _force_cold_patched(monkeypatch)
    resp = TestClient(app).get("/api/learning/stats")
    assert resp.status_code == 200
    body = resp.json()
    data = body.get("data") if isinstance(body.get("data"), dict) else body
    assert data.get("scenario_memory") is None


def test_api_learning_metrics_warm_path_maps_recent_rows(monkeypatch):
    warm = {
        "engine_stats": {},
        "recent": [
            {
                "name": "SN64",
                "predicted_pct": 1.0,
                "actual_pct": 2.0,
                "correct": True,
                "statement": "graded",
            }
        ],
    }
    monkeypatch.setattr(routes, "_learning_snapshot", lambda: warm)
    resp = TestClient(app).get("/api/learning-metrics")
    assert resp.status_code == 200
    body = resp.json()
    assert body["recent_resolutions"] == [
        {
            "name": "SN64",
            "predicted_pct": 1.0,
            "actual_pct": 2.0,
            "correct": True,
            "statement": "graded",
        }
    ]
    assert "max-age=60" in (resp.headers.get("cache-control") or "").lower()
    assert "no-store" not in (resp.headers.get("cache-control") or "").lower()
