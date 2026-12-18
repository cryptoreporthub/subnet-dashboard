"""Phase 0 — learning loop health + ledger contract guard."""

from __future__ import annotations

import json
import asyncio
import time
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from internal.learning import loop_health
from internal.learning import routes
from internal.learning.loop_health import build_learning_loop_health
from server import app


@pytest.fixture(autouse=True)
def _reset_resolver_snapshot_caches():
    """Keep shared resolver snapshots isolated across health-contract tests."""
    lh_baseline = {"at": 0.0, "payload": None, "seq": -1}
    routes_baseline = {"at": 0.0, "payload": None}
    loop_health._RESOLVER_LIVENESS_CACHE.clear()
    loop_health._RESOLVER_LIVENESS_CACHE.update(lh_baseline)
    loop_health._RESOLVER_LIVENESS_BUILDING = False
    routes._RESOLVER_STATE_CACHE.clear()
    routes._RESOLVER_STATE_CACHE.update(routes_baseline)
    routes._RESOLVER_STATE_BUILDING = False
    yield
    loop_health._RESOLVER_LIVENESS_CACHE.clear()
    loop_health._RESOLVER_LIVENESS_CACHE.update(lh_baseline)
    loop_health._RESOLVER_LIVENESS_BUILDING = False
    routes._RESOLVER_STATE_CACHE.clear()
    routes._RESOLVER_STATE_CACHE.update(routes_baseline)
    routes._RESOLVER_STATE_BUILDING = False


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def _write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _seed_resolver_liveness(monkeypatch, *, fresh: bool = True, stale_seconds: float = 0.0):
    """Install a prediction_resolver tracker for loop_health registry lookup."""
    from internal.liveness import LivenessTracker

    tracker = LivenessTracker(name="prediction_resolver", interval_seconds=900, persist=False)
    if fresh:
        tracker.record_success(evidence={"resolved_now": 0})
        if stale_seconds > 0:
            tracker._last_success_epoch = time.time() - stale_seconds
    monkeypatch.setattr(
        "internal.liveness.get_tracker",
        lambda name: tracker if name == "prediction_resolver" else None,
    )
    # Pin registry to the seeded tracker so on-disk/CI volume truth cannot
    # leak a fresher prediction_resolver snapshot into _build_resolver_liveness_view.
    monkeypatch.setattr(
        "internal.liveness.build_liveness_registry",
        lambda probe_worker=False: {
            "trackers": {"prediction_resolver": tracker.snapshot()}
        },
    )
    return tracker


def test_api_learning_health_shape():
    client = TestClient(app)
    res = client.get("/api/learning/health")
    assert res.status_code == 200
    data = res.json()
    assert data["status"] in ("ok", "degraded", "stalled")
    for key in (
        "pending",
        "last_resolver_tick",
        "daily_pick",
        "ledger",
        "snapshot_age_seconds",
        "score_snapshot",
        "checked_at",
    ):
        assert key in data
    assert set(data["ledger"]) >= {"required", "present", "gap"}


def test_last_resolver_tick_compat_shim_preserves_legacy_contract(monkeypatch):
    view = {
        "at": "2099-01-01T00:00:00+00:00",
        "status": "ok",
        "lifecycle": "ticking",
        "warming": False,
        "refresh_minutes": 15,
        "worker_peer": {"alive": True},
        "last_success_at": "2099-01-01T00:00:00+00:00",
        "liveness": {"status": "ok"},
    }
    monkeypatch.setattr(loop_health, "_resolver_liveness_view", lambda: view)
    monkeypatch.setattr(loop_health, "inline_worker_expected", lambda: False)
    monkeypatch.setattr(loop_health, "split_worker_v2_enabled", lambda: False)
    monkeypatch.setattr(loop_health, "is_worker_mode", lambda: True)

    result = loop_health._last_resolver_tick(soul_path="/ignored/legacy/path")

    assert result["at"] == view["at"]
    assert result["ok"] is True
    assert result["running"] is True
    assert result["lifecycle"] == "ticking"
    assert result["warming"] is False
    assert result["refresh_minutes"] == 15
    assert result["worker_peer"] == {"alive": True}


def test_resolver_state_cross_process_keeps_active_running_state(monkeypatch):
    view = {
        "at": "2099-01-01T00:00:00+00:00",
        "status": "ok",
        "lifecycle": "ticking",
        "warming": False,
        "refresh_minutes": 15,
        "worker_peer": {"alive": True},
    }
    monkeypatch.setattr(loop_health, "_resolver_liveness_view", lambda: view)
    monkeypatch.setattr(loop_health, "inline_worker_expected", lambda: False)
    monkeypatch.setattr(loop_health, "split_worker_v2_enabled", lambda: False)
    monkeypatch.setattr(loop_health, "is_worker_mode", lambda: True)
    monkeypatch.setattr(
        routes,
        "get_prediction_resolver_scheduler_state",
        lambda: {"running": False, "last_run_at": None},
    )

    result = routes._resolver_state_cross_process()

    assert result["source"] == "volume"
    assert result["running"] is True
    assert result["last_run_at"] == view["at"]
    assert result["last_run_ok"] is True
    assert result["refresh_minutes"] == 15
    assert result["worker_peer"] == view["worker_peer"]


