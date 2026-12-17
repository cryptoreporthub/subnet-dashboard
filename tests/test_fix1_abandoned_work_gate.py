"""Fix 1 regression tests: bounded abandoned-work lease on heavy_job_gate."""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Dict

import pytest

from internal import heavy_job_gate
from internal.council import resolver_scheduler, score_snapshots as snaps, weights as council_weights
from internal.pump import scheduler as pump_scheduler
from internal.pump import state as pump_state


@pytest.fixture(autouse=True)
def _clean_heavy_job_gate():
    heavy_job_gate.reset_for_tests()
    yield
    heavy_job_gate.reset_for_tests()


@pytest.fixture
def isolated_paths(tmp_path, monkeypatch, liveness_real_soul_map):
    soul = tmp_path / "soul_map.json"
    soul.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(council_weights, "SOUL_MAP_PATH", str(soul))
    monkeypatch.setattr(resolver_scheduler, "SOUL_MAP_PATH", str(soul))
    monkeypatch.setattr(snaps, "SCORE_SNAPSHOTS_PATH", str(tmp_path / "score_snapshots.json"))
    monkeypatch.setattr("internal.pump.constants.STATE_PATH", str(tmp_path / "pump_ladder.json"))
    monkeypatch.setattr("internal.pump.scheduler._persist_scheduler_meta", lambda *a, **k: None)
    return tmp_path


def test_abandoned_resolver_causes_pump_and_score_snapshot_to_skip(
    monkeypatch, isolated_paths
):
    """Case 1: Abandoned resolver future still running -> pump and score snapshot skip with abandoned_work_running."""
    started = threading.Event()
    release = threading.Event()

    def _blocked_cycle(self) -> Dict[str, Any]:
        started.set()
        release.wait(timeout=5.0)
        return {"ok": True, "resolved_now": 0, "expired_now": 0, "pending": 0}

    monkeypatch.setattr(resolver_scheduler, "RESOLVER_FIRST_TICK_TIMEOUT_SECONDS", 0.08)
    monkeypatch.setattr(resolver_scheduler, "RESOLVER_CYCLE_TIMEOUT_SECONDS", 0.08)
    monkeypatch.setattr(
        resolver_scheduler.PredictionResolverScheduler,
        "_run_refresh_cycle",
        _blocked_cycle,
    )

    res_sched = resolver_scheduler.PredictionResolverScheduler(refresh_minutes=10)
    res_sched._active = True
    res_sched._first_tick_pending = True
    monkeypatch.setattr(res_sched, "_schedule_next", lambda *a, **k: None)
    monkeypatch.setattr(res_sched, "_persist_lifecycle_state", lambda: None)

    pump_sched = pump_scheduler.PumpLadderScheduler(refresh_minutes=20)
    pump_sched._active = True
    monkeypatch.setattr(pump_sched, "_schedule_next", lambda *a, **k: None)

    snap_sched = snaps.ScoreSnapshotScheduler(refresh_minutes=15)
    snap_sched._active = True
    monkeypatch.setattr(snap_sched, "_schedule_tick", lambda *a, **k: None)

    try:
        # Increase lease via monkeypatch of timeout budget so it stays within lease during assertions.
        monkeypatch.setattr(resolver_scheduler, "RESOLVER_FIRST_TICK_TIMEOUT_SECONDS", 0.15)
        monkeypatch.setattr(resolver_scheduler, "RESOLVER_CYCLE_TIMEOUT_SECONDS", 0.15)
        timeout_res = res_sched._tick(sync_manual=True)
        assert started.wait(timeout=2.0)
        assert "cycle_timeout" in str(timeout_res.get("error") or "")
        assert res_sched._get_abandoned_live() == 1
        assert heavy_job_gate.has_active_abandoned_work() is True

        # Now pump and score_snapshot must skip with abandoned_work_running.
        pump_res = pump_sched._tick()
        assert pump_res.get("skipped") == "abandoned_work_running"
        assert pump_res.get("ok") is False

        snap_res = snap_sched._tick(reschedule=False)
        assert snap_res.get("skipped") == "abandoned_work_running"
        assert snap_res.get("ok") is False
    finally:
        release.set()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and res_sched._get_abandoned_live() != 0:
            time.sleep(0.01)


