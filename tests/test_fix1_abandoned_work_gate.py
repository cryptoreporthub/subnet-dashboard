"""Fix 1 regression tests: bounded abandoned-work lease on heavy_job_gate."""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Dict

import pytest

from internal import heavy_job_gate
from internal.council import pick_scheduler, resolver_scheduler, score_snapshots as snaps, weights as council_weights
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
        monkeypatch.setattr(resolver_scheduler, "RESOLVER_FIRST_TICK_TIMEOUT_SECONDS", 0.5)
        monkeypatch.setattr(resolver_scheduler, "RESOLVER_CYCLE_TIMEOUT_SECONDS", 0.5)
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
    monkeypatch.setattr(heavy_job_gate, "_monotonic", lambda: fake_now[0])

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


def test_daily_pick_skips_when_abandoned_work_running(monkeypatch, isolated_paths):
    """DailyPickScheduler must acquire heavy_job_slot and skip with abandoned_work_running."""
    pick_started = False

    def _should_not_run(*a, **k):
        nonlocal pick_started
        pick_started = True
        return {"action": "HOLD", "date": "2026-12-17", "pick": None}

    monkeypatch.setattr(
        "internal.council.daily_pick_engine.get_or_create_today_pick", _should_not_run
    )
    monkeypatch.setattr(pick_scheduler, "_load_subnets_with_source", lambda: ([{"netuid": 1}], "taomarketcap"))
    monkeypatch.setattr(pick_scheduler, "_market_context", lambda _s: {})
    monkeypatch.setattr(pick_scheduler, "_write_scheduler_state", lambda *_a, **_kw: None)

    heavy_job_gate.register_abandoned_work(
        "prediction_resolver", is_alive=lambda: True, lease_seconds=60.0
    )

    sched = pick_scheduler.DailyPickScheduler()
    res = sched._tick(reschedule=False)
    assert pick_started is False
    assert res["ok"] is False
    assert res.get("skipped") == "abandoned_work_running"
    assert sched.liveness.snapshot().get("last_skip_reason") == "abandoned_work_running"


def test_daily_pick_timeout_registers_abandoned_work_and_blocks_other_heavy_jobs(
    monkeypatch, isolated_paths, daily_pick_sweep
):
    """Timed-out DailyPickScheduler worker must register abandoned work so other heavy jobs skip until it finishes."""
    started = threading.Event()
    release = threading.Event()

    def _slow_pick(*a, **k):
        started.set()
        release.wait(timeout=15.0)
        return {"action": "HOLD", "date": "2026-12-17", "pick": None}

    monkeypatch.setattr(
        "internal.council.daily_pick_engine.get_or_create_today_pick", _slow_pick
    )
    monkeypatch.setattr(
        "internal.council.daily_pick_engine.write_scheduler_hold",
        lambda reason: {"action": "HOLD", "date": "2026-12-17"},
    )
    monkeypatch.setattr(pick_scheduler, "_load_subnets_with_source", lambda: ([{"netuid": 1}], "taomarketcap"))
    monkeypatch.setattr(pick_scheduler, "_market_context", lambda _s: {})
    monkeypatch.setattr(pick_scheduler, "_today_pick_ready", lambda: False)
    monkeypatch.setattr(pick_scheduler, "_record_ab_benchmark", lambda *a, **k: None)
    monkeypatch.setattr(pick_scheduler, "_write_scheduler_state", lambda *_a, **_kw: None)
    monkeypatch.setattr(pick_scheduler, "DAILY_PICK_TICK_TIMEOUT_SECONDS", 5)

    # Speed up the test by patching the computed timeout via a tiny wrapper? DailyPickScheduler
    # clamps timeout = max(5, min(DAILY_PICK_TICK_TIMEOUT_SECONDS, 600)), so 5s is the real floor.
    sched = pick_scheduler.DailyPickScheduler()
    try:
        res = sched._tick(reschedule=False)
        assert started.is_set()
        assert "timed out" in str(res.get("error") or "")
        assert sched._inflight_future is not None
        assert sched._inflight_future.done() is False
        assert heavy_job_gate.has_active_abandoned_work() is True

        # Resolver, pump, score_snapshot, and hour_pick must all skip with abandoned_work_running.
        with heavy_job_gate.heavy_job_slot("prediction_resolver") as acquired:
            assert acquired is False
            assert heavy_job_gate.last_reject_reason() == "abandoned_work_running"

        hour_sched = pick_scheduler.HourPickScheduler(refresh_minutes=60)
        hour_res = hour_sched._tick(reschedule=False)
        assert hour_res["ok"] is False
        assert hour_res.get("skipped") == "abandoned_work_running"
    finally:
        release.set()
        if sched._inflight_future is not None:
            sched._inflight_future.result(timeout=5.0)

    # Once the abandoned daily-pick worker finishes, the gate unblocks immediately.
    assert heavy_job_gate.has_active_abandoned_work() is False
    # The finished worker hands the slot to the judge sweep; other jobs run after it.
    daily_pick_sweep()
    with heavy_job_gate.heavy_job_slot("prediction_resolver") as acquired:
        assert acquired is True


