"""GET paths must not stamp scenario_memory.json (#1652 PR 1)."""

from __future__ import annotations

import json
import os

import pytest
from fastapi.testclient import TestClient

import internal.council.scenario_memory as scenario_memory
import internal.learning.predictions_store as predictions_store
import internal.learning.routes as routes
import internal.learning.scenario_outcomes as scenario_outcomes
import internal.snapshot_guard as guard
from server import app


def _setup(monkeypatch, tmp_path):
    scen = tmp_path / "scenario_memory.json"
    pred = tmp_path / "predictions.json"
    monkeypatch.setattr(scenario_memory, "SCENARIO_MEMORY_PATH", str(scen))
    monkeypatch.setattr(predictions_store, "PREDICTIONS_PATH", str(pred))
    pending = scenario_memory.add_scenario(
        "Chutes", {"netuid": 64}, outcome=None, regime="bull"
    )
    predictions_store.save_predictions(
        {
            "predictions": [],
            "resolved": [
                {
                    "id": "pred_get_ro",
                    "name": "Chutes",
                    "netuid": 64,
                    "scenario_id": pending["id"],
                    "correct": True,
                    "status": "resolved",
                }
            ],
            "stats": {"total": 1, "correct": 1, "wrong": 0, "pending": 0},
        }
    )
    lock = str(scen) + ".lock"
    if os.path.exists(lock):
        os.remove(lock)
    return scen, pending


def _reset_caches():
    routes._learning_snapshot_cache["at"] = 0.0
    routes._learning_snapshot_cache["data"] = None
    guard._LAST_GOOD.update(at=0.0, data=None, cold=True)


@pytest.fixture(autouse=True)
def _restore_learning_caches():
    _reset_caches()
    yield
    _reset_caches()


def _stat(path):
    st = os.stat(path)
    return path.read_bytes(), st.st_ino, st.st_mtime_ns


def test_learning_gets_do_not_write_scenario_memory(monkeypatch, tmp_path):
    monkeypatch.setenv("RUN_MODE", "web")
    monkeypatch.setenv("BACKGROUND_ON_WEB", "off")
    scen, pending = _setup(monkeypatch, tmp_path)
    calls = []

    def wrap(name, fn):
        def _inner(*args, **kwargs):
            calls.append(name)
            return fn(*args, **kwargs)

        return _inner

    monkeypatch.setattr(
        scenario_outcomes,
        "backfill_scenario_outcomes_from_predictions",
        wrap("backfill", scenario_outcomes.backfill_scenario_outcomes_from_predictions),
    )
    monkeypatch.setattr(
        scenario_memory, "apply_stamps", wrap("apply_stamps", scenario_memory.apply_stamps)
    )
    monkeypatch.setattr(scenario_memory, "_save", wrap("_save", scenario_memory._save))
    client = TestClient(app)
    for path in (
        "/api/scenario-memory",
        "/api/learning/stats",
        "/api/learning-metrics",
        "/api/learning/health",
    ):
        _reset_caches()
        before = _stat(scen)
        lock = str(scen) + ".lock"
        existed = os.path.exists(lock)
        resp = client.get(path)
        assert resp.status_code == 200, path
        after = _stat(scen)
        assert after == before, path
        assert os.path.exists(lock) == existed, path
        stored = json.loads(scen.read_text())["scenarios"][0]
        assert stored["id"] == pending["id"]
        assert stored.get("outcome") is None
        assert (stored.get("metadata") or {}).get("prediction_id") in (None, pending.get("metadata", {}).get("prediction_id"))
    assert "backfill" not in calls
    assert "apply_stamps" not in calls
    assert "_save" not in calls


def test_scenario_memory_get_ok_and_stats_nested_pending(monkeypatch, tmp_path):
    monkeypatch.setenv("RUN_MODE", "web")
    monkeypatch.setenv("BACKGROUND_ON_WEB", "off")
    _setup(monkeypatch, tmp_path)
    _reset_caches()
    client = TestClient(app)
    mem = client.get("/api/scenario-memory")
    assert mem.status_code == 200
    body = mem.json()
    assert body["status"] == "ok"
    assert set(body) >= {"status", "scenarios", "regimes", "stats", "meta"}
    assert len(body["scenarios"]) == 1
    assert body["scenarios"][0]["outcome"] is None
    assert body["stats"]["total"] == 1
    assert body["stats"]["by_regime"]["bull"] == 1
    _reset_caches()
    stats = client.get("/api/learning/stats")
    assert stats.status_code == 200
    sm = (stats.json().get("data") or {}).get("scenario_memory") or {}
    assert sm.get("scenario_count") == 1
    assert sm.get("outcomes_resolved") == 0
    assert sm.get("outcomes_pending") == 1
    assert sm.get("unresolvable_count") == 0
    assert sm.get("last_scenario") == "Chutes"
    assert sm.get("last_outcome") is None
    pinned = scenario_outcomes.scenario_outcome_stats()
    assert pinned["scenario_count"] == 1
    assert pinned["outcomes_resolved"] == 0
    assert pinned["outcomes_pending"] == 1
    assert pinned["unresolvable_count"] == 0
    assert pinned["last_scenario"] == "Chutes"
    assert pinned["last_outcome"] is None
    assert "backfill_last_tick" in sm
    assert "backfill_stale" in sm