def test_abandoned_future_finishes_resets_count_and_allows_next_heavy_job(
    monkeypatch, isolated_paths
):
    """Case 2: Abandoned thread/future finishes -> _abandoned_live drops to 0 and next heavy job runs."""
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def _blocked_cycle(self) -> Dict[str, Any]:
        started.set()
        release.wait(timeout=5.0)
        finished.set()
        return {"ok": True, "resolved_now": 0, "expired_now": 0, "pending": 0}

    monkeypatch.setattr(resolver_scheduler, "RESOLVER_FIRST_TICK_TIMEOUT_SECONDS", 0.2)
    monkeypatch.setattr(resolver_scheduler, "RESOLVER_CYCLE_TIMEOUT_SECONDS", 0.2)
    monkeypatch.setattr(
        resolver_scheduler.PredictionResolverScheduler,
        "_run_refresh_cycle",
        _blocked_cycle,
    )

    res_sched = resolver_scheduler.PredictionResolverScheduler(refresh_minutes=10)
    res_sched._active = True
    res_sched._first_tick_pending = True
    monkeypatch.setattr(res_sched, "_schedule_next", lambda *a, **k: None)
    monkeypatch.setattr(res_sched, "_persist_lifecycle_state", lambda: None)

    try:
        res_sched._tick(sync_manual=True)
        assert started.wait(timeout=2.0)
        assert res_sched._get_abandoned_live() == 1
        assert heavy_job_gate.has_active_abandoned_work() is True

        # Unblock the abandoned future and wait for it to complete.
        release.set()
        assert finished.wait(timeout=2.0)

        # Poll briefly for future done callback + thread exit.
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and res_sched._get_abandoned_live() != 0:
            time.sleep(0.01)
        assert res_sched._get_abandoned_live() == 0
        assert res_sched._abandoned_live == 0
        assert heavy_job_gate.has_active_abandoned_work() is False

        # Next heavy job must acquire immediately.
        with heavy_job_gate.heavy_job_slot("next_job") as acquired:
            assert acquired is True
    finally:
        release.set()


def test_stalled_pump_body_blocks_overlapping_signal_fetch_and_heavy_jobs(
    monkeypatch, isolated_paths
):
    """Case 3: Stalled pump body -> no overlapping signal fetch (_fetch_thread_lock) + abandoned gate skips."""
    fetch_started = threading.Event()
    release_fetch = threading.Event()
    fetch_calls = 0
    fetch_calls_lock = threading.Lock()

    def _slow_fetch():
        nonlocal fetch_calls
        with fetch_calls_lock:
            fetch_calls += 1
        fetch_started.set()
        release_fetch.wait(timeout=5.0)
        return []

    monkeypatch.setattr(pump_state, "fetch_all_subnet_signals", _slow_fetch)
    monkeypatch.setattr(pump_scheduler, "PUMP_LADDER_BODY_STALL_SECONDS", 0.25)
    monkeypatch.setenv("PUMP_SIGNAL_FETCH_TIMEOUT_SECONDS", "5")

    pump_sched = pump_scheduler.PumpLadderScheduler(refresh_minutes=20)
    pump_sched._active = True
    monkeypatch.setattr(pump_sched, "_schedule_next", lambda *a, **k: None)

    try:
        stalled = pump_sched._tick()
        assert fetch_started.wait(timeout=2.0)
        assert stalled.get("error") == "tick_body_stalled"
        assert heavy_job_gate.has_active_abandoned_work() is True

        # 1) Another pump tick skips at heavy_job_slot with abandoned_work_running.
        second_tick = pump_sched._tick()
        assert second_tick.get("skipped") == "abandoned_work_running"

        # 2) Even if someone calls _fetch_signal_rows_with_timeout directly, _fetch_thread_lock
        # refuses to start a second concurrent fetch while the stalled one is alive.
        direct_rows = pump_state._fetch_signal_rows_with_timeout()
        assert direct_rows == []
        with fetch_calls_lock:
            assert fetch_calls == 1
    finally:
        release_fetch.set()
        # Wait for daemon fetch + body threads to exit so they don't leak into later tests.
        with pump_state._fetch_thread_lock:
            ft = pump_state._fetch_thread
        if ft is not None:
            ft.join(timeout=2.0)
        for th in list(threading.enumerate()):
            if th.name == "pump-ladder-body":
                th.join(timeout=2.0)