def test_resolver_state_cross_process_exposes_cycle_timing(monkeypatch):
    view = {
        "at": "2099-01-01T00:00:00+00:00",
        "status": "ok",
        "lifecycle": "ticking",
        "warming": False,
        "refresh_minutes": 15,
        "worker_peer": {"alive": True},
    }
    monkeypatch.setattr(loop_health, "_resolver_liveness_view", lambda: view)
    monkeypatch.setattr(loop_health, "inline_worker_expected", lambda: False)
    monkeypatch.setattr(loop_health, "split_worker_v2_enabled", lambda: False)
    monkeypatch.setattr(loop_health, "is_worker_mode", lambda: True)
    monkeypatch.setattr(
        routes,
        "get_prediction_resolver_scheduler_state",
        lambda: {"running": False, "last_run_at": None},
    )
    monkeypatch.setattr(
        "internal.store.soul_map_io.read_soul_map",
        lambda: {
            "prediction_resolver_scheduler": {
                "last_cycle": {
                    "stage_timing_ms": {
                        "resolve_due_ms": 12.5,
                        "total_cycle_ms": 20.0,
                    },
                    "gap_timing_ms": {
                        "buckets_ms": {
                            "preflight": 1.0,
                            "batch_bookkeeping": 2.0,
                            "closing": 3.0,
                        },
                        "complete": True,
                    },
                }
            }
        },
    )

    result = routes._resolver_state_cross_process()

    assert result["stage_timing_ms"]["resolve_due_ms"] == 12.5
    assert result["stage_timing_ms"]["total_cycle_ms"] == 20.0
    # Sibling fence: gap_timing_ms is a peer of stage_timing_ms, not nested.
    assert "gap_timing_ms" not in result["stage_timing_ms"]
    gap = result["gap_timing_ms"]
    assert isinstance(gap, dict)
    buckets = gap["buckets_ms"]
    assert buckets["preflight"] == 1.0
    assert buckets["batch_bookkeeping"] == 2.0
    assert buckets["closing"] == 3.0




def test_resolver_timeout_fallback_exposes_gap_timing_from_tick(monkeypatch):
    """Worker-tick fallback builder must also surface gap_timing_ms sibling."""
    routes._RESOLVER_STATE_CACHE["at"] = 0.0
    routes._RESOLVER_STATE_CACHE["payload"] = None

    monkeypatch.setattr(
        routes,
        "get_prediction_resolver_scheduler_state",
        lambda: {"running": False, "last_run_at": None, "lifecycle": "stopped"},
    )
    monkeypatch.setattr(
        "internal.learning.loop_health.cached_resolver_liveness_view",
        lambda allow_stale=False: {
            "at": "2099-01-01T00:00:00+00:00",
            "ok": True,
            "running": True,
            "refresh_minutes": 15,
            "worker_peer": {"alive": True},
            "stage_timing_ms": {"total_cycle_ms": 11.0},
            "gap_timing_ms": {
                "buckets_ms": {
                    "preflight": 0.5,
                    "batch_bookkeeping": 0.6,
                    "closing": 0.7,
                }
            },
        },
    )

    data = routes._resolver_timeout_fallback(error="timeout", executor_wait_ms=1.5)
    assert data["stage_timing_ms"]["total_cycle_ms"] == 11.0
    assert data["stage_timing_ms"]["executor_wait"] == 1.5
    assert "gap_timing_ms" not in data["stage_timing_ms"]
    buckets = data["gap_timing_ms"]["buckets_ms"]
    assert set(buckets) >= {"preflight", "batch_bookkeeping", "closing"}
    assert buckets["preflight"] == 0.5


def _seed_resolver_state_cache(payload):
    routes._RESOLVER_STATE_CACHE["at"] = time.monotonic() - 30
    routes._RESOLVER_STATE_CACHE["payload"] = dict(payload)


def test_resolver_endpoint_timeout_uses_recent_persisted_snapshot(monkeypatch):
    recent_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    _seed_resolver_state_cache(
        {
            "running": True,
            "lifecycle": "ticking",
            "last_run_at": recent_at,
            "last_run_ok": True,
            "refresh_minutes": 15,
            "worker_peer": {"alive": True},
            "source": "volume",
        }
    )
    monkeypatch.setattr(routes, "RESOLVER_STATE_TIMEOUT", 0.01)

    def _slow_snapshot():
        time.sleep(0.2)
        return {"source": "memory", "running": False}

    monkeypatch.setattr(routes, "_resolver_state_snapshot", _slow_snapshot)
    body = asyncio.run(routes.api_predictions_resolver_state())

    data = body["data"]
    assert body["status"] == "success"
    assert data["running"] is True
    assert data["source"] == "volume"
    assert data["fallback"] == "recent_persisted"
    assert data["availability"] == "degraded"
    assert data["fallback_age_seconds"] < 120
    assert data["error"] == "timeout"
    assert data["stage_timing_ms"]["executor_wait"] >= 0
    time.sleep(0.25)