def test_hour_pick_skips_when_abandoned_work_running_and_holds_gate(
    monkeypatch, isolated_paths
):
    """HourPickScheduler must skip on abandoned work and hold heavy_job_slot while running."""
    started = threading.Event()
    release = threading.Event()

    def _slow_hour_pick(*a, **k):
        started.set()
        release.wait(timeout=5.0)
        return {"subnet": {"netuid": 7, "name": "T"}, "final_confidence": 0.5}

    monkeypatch.setattr("internal.council.hourly_pick.select_hourly_pick", _slow_hour_pick)
    monkeypatch.setattr(pick_scheduler, "_record_hour_pick", lambda *a, **k: None)
    monkeypatch.setattr(pick_scheduler, "_record_ab_benchmark", lambda *a, **k: None)
    monkeypatch.setattr(pick_scheduler, "_reconcile_judge_positions_for_tick", lambda *a, **k: None)
    monkeypatch.setattr(pick_scheduler, "_load_subnets_with_source", lambda: ([{"netuid": 7, "price": 1.0}], "taomarketcap"))
    monkeypatch.setattr(pick_scheduler, "_market_context", lambda _s: {})

    sched = pick_scheduler.HourPickScheduler(refresh_minutes=60)

    # 1) Skips when abandoned work is active.
    heavy_job_gate.register_abandoned_work(
        "pump_ladder", is_alive=lambda: True, lease_seconds=60.0
    )
    skipped = sched._tick(reschedule=False)
    assert skipped["ok"] is False
    assert skipped.get("skipped") == "abandoned_work_running"
    assert started.is_set() is False

    # 2) Holds heavy_job_slot while running so concurrent heavy jobs skip with heavy_job_busy.
    # Earlier tests can leave a judge sweep or abandoned pick still finishing; let it end first.
    deadline = time.monotonic() + 20.0
    while time.monotonic() < deadline and (
        heavy_job_gate.current_holder() is not None or heavy_job_gate.has_active_abandoned_work()
    ):
        time.sleep(0.02)
    heavy_job_gate.reset_for_tests()
    box: Dict[str, Any] = {}

    def _run():
        box["result"] = sched._tick(reschedule=False)

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    try:
        assert started.wait(timeout=2.0)
        assert heavy_job_gate.current_holder() == "hour_pick"
        with heavy_job_gate.heavy_job_slot("prediction_resolver") as acquired:
            assert acquired is False
            assert heavy_job_gate.last_reject_reason() == "heavy_job_busy"
    finally:
        release.set()
        t.join(timeout=5.0)

    assert box["result"]["ok"] is True