def test_abandoned_work_lease_expiry_allows_next_job_and_logs_warning(
    monkeypatch, caplog
):
    """Case 4: Lease expiry -> next heavy job runs and warning is logged once even while abandoned thread is alive."""
    caplog.set_level(logging.WARNING, logger="internal.heavy_job_gate")

    fake_now = [1000.0]
    monkeypatch.setattr(heavy_job_gate.time, "monotonic", lambda: fake_now[0])

    alive_flag = True
    heavy_job_gate.register_abandoned_work(
        "prediction_resolver",
        is_alive=lambda: alive_flag,
        lease_seconds=360.0,
    )

    # Before lease expiry: blocked with abandoned_work_running.
    fake_now[0] = 1359.0
    with heavy_job_gate.heavy_job_slot("pump_ladder") as acquired:
        assert acquired is False
        assert heavy_job_gate.last_reject_reason() == "abandoned_work_running"

    # At/after lease expiry while still alive: warning logged once and next job acquires.
    fake_now[0] = 1360.5
    with heavy_job_gate.heavy_job_slot("pump_ladder") as acquired:
        assert acquired is True

    warnings = [
        r.message
        for r in caplog.records
        if r.name == "internal.heavy_job_gate" and r.levelno == logging.WARNING
    ]
    assert len(warnings) == 1
    assert "lease expired" in warnings[0]
    assert "prediction_resolver" in warnings[0]

    # Subsequent acquisition does not log a duplicate warning.
    fake_now[0] = 1400.0
    with heavy_job_gate.heavy_job_slot("score_snapshot") as acquired:
        assert acquired is True

    warnings_after = [
        r.message
        for r in caplog.records
        if r.name == "internal.heavy_job_gate" and r.levelno == logging.WARNING
    ]
    assert len(warnings_after) == 1