def test_resolver_endpoint_timeout_marks_stale_persistence_unavailable(monkeypatch):
    stale_at = (datetime.now(timezone.utc).timestamp() - 3600)
    stale_iso = datetime.fromtimestamp(stale_at, timezone.utc).isoformat().replace("+00:00", "Z")
    _seed_resolver_state_cache(
        {
            "running": True,
            "lifecycle": "ticking",
            "last_run_at": stale_iso,
            "last_run_ok": True,
            "refresh_minutes": 15,
            "worker_peer": {"alive": True},
            "source": "volume",
        }
    )
    monkeypatch.setattr(routes, "RESOLVER_STATE_TIMEOUT", 0.01)
    monkeypatch.setattr(
        routes,
        "_resolver_state_snapshot",
        lambda: (time.sleep(0.2), {"source": "memory"})[1],
    )

    body = asyncio.run(routes.api_predictions_resolver_state())

    data = body["data"]
    assert data["availability"] == "unavailable"
    assert data["unavailable_reason"] == "persisted_state_stale"
    assert data["fallback"] == "process_memory"
    assert data["error"] == "timeout"
    time.sleep(0.25)


def test_resolver_endpoint_timeout_without_persisted_state_is_unavailable(monkeypatch):
    monkeypatch.setattr(routes, "RESOLVER_STATE_TIMEOUT", 0.01)
    monkeypatch.setattr(
        routes,
        "_resolver_state_snapshot",
        lambda: (time.sleep(0.2), {"source": "memory"})[1],
    )

    body = asyncio.run(routes.api_predictions_resolver_state())

    data = body["data"]
    assert data["availability"] == "unavailable"
    assert data["unavailable_reason"] == "persisted_state_absent"
    assert data["fallback"] == "process_memory"
    assert data["error"] == "timeout"
    time.sleep(0.25)


def test_resolver_endpoint_bare_get_preserves_shape(monkeypatch):
    monkeypatch.setattr(
        routes,
        "_resolver_state_snapshot",
        lambda: {
            "running": True,
            "lifecycle": "ticking",
            "last_run_at": "2026-09-01T12:00:00Z",
            "last_run_ok": True,
            "refresh_minutes": 15,
            "worker_peer": {"alive": True},
            "source": "volume",
        },
    )
    response = TestClient(app).get("/api/predictions/resolver")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "success"
    assert set(body["data"]) >= {
        "running",
        "lifecycle",
        "last_run_at",
        "last_run_ok",
        "refresh_minutes",
        "worker_peer",
        "source",
    }


def test_resolver_endpoint_normal_snapshot_marks_missing_persistence(monkeypatch):
    monkeypatch.setattr(
        routes,
        "_resolver_state_snapshot",
        lambda: {
            "running": False,
            "lifecycle": "stopped",
            "last_run_at": None,
            "refresh_minutes": 15,
            "worker_peer": {},
            "source": "memory",
        },
    )

    body = TestClient(app).get("/api/predictions/resolver").json()

    assert body["data"]["availability"] == "unavailable"
    assert body["data"]["unavailable_reason"] == "persisted_state_absent"



def test_web_failure_yields_to_persisted_worker_ok(monkeypatch):
    """DIT-02: web tracker failure must not hide persisted worker ok snapshot."""
    import internal.learning.loop_health as lh

    web_snap = {
        "status": "starved",
        "lifecycle": "running",
        "last_success_at": "2026-09-08T03:00:00Z",
        "last_event_at": "2026-09-08T03:05:00Z",
        "success_age_seconds": 600,
    }
    persisted = {
        "status": "ok",
        "lifecycle": "running",
        "last_success_at": "2026-09-08T03:00:00Z",
        "last_event_at": "2026-09-08T03:00:00Z",
        "success_age_seconds": 300,
    }

    class _FakeTracker:
        def snapshot(self):
            return dict(web_snap)

    monkeypatch.setattr(
        lh,
        "_worker_peer",
        lambda: {"alive": True, "expected": True, "peer": "inline_worker"},
    )
    monkeypatch.setattr(
        "internal.council.resolver_scheduler.get_prediction_resolver_scheduler_state",
        lambda: {"refresh_minutes": 15, "lifecycle": "running"},
    )
    monkeypatch.setattr("internal.liveness.get_tracker", lambda _name: _FakeTracker())
    monkeypatch.setattr(
        "internal.liveness.build_liveness_registry",
        lambda probe_worker=False: {"trackers": {"prediction_resolver": dict(persisted)}},
    )

    view = lh._build_resolver_liveness_view()
    assert view["status"] == "ok"
    assert view["liveness"]["status"] == "ok"