def test_score_snapshot_write_timeout_registers_abandoned_work_and_blocks_other_heavy_jobs(
    monkeypatch, isolated_paths
):
    """Timed-out write_full_universe_snapshot must register its live future in heavy_job_gate."""
    started = threading.Event()
    release = threading.Event()

    def _slow_build(*a, **k):
        started.set()
        release.wait(timeout=5.0)
        return {"subnets": {}, "count": 0, "written_at": "2026-12-17T00:00:00Z", "coverage": {"complete": True}}

    monkeypatch.setattr(snaps, "SCORE_SNAPSHOT_WRITE_TIMEOUT_SECONDS", 0.5)
    monkeypatch.setattr(snaps, "current_weights_digest", lambda: "test-digest")
    monkeypatch.setattr("server._get_subnets_with_source", lambda timeout=20: ([{"netuid": 1}], "taomarketcap"))
    monkeypatch.setattr("server._get_subnets_hydrate", lambda: ([{"netuid": 1}], "registry"))
    monkeypatch.setattr("server._market_context_with_weights", lambda _s: {"weights": {}})
    monkeypatch.setattr(
        "internal.council.snapshot_coverage.load_membership_receipt",
        lambda: {"expected_netuids": [1], "generation": "g1"},
    )
    monkeypatch.setattr(
        "internal.council.snapshot_coverage.membership_scoring_candidate_rows",
        lambda *a, **k: ([{"netuid": 1}], {"expected_count": 1, "admitted_count": 1}),
    )
    monkeypatch.setattr(snaps, "build_full_universe_snapshot", _slow_build)
    monkeypatch.setattr(snaps, "publish_complete_snapshot", lambda *a, **k: {"published": False, "skipped_older": False})

    try:
        res = snaps.write_full_universe_snapshot()
        assert started.wait(timeout=2.0)
        assert res["ok"] is False
        assert "write_timeout" in str(res.get("error") or "")
        assert heavy_job_gate.has_active_abandoned_work() is True

        with heavy_job_gate.heavy_job_slot("prediction_resolver") as acquired:
            assert acquired is False
            assert heavy_job_gate.last_reject_reason() == "abandoned_work_running"
    finally:
        release.set()
        with snaps._lock:
            fut = snaps._write_future
        if fut is not None:
            fut.result(timeout=5.0)

    # Once the abandoned snapshot build finishes, the gate unblocks immediately.
    assert heavy_job_gate.has_active_abandoned_work() is False
    with heavy_job_gate.heavy_job_slot("prediction_resolver") as acquired:
        assert acquired is True


def test_register_abandoned_work_non_positive_lease_warns_and_ignores(caplog):
    """Non-positive lease_seconds must log a warning instead of silently dropping."""
    caplog.set_level(logging.WARNING, logger="internal.heavy_job_gate")
    heavy_job_gate.register_abandoned_work(
        "prediction_resolver", is_alive=lambda: True, lease_seconds=0.0
    )
    assert heavy_job_gate.has_active_abandoned_work() is False
    warnings = [
        r.message
        for r in caplog.records
        if r.name == "internal.heavy_job_gate" and r.levelno == logging.WARNING
    ]
    assert len(warnings) == 1
    assert "non-positive" in warnings[0].lower() or "lease" in warnings[0].lower()


def test_is_alive_callback_reentering_gate_does_not_deadlock():
    """Calling heavy_job_gate from inside an is_alive callback must not deadlock."""
    def _reentrant_alive() -> bool:
        _ = heavy_job_gate.current_holder()
        return True

    heavy_job_gate.register_abandoned_work(
        "prediction_resolver", is_alive=_reentrant_alive, lease_seconds=60.0
    )
    assert heavy_job_gate.has_active_abandoned_work() is True
    with heavy_job_gate.heavy_job_slot("pump_ladder") as acquired:
        assert acquired is False
        assert heavy_job_gate.last_reject_reason() == "abandoned_work_running"