def test_abandoned_work_running_recorded_as_skip_not_failure_or_success(
    monkeypatch, isolated_paths
):
    """Case 5: abandoned_work_running is recorded as a skip (not failure, not success) by resolver, pump, and score_snapshot."""
    heavy_job_gate.register_abandoned_work(
        "other_job",
        is_alive=lambda: True,
        lease_seconds=600.0,
    )

    # --- Resolver ---
    res_sched = resolver_scheduler.PredictionResolverScheduler(refresh_minutes=15)
    res_sched._active = True
    monkeypatch.setattr(res_sched, "_schedule_next", lambda *a, **k: None)
    monkeypatch.setattr(res_sched, "_persist_lifecycle_state", lambda: None)

    res_out = res_sched._tick(sync_manual=True)
    assert res_out.get("skipped") == "abandoned_work_running"
    assert res_out.get("error") is None
    assert res_sched._consecutive_failures == 0
    assert res_sched._backoff_minutes == 15
    res_snap = res_sched.liveness.snapshot()
    assert res_snap["consecutive_skips"] >= 1
    assert res_snap["consecutive_failures"] == 0
    assert res_snap["status"] != "ok"
    assert res_snap["last_skip_reason"] == "abandoned_work_running"

    # Also verify _BACKOFF_SKIPS does not treat abandoned_work_running as a backoff failure.
    assert "abandoned_work_running" not in resolver_scheduler._BACKOFF_SKIPS

    # --- Pump ---
    pump_sched = pump_scheduler.PumpLadderScheduler(refresh_minutes=20)
    pump_sched._active = True
    monkeypatch.setattr(pump_sched, "_schedule_next", lambda *a, **k: None)

    pump_out = pump_sched._tick()
    assert pump_out.get("skipped") == "abandoned_work_running"
    assert pump_out.get("error") is None
    assert pump_sched._last_error is None
    pump_snap = pump_sched.liveness.snapshot()
    assert pump_snap["consecutive_skips"] >= 1
    assert pump_snap["consecutive_failures"] == 0
    assert pump_snap["status"] != "ok"
    assert pump_snap["last_skip_reason"] == "abandoned_work_running"

    # --- Score snapshot ---
    snap_sched = snaps.ScoreSnapshotScheduler(refresh_minutes=15)
    snap_sched._active = True
    monkeypatch.setattr(snaps, "_scheduler", snap_sched)
    monkeypatch.setattr(snap_sched, "_schedule_tick", lambda *a, **k: None)

    snap_out = snap_sched._tick(reschedule=False)
    assert snap_out.get("skipped") == "abandoned_work_running"
    assert snap_out.get("error") is None
    snap_live = snap_sched.liveness.snapshot()
    assert snap_live["consecutive_skips"] >= 1
    assert snap_live["consecutive_failures"] == 0
    assert snap_live["status"] != "ok"
    assert snap_live["last_skip_reason"] == "abandoned_work_running"


def test_pending_abandoned_future_still_holds_lease(monkeypatch, isolated_paths):
    """A timed-out resolver future that is PENDING (not started, not done) still holds the lease."""
    real_pool = resolver_scheduler.ThreadPoolExecutor
    created = []

    class _NeverStartsPool(real_pool):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            # No worker thread starts, so the submitted future stays PENDING.
            self._adjust_thread_count = lambda: None
            created.append(self)

        def shutdown(self, wait=True, *, cancel_futures=False):
            # Keep the queued future PENDING past the timeout path so the test can
            # observe the lease; the real shutdown would cancel it.
            super().shutdown(wait=False, cancel_futures=False)

    monkeypatch.setattr(resolver_scheduler, "ThreadPoolExecutor", _NeverStartsPool)
    monkeypatch.setattr(resolver_scheduler, "RESOLVER_FIRST_TICK_TIMEOUT_SECONDS", 0.1)
    monkeypatch.setattr(resolver_scheduler, "RESOLVER_CYCLE_TIMEOUT_SECONDS", 0.1)

    res_sched = resolver_scheduler.PredictionResolverScheduler(refresh_minutes=10)
    res_sched._active = True
    res_sched._first_tick_pending = True
    monkeypatch.setattr(res_sched, "_schedule_next", lambda *a, **k: None)
    monkeypatch.setattr(res_sched, "_persist_lifecycle_state", lambda: None)
    monkeypatch.setattr(res_sched, "_persist_cycle_summary", lambda *a, **k: None)

    try:
        timeout_res = res_sched._tick(sync_manual=True)
        assert "cycle_timeout" in str(timeout_res.get("error") or "")
        fut = res_sched._abandoned_futures[0]
        assert fut.running() is False
        assert fut.done() is False
        assert res_sched._get_abandoned_live() == 1
        assert heavy_job_gate.has_active_abandoned_work() is True
    finally:
        for f in list(res_sched._abandoned_futures):
            f.cancel()
        for pool in created:
            real_pool.shutdown(pool, wait=False, cancel_futures=True)


def test_pump_fast_retry_on_abandoned_work_running():
    assert (
        pump_scheduler._needs_fast_retry({"ok": False, "skipped": "abandoned_work_running"})
        is True
    )