def test_stale_web_tracker_yields_to_fresher_persisted(monkeypatch):
    """Web tracker status=stale must yield to fresher persisted registry truth."""
    import internal.learning.loop_health as lh

    web_snap = {
        "status": "stale",
        "lifecycle": "stopped",
        "last_success_at": "2026-09-08T02:18:19Z",
        "last_event_at": "2026-09-08T02:18:19Z",
        "success_age_seconds": 7200,
    }
    persisted = {
        "status": "ok",
        "lifecycle": "stopped",
        "last_success_at": "2026-09-08T03:58:14Z",
        "last_event_at": "2026-09-08T03:58:14Z",
        "success_age_seconds": 120,
    }

    class _FakeTracker:
        def snapshot(self):
            return dict(web_snap)

    monkeypatch.setattr(
        lh,
        "_worker_peer",
        lambda: {"alive": True, "expected": True, "peer": "inline_worker"},
    )
    monkeypatch.setattr(
        "internal.council.resolver_scheduler.get_prediction_resolver_scheduler_state",
        lambda: {"refresh_minutes": 15, "lifecycle": "stopped"},
    )
    monkeypatch.setattr("internal.liveness.get_tracker", lambda _name: _FakeTracker())
    monkeypatch.setattr(
        "internal.liveness.build_liveness_registry",
        lambda probe_worker=False: {"trackers": {"prediction_resolver": dict(persisted)}},
    )

    view = lh._build_resolver_liveness_view()
    assert view["status"] == "ok"
    assert view["last_success_at"] == "2026-09-08T03:58:14Z"
    assert view["liveness"]["status"] == "ok"


def test_resolver_liveness_view_single_flight(monkeypatch):
    started = threading.Event()
    may_query_second = threading.Event()
    release = threading.Event()
    calls = {"n": 0}
    view = {
        "at": "2026-09-01T12:00:00Z",
        "lifecycle": "ticking",
        "warming": False,
        "refresh_minutes": 15,
        "worker_peer": {"alive": True},
        "liveness": {"status": "ok"},
        "status": "ok",
        "last_success_at": "2026-09-01T12:00:00Z",
        "success_age_seconds": 0,
        "stage_timing_ms": {"persistence": 1.0, "peer_access": 1.0},
    }

    def _slow_build():
        calls["n"] += 1
        started.set()
        assert may_query_second.wait(timeout=2)
        release.wait(timeout=2)
        return view

    monkeypatch.setattr(loop_health, "_build_resolver_liveness_view", _slow_build)
    thread = threading.Thread(target=loop_health._resolver_liveness_view)
    thread.start()
    assert started.wait(timeout=1)
    may_query_second.set()
    second = loop_health._resolver_liveness_view()
    release.set()
    thread.join(timeout=2)

    assert calls["n"] == 1
    assert second["status"] == "unavailable"


def test_resolver_single_flight_waiter_not_invalidated_cache(monkeypatch):
    """Waiter during build must not return seq-invalidated snapshot."""
    from internal import liveness

    started = threading.Event()
    may_invalidate = threading.Event()
    release = threading.Event()
    view = {
        "at": "2026-09-01T12:00:00Z",
        "lifecycle": "ticking",
        "warming": False,
        "refresh_minutes": 15,
        "worker_peer": {},
        "liveness": {"status": "stale"},
        "status": "stale",
        "last_success_at": "2026-09-01T12:00:00Z",
        "success_age_seconds": 9999,
        "stage_timing_ms": {},
    }
    seq = liveness.write_seq("prediction_resolver")
    loop_health._RESOLVER_LIVENESS_CACHE["at"] = time.monotonic()
    loop_health._RESOLVER_LIVENESS_CACHE["payload"] = dict(view)
    loop_health._RESOLVER_LIVENESS_CACHE["seq"] = seq - 1

    def _slow_build():
        started.set()
        assert may_invalidate.wait(timeout=2)
        release.wait(timeout=2)
        return dict(view)

    monkeypatch.setattr(loop_health, "_build_resolver_liveness_view", _slow_build)
    monkeypatch.setitem(liveness._REGISTRY, "prediction_resolver", None)
    tracker = liveness.LivenessTracker("prediction_resolver", 60, persist=False)

    builder_out: list = []

    def _run_builder():
        builder_out.append(loop_health._resolver_liveness_view())

    builder = threading.Thread(target=_run_builder)
    builder.start()
    assert started.wait(timeout=1)
    may_invalidate.set()
    tracker.record_success({"noop": True})
    waiter = loop_health._resolver_liveness_view()
    release.set()
    builder.join(timeout=2)

    assert waiter["status"] == "unavailable"
    assert builder_out[0]["status"] == "unavailable"