def test_hour_pick_timeout_releases_slot_registers_abandoned_work_and_uses_named_thread(
    monkeypatch, isolated_paths
):
    """Timed-out HourPickScheduler must release heavy_job_slot, register abandoned work, and run on hour-pick-work."""
    started = threading.Event()
    release = threading.Event()
    worker_thread_names = []

    def _slow_hour_pick(*a, **k):
        worker_thread_names.append(threading.current_thread().name)
        started.set()
        release.wait(timeout=15.0)
        return {"subnet": {"netuid": 7, "name": "T"}, "final_confidence": 0.5}

    monkeypatch.setattr("internal.council.hourly_pick.select_hourly_pick", _slow_hour_pick)
    monkeypatch.setattr(pick_scheduler, "_record_hour_pick", lambda *a, **k: None)
    monkeypatch.setattr(pick_scheduler, "_record_ab_benchmark", lambda *a, **k: None)
    monkeypatch.setattr(pick_scheduler, "_reconcile_judge_positions_for_tick", lambda *a, **k: None)
    monkeypatch.setattr(
        pick_scheduler,
        "_load_subnets_with_source",
        lambda: ([{"netuid": 7, "price": 1.0}], "taomarketcap"),
    )
    monkeypatch.setattr(pick_scheduler, "_market_context", lambda _s: {})
    monkeypatch.setattr(pick_scheduler, "HOUR_PICK_TICK_TIMEOUT_SECONDS", 5, raising=False)

    sched = pick_scheduler.HourPickScheduler(refresh_minutes=60)
    try:
        res = sched._tick(reschedule=False)
        assert started.is_set()
        assert worker_thread_names and worker_thread_names[0].startswith("hour-pick-work"), worker_thread_names
        assert res["ok"] is False
        assert "timed out" in str(res.get("error") or "")
        assert heavy_job_gate.current_holder() is None
        assert heavy_job_gate.has_active_abandoned_work() is True

        # Same scheduler refuses a second overlapping tick via _inflight_future fast path.
        second = sched._tick(reschedule=False)
        assert second["ok"] is False
        assert second.get("skipped") == "previous_cycle_inflight"

        # Competing heavy jobs skip with abandoned_work_running (not heavy_job_busy).
        with heavy_job_gate.heavy_job_slot("prediction_resolver") as acquired:
            assert acquired is False
            assert heavy_job_gate.last_reject_reason() == "abandoned_work_running"
    finally:
        release.set()
        inflight = getattr(sched, "_inflight_future", None)
        if inflight is not None:
            inflight.result(timeout=5.0)

    assert heavy_job_gate.has_active_abandoned_work() is False
    with heavy_job_gate.heavy_job_slot("prediction_resolver") as acquired:
        assert acquired is True


def test_daily_pick_preflight_stall_does_not_hold_slot_unboundedly(
    monkeypatch, isolated_paths
):
    """A stall in DailyPickScheduler preflight (_load_subnets_with_source) must time out and release heavy_job_slot."""
    started = threading.Event()
    release = threading.Event()

    def _stalled_load():
        started.set()
        release.wait(timeout=15.0)
        return ([{"netuid": 1}], "taomarketcap")

    monkeypatch.setattr(pick_scheduler, "_load_subnets_with_source", _stalled_load)
    monkeypatch.setattr(pick_scheduler, "_market_context", lambda _s: {})
    monkeypatch.setattr(pick_scheduler, "_reconcile_judge_positions_for_tick", lambda _r: None)
    monkeypatch.setattr(pick_scheduler, "_today_pick_ready", lambda: False)
    monkeypatch.setattr(pick_scheduler, "_record_ab_benchmark", lambda *a, **k: None)
    monkeypatch.setattr(pick_scheduler, "_write_scheduler_state", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        "internal.council.daily_pick_engine.get_or_create_today_pick",
        lambda *a, **k: {"action": "HOLD", "date": "2026-12-17", "pick": None},
    )
    monkeypatch.setattr(
        "internal.council.daily_pick_engine.write_scheduler_hold",
        lambda reason: {"action": "HOLD", "date": "2026-12-17"},
    )
    monkeypatch.setattr(pick_scheduler, "DAILY_PICK_TICK_TIMEOUT_SECONDS", 5)

    sched = pick_scheduler.DailyPickScheduler()
    try:
        res = sched._tick(reschedule=False)
        assert started.is_set()
        assert res["ok"] is False
        assert "timed out" in str(res.get("error") or "")
        assert heavy_job_gate.current_holder() is None
        assert heavy_job_gate.has_active_abandoned_work() is True

        with heavy_job_gate.heavy_job_slot("prediction_resolver") as acquired:
            assert acquired is False
            assert heavy_job_gate.last_reject_reason() == "abandoned_work_running"
    finally:
        release.set()
        if sched._inflight_future is not None:
            sched._inflight_future.result(timeout=5.0)

    assert heavy_job_gate.has_active_abandoned_work() is False