def test_failed_persist_still_advances_write_seq(monkeypatch, tmp_path):
    import internal.store.soul_map_io as smio
    from internal import liveness

    target = tmp_path / "soul_map.json"
    monkeypatch.setattr(smio, "_resolve_path", lambda path=None: str(target))

    def _boom(*_a, **_k):
        raise OSError("persist failed")

    monkeypatch.setattr("internal.liveness.write_soul_map", _boom)
    t = liveness.LivenessTracker("persist-fail-test", 60, persist=True)
    t.record_failure("disk")
    assert liveness.write_seq("persist-fail-test") == 1


def test_failed_persist_invalidates_cached_ok_view(monkeypatch, tmp_path):
    import internal.store.soul_map_io as smio
    from internal import liveness

    target = tmp_path / "soul_map.json"
    monkeypatch.setattr(smio, "_resolve_path", lambda path=None: str(target))
    ok_view = {
        "status": "ok",
        "last_success_at": "2099-01-01T00:00:00Z",
        "lifecycle": "ticking",
        "warming": False,
        "refresh_minutes": 15,
        "worker_peer": {},
        "liveness": {"status": "ok"},
        "success_age_seconds": 0,
        "stage_timing_ms": {},
    }
    seq = liveness.write_seq("prediction_resolver")
    loop_health._RESOLVER_LIVENESS_CACHE["at"] = time.monotonic()
    loop_health._RESOLVER_LIVENESS_CACHE["payload"] = dict(ok_view)
    loop_health._RESOLVER_LIVENESS_CACHE["seq"] = seq

    def _boom(*_a, **_k):
        raise OSError("persist failed")

    monkeypatch.setattr("internal.liveness.write_soul_map", _boom)
    t = liveness.LivenessTracker("prediction_resolver", 60, persist=True)
    t.record_failure("disk")
    cached = loop_health._cached_resolver_liveness_view()
    assert cached is None


def test_build_after_seq_change_returns_unavailable(monkeypatch):
    from internal import liveness

    view = {"status": "stale", "last_success_at": "2026-01-01T00:00:00Z", "lifecycle": "ticking"}
    started = threading.Event()
    release = threading.Event()
    may_invalidate = threading.Event()

    def _slow_build_with_handshake():
        started.set()
        assert may_invalidate.wait(timeout=2)
        release.wait(timeout=2)
        return dict(view)

    monkeypatch.setattr(loop_health, "_build_resolver_liveness_view", _slow_build_with_handshake)
    monkeypatch.setitem(liveness._REGISTRY, "prediction_resolver", None)
    tracker = liveness.LivenessTracker("prediction_resolver", 60, persist=False)
    builder = threading.Thread(target=loop_health._resolver_liveness_view)
    builder.start()
    assert started.wait(timeout=1)
    may_invalidate.set()
    tracker.record_success({"noop": True})
    built = loop_health._resolver_liveness_view()
    release.set()
    builder.join(timeout=2)
    assert built["status"] == "unavailable"


def test_resolver_cache_drops_after_in_process_tick_write(monkeypatch):
    from internal import liveness

    views = iter([{"status": "unavailable"}, {"status": "ok"}])
    monkeypatch.setattr(loop_health, "_build_resolver_liveness_view", lambda: next(views))
    monkeypatch.setitem(liveness._REGISTRY, "prediction_resolver", None)
    tracker = liveness.LivenessTracker("prediction_resolver", 60, persist=False)

    assert loop_health._resolver_liveness_view()["status"] == "unavailable"
    tracker.record_success({"noop": True})
    assert loop_health._resolver_liveness_view()["status"] == "ok"


def test_resolver_cache_kept_after_write_to_other_tracker(monkeypatch):
    from internal import liveness

    views = iter([{"status": "unavailable"}, {"status": "ok"}])
    monkeypatch.setattr(loop_health, "_build_resolver_liveness_view", lambda: next(views))
    monkeypatch.setitem(liveness._REGISTRY, "prediction_resolver", None)
    monkeypatch.setitem(liveness._REGISTRY, "unrelated_control_tracker", None)
    liveness.LivenessTracker("prediction_resolver", 60, persist=False)
    other = liveness.LivenessTracker("unrelated_control_tracker", 60, persist=False)

    assert loop_health._resolver_liveness_view()["status"] == "unavailable"
    other.record_success({"noop": True})
    assert loop_health._resolver_liveness_view()["status"] == "unavailable"


def test_published_long_without_ledger_is_stalled(tmp_path, monkeypatch):
    daily = tmp_path / "daily_picks.json"
    preds = tmp_path / "predictions.json"
    _write_json(
        daily,
        [
            {
                "date": _today(),
                "action": "long",
                "pick": {"netuid": 58, "subnet": {"netuid": 58, "name": "Test"}},
            }
        ],
    )
    _write_json(preds, {"predictions": [], "resolved": [], "stats": {"pending": 0}})
    _seed_resolver_liveness(monkeypatch)
    report = build_learning_loop_health(
        daily_picks_path=str(daily),
        predictions_path=str(preds),
        soul_path=str(tmp_path / "missing_soul.json"),
    )
    assert report["ledger"]["required"] is True
    assert report["ledger"]["gap"] is True
    assert report["status"] == "stalled"


def test_hold_day_does_not_require_ledger(tmp_path, monkeypatch):
    daily = tmp_path / "daily_picks.json"
    preds = tmp_path / "predictions.json"
    _write_json(
        daily,
        [
            {
                "date": _today(),
                "action": "HOLD",
                "pick": None,
                "candidate": {"netuid": 36, "final_confidence": 0.35},
                "reason": "below gate",
            }
        ],
    )
    _write_json(preds, {"predictions": [], "resolved": [], "stats": {"pending": 0}})
    _seed_resolver_liveness(monkeypatch)
    report = build_learning_loop_health(
        daily_picks_path=str(daily),
        predictions_path=str(preds),
        soul_path=str(tmp_path / "missing_soul.json"),
    )
    assert report["ledger"]["required"] is False
    assert report["ledger"]["gap"] is False
    assert report["status"] == "ok"


def test_published_long_with_day_row_ok(tmp_path, monkeypatch):
    daily = tmp_path / "daily_picks.json"
    preds = tmp_path / "predictions.json"
    _write_json(
        daily,
        [
            {
                "date": _today(),
                "action": "BUY",
                "pick": {"subnet": {"netuid": 12, "name": "SN12"}},
            }
        ],
    )
    _write_json(
        preds,
        {
            "predictions": [
                {
                    "netuid": 12,
                    "horizon_type": "day",
                    "status": "pending",
                    # pick_date is the day-pick key (loop_health now gates by it).
                    "pick_date": _today(),
                    "created_at": f"{_today()}T07:00:00Z",
                },
            ],
            "resolved": [],
            "stats": {"pending": 1},
        },
    )
    _seed_resolver_liveness(monkeypatch)
    report = build_learning_loop_health(
        daily_picks_path=str(daily),
        predictions_path=str(preds),
        soul_path=str(tmp_path / "missing_soul.json"),
    )
    assert report["ledger"]["required"] is True
    assert report["ledger"]["present"] is True
    assert report["ledger"]["gap"] is False
    assert report["status"] == "ok"
    assert report["pending"] == 1


def test_published_long_with_only_stale_row_is_gap(tmp_path, monkeypatch):
    """MED on #1748: today's published day pick whose ledger holds only a
    YESTERDAY day row for the netuid must report ledger.gap True (the same
    pick_date-keyed presence ledger_heal uses), not mask the gap with the
    stale row the way an un-keyed any-day-row check would."""
    daily = tmp_path / "daily_picks.json"
    preds = tmp_path / "predictions.json"
    _write_json(
        daily,
        [
            {
                "date": _today(),
                "action": "BUY",
                "pick": {"subnet": {"netuid": 12, "name": "SN12"}},
            }
        ],
    )
    stale_date = (
        datetime.now(timezone.utc) - timedelta(days=1)
    ).date().isoformat()
    _write_json(
        preds,
        {
            "predictions": [
                {
                    "netuid": 12,
                    "horizon_type": "day",
                    "status": "pending",
                    "pick_date": stale_date,
                    "created_at": f"{stale_date}T07:00:00Z",
                },
            ],
            "resolved": [],
            "stats": {"pending": 1},
        },
    )
    _seed_resolver_liveness(monkeypatch)
    report = build_learning_loop_health(
        daily_picks_path=str(daily),
        predictions_path=str(preds),
        soul_path=str(tmp_path / "missing_soul.json"),
    )
    assert report["ledger"]["required"] is True
    assert report["ledger"]["present"] is False
    assert report["ledger"]["gap"] is True
    assert report["status"] == "stalled"


def test_day_ledger_present_normalizes_iso_pick_date():
    """P2 on #1748: _day_ledger_present treats a full ISO timestamp pick_date
    the same as the date-only day key (pick_date[:10]), so a caller forwarding
    created_at's timestamp still matches today's row."""
    data = {
        "predictions": [
            {
                "netuid": 12,
                "horizon_type": "day",
                "status": "pending",
                "pick_date": _today(),
                "created_at": f"{_today()}T07:00:00Z",
            }
        ],
        "resolved": [],
    }
    from internal.learning.loop_health import _day_ledger_present

    assert _day_ledger_present(12, data, pick_date=f"{_today()}T12:34:56Z") is True
    stale = (datetime.now(timezone.utc) - timedelta(days=1)).date().isoformat()
    assert _day_ledger_present(12, data, pick_date=f"{stale}T07:00:00Z") is False
    # B4b on #1748: empty/whitespace pick_date must fall back to the None
    # conservative path (a today row satisfies presence), not the "" sentinel
    # that would gate today's presence off.
    assert _day_ledger_present(12, data, pick_date="") is True
    assert _day_ledger_present(12, data, pick_date="   ") is True