def test_abandoned_work_unique_token_and_stale_snapshot_cannot_prune_live_entry():
    """Unique monotonic entry_id + identity check prevent stale liveness snapshots from pruning a new live entry."""
    alive_first = [True]
    heavy_job_gate.register_abandoned_work(
        "prediction_resolver", is_alive=lambda: alive_first[0], lease_seconds=60.0
    )
    first_entry = heavy_job_gate._abandoned_entries[0]
    assert hasattr(first_entry, "entry_id")

    # Mark first entry dead and take a stale snapshot before pruning.
    alive_first[0] = False
    stale_snapshot = heavy_job_gate._snapshot_liveness()

    # Concurrently prune the dead entry and register a new live entry.
    assert heavy_job_gate.has_active_abandoned_work() is False
    heavy_job_gate.register_abandoned_work(
        "pump_ladder", is_alive=lambda: True, lease_seconds=60.0
    )
    live_entry = heavy_job_gate._abandoned_entries[0]
    assert live_entry.entry_id > first_entry.entry_id

    # Consuming the stale snapshot under _state_lock must NOT prune the new live entry,
    # even if a stale entry with a mismatched object reference existed under the same key.
    with heavy_job_gate._state_lock:
        blocking, _ = heavy_job_gate._prune_abandoned_locked(
            heavy_job_gate._monotonic(), stale_snapshot
        )
    assert blocking is live_entry
    assert heavy_job_gate.has_active_abandoned_work() is True

    # Also verify that even if a stale snapshot entry shares the same key with a different object,
    # the identity check refuses to prune the live entry.
    forged_stale = {live_entry.entry_id: (first_entry, False)}
    with heavy_job_gate._state_lock:
        blocking2, _ = heavy_job_gate._prune_abandoned_locked(
            heavy_job_gate._monotonic(), forged_stale
        )
    assert blocking2 is live_entry

    with heavy_job_gate.heavy_job_slot("daily_pick") as acquired:
        assert acquired is False
        assert heavy_job_gate.last_reject_reason() == "abandoned_work_running"


def test_heavy_job_slot_reads_monotonic_after_liveness_callback(monkeypatch):
    """Lease expiry must be evaluated against _monotonic() sampled AFTER is_alive callbacks finish."""
    clock = [100.0]
    monkeypatch.setattr(heavy_job_gate, "_monotonic", lambda: clock[0])

    first_call = [True]

    def _slow_is_alive() -> bool:
        if first_call[0]:
            first_call[0] = False
            return True
        # Simulate callback running across the lease deadline (100.0 + 10.0 = 110.0).
        clock[0] = 111.0
        return True

    heavy_job_gate.register_abandoned_work(
        "prediction_resolver", is_alive=_slow_is_alive, lease_seconds=10.0
    )

    # Clock is before deadline when heavy_job_slot starts, but crosses deadline during is_alive.
    clock[0] = 105.0
    with heavy_job_gate.heavy_job_slot("pump_ladder") as acquired:
        assert acquired is True


def test_is_alive_callback_exception_keeps_abandoned_work_blocking(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unknown liveness from a raising callback must block heavy jobs until the lease expires."""
    caplog.set_level(logging.WARNING, logger="internal.heavy_job_gate")
    clock = [100.0]
    monkeypatch.setattr(heavy_job_gate, "_monotonic", lambda: clock[0])

    def _raising_is_alive() -> bool:
        raise RuntimeError("probe failed")

    heavy_job_gate.register_abandoned_work(
        "resolver_x", is_alive=_raising_is_alive, lease_seconds=60.0
    )
    assert len(heavy_job_gate._abandoned_entries) == 1
    assert heavy_job_gate.has_active_abandoned_work() is True

    with heavy_job_gate.heavy_job_slot("daily_pick") as acquired:
        assert acquired is False
        assert heavy_job_gate.last_reject_reason() == "abandoned_work_running"

    warn_msgs = [
        r.message
        for r in caplog.records
        if r.name == "internal.heavy_job_gate" and r.levelno == logging.WARNING
    ]
    assert any("treating abandoned work as alive" in m for m in warn_msgs)

    clock[0] = 161.0
    with heavy_job_gate.heavy_job_slot("daily_pick") as acquired:
        assert acquired is True