def test_day_ledger_present_ignores_duplicate_rows_in_resolved():
    """B3 on #1748: a retired T=0 duplicate in resolved (outcome/status
    'duplicate') must NOT satisfy day-ledger presence, or it masks a missing
    day pick in both loop_health and ledger_heal."""
    from internal.learning.loop_health import _day_ledger_present

    data = {
        "predictions": [],
        "resolved": [
            {
                "netuid": 12,
                "horizon_type": "day",
                "status": "duplicate",
                "outcome": "duplicate",
                "pick_date": _today(),
                "created_at": f"{_today()}T07:00:00Z",
            }
        ],
    }
    assert _day_ledger_present(12, data, pick_date=_today()) is False, (
        "an already-marked duplicate must not mask a missing day pick"
    )


def test_inline_worker_alive_shows_resolver_status_ok(tmp_path, monkeypatch):
    """Web process must see fresh resolver tracker status when worker is alive."""
    monkeypatch.setenv("INLINE_WORKER", "1")
    monkeypatch.setenv("RUN_MODE", "web")
    daily = tmp_path / "daily_picks.json"
    preds = tmp_path / "predictions.json"
    soul = tmp_path / "soul_map.json"
    tick = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    _write_json(daily, [{"date": _today(), "action": "HOLD", "pick": None}])
    _write_json(preds, {"predictions": [], "resolved": [], "stats": {"pending": 0}})
    _seed_resolver_liveness(monkeypatch)
    monkeypatch.setattr("internal.worker_heartbeat.is_alive", lambda max_age_seconds=180: True)
    monkeypatch.setattr(
        "internal.worker_heartbeat.read_heartbeat",
        lambda: {"ts": tick, "run_mode": "worker"},
    )
    report = build_learning_loop_health(
        daily_picks_path=str(daily),
        predictions_path=str(preds),
        soul_path=str(soul),
    )
    assert report["resolver"]["status"] == "ok"
    assert report["resolver"]["last_success_at"] is not None
    assert report["worker_peer"]["alive"] is True
    assert report["status"] == "ok"


def test_inline_worker_alive_stale_tick_shows_resolver_not_ok(tmp_path, monkeypatch):
    """Stale tracker success must not read ok just because worker heartbeat is alive."""
    from datetime import timedelta

    monkeypatch.setenv("INLINE_WORKER", "1")
    monkeypatch.setenv("RUN_MODE", "web")
    daily = tmp_path / "daily_picks.json"
    preds = tmp_path / "predictions.json"
    soul = tmp_path / "soul_map.json"
    now = datetime.now(timezone.utc)
    old_tick = (now - timedelta(hours=3)).isoformat().replace("+00:00", "Z")
    fresh_hb = now.isoformat().replace("+00:00", "Z")
    _write_json(daily, [{"date": _today(), "action": "HOLD", "pick": None}])
    _write_json(preds, {"predictions": [], "resolved": [], "stats": {"pending": 0}})
    _seed_resolver_liveness(monkeypatch, stale_seconds=3 * 3600)
    monkeypatch.setattr("internal.worker_heartbeat.is_alive", lambda max_age_seconds=180: True)
    monkeypatch.setattr(
        "internal.worker_heartbeat.read_heartbeat",
        lambda: {"ts": fresh_hb, "run_mode": "worker"},
    )
    report = build_learning_loop_health(
        daily_picks_path=str(daily),
        predictions_path=str(preds),
        soul_path=str(soul),
    )
    assert report["resolver"]["status"] == "stale"
    assert report["worker_peer"]["alive"] is True


def test_young_pending_not_stalled_without_watchdog(tmp_path, monkeypatch):
    from datetime import timedelta

    monkeypatch.setenv("INLINE_WORKER", "0")
    daily = tmp_path / "daily_picks.json"
    preds = tmp_path / "predictions.json"
    now = datetime.now(timezone.utc)
    future = (now + timedelta(hours=12)).isoformat().replace("+00:00", "Z")
    created = now.isoformat().replace("+00:00", "Z")
    _write_json(daily, [{"date": _today(), "action": "HOLD", "pick": None}])
    _write_json(
        preds,
        {
            "predictions": [
                {
                    "id": "p1",
                    "netuid": 5,
                    "horizon_type": "hour",
                    "horizon_hours": 24,
                    "created_at": created,
                    "resolve_at": future,
                },
            ],
            "resolved": [],
            "stats": {"pending": 1},
        },
    )
    _seed_resolver_liveness(monkeypatch)
    report = build_learning_loop_health(
        daily_picks_path=str(daily),
        predictions_path=str(preds),
        soul_path=str(tmp_path / "missing_soul.json"),
    )
    assert report["pending"] == 1
    assert report["watchdog"].get("warning") is not True
    assert report["status"] == "ok"


def test_restart_with_stale_tick_degraded_not_stalled(tmp_path, monkeypatch):
    from datetime import timedelta

    monkeypatch.setenv("INLINE_WORKER", "1")
    monkeypatch.setenv("RUN_MODE", "web")
    daily = tmp_path / "daily_picks.json"
    preds = tmp_path / "predictions.json"
    soul = tmp_path / "soul_map.json"
    now = datetime.now(timezone.utc)
    old_tick = (now - timedelta(hours=3)).isoformat().replace("+00:00", "Z")
    fresh_hb = now.isoformat().replace("+00:00", "Z")
    created = now.isoformat().replace("+00:00", "Z")
    future = (now + timedelta(hours=12)).isoformat().replace("+00:00", "Z")
    _write_json(daily, [{"date": _today(), "action": "HOLD", "pick": None}])
    _write_json(
        preds,
        {
            "predictions": [
                {
                    "id": "p1",
                    "netuid": 5,
                    "horizon_type": "hour",
                    "horizon_hours": 24,
                    "created_at": created,
                    "resolve_at": future,
                },
            ],
            "resolved": [],
            "stats": {"pending": 1},
        },
    )
    _seed_resolver_liveness(monkeypatch, stale_seconds=3 * 3600)
    monkeypatch.setattr("internal.worker_heartbeat.is_alive", lambda max_age_seconds=180: True)
    monkeypatch.setattr(
        "internal.worker_heartbeat.read_heartbeat",
        lambda: {"ts": fresh_hb, "run_mode": "worker"},
    )
    report = build_learning_loop_health(
        daily_picks_path=str(daily),
        predictions_path=str(preds),
        soul_path=str(soul),
    )
    assert report["status"] == "degraded"
    assert report["watchdog"].get("warning") is not True


def test_snapshot_age_from_soul_map_when_file_missing(tmp_path, monkeypatch):
    """Worker may log cycle to soul_map before score_snapshots.json flush."""
    soul = tmp_path / "soul_map.json"
    snap = tmp_path / "score_snapshots.json"
    tick = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    _write_json(
        soul,
        {
            "score_snapshot_scheduler": {
                "last_cycle": {"run_at": tick, "ok": True, "snapshots_written": 3},
            }
        },
    )
    daily = tmp_path / "daily_picks.json"
    preds = tmp_path / "predictions.json"
    _write_json(daily, [{"date": _today(), "action": "HOLD", "pick": None}])
    _write_json(preds, {"predictions": [], "resolved": [], "stats": {"pending": 0}})
    _seed_resolver_liveness(monkeypatch)
    report = build_learning_loop_health(
        daily_picks_path=str(daily),
        predictions_path=str(preds),
        snapshots_path=str(snap),
        soul_path=str(soul),
    )
    assert report["snapshot_age_seconds"] is not None
    assert report["snapshot_age_seconds"] < 120.0
    meta = report["score_snapshot"]
    assert meta["file_present"] is False
    assert meta["last_cycle"].get("run_at") == tick


def test_snapshot_stale_degraded_not_stalled(tmp_path, monkeypatch):
    """Worker alive past grace with no snapshot file → degraded, not stalled."""
    from datetime import timedelta

    monkeypatch.setenv("INLINE_WORKER", "1")
    monkeypatch.setenv("RUN_MODE", "web")
    monkeypatch.setenv("LEARNING_SNAPSHOT_BOOT_GRACE_SECONDS", "60")
    monkeypatch.setenv("LEARNING_SNAPSHOT_STALE_SECONDS", "120")
    daily = tmp_path / "daily_picks.json"
    preds = tmp_path / "predictions.json"
    soul = tmp_path / "soul_map.json"
    snap = tmp_path / "score_snapshots.json"
    now = datetime.now(timezone.utc)
    tick = now.isoformat().replace("+00:00", "Z")
    old_hb = (now - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    _write_json(daily, [{"date": _today(), "action": "HOLD", "pick": None}])
    _write_json(preds, {"predictions": [], "resolved": [], "stats": {"pending": 0}})
    _write_json(soul, {"score_snapshot_scheduler": {"last_cycle": {}}})
    _seed_resolver_liveness(monkeypatch)
    monkeypatch.setattr("internal.worker_heartbeat.is_alive", lambda max_age_seconds=180: True)
    monkeypatch.setattr(
        "internal.worker_heartbeat.read_heartbeat",
        lambda: {"ts": old_hb, "run_mode": "worker"},
    )
    monkeypatch.setattr(
        "internal.council.score_snapshots._enabled",
        lambda: True,
    )
    report = build_learning_loop_health(
        daily_picks_path=str(daily),
        predictions_path=str(preds),
        snapshots_path=str(snap),
        soul_path=str(soul),
    )
    assert report["status"] == "degraded"
    assert report["snapshot_age_seconds"] is None


def test_self_learning_not_started_from_boot_or_server():
    """LB-8 quarantine: message_intel SelfLearning must stay off prod hot path."""
    boot = Path("internal/background_boot.py").read_text(encoding="utf-8")
    server = Path("server.py").read_text(encoding="utf-8")
    assert "start_background_learning" not in boot
    assert "start_background_learning" not in server
    assert "SelfLearning" not in server
