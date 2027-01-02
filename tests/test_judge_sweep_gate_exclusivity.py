"""The off-clock judge sweep shares the one heavy-job slot and never costs a pick."""

import logging
import sys
import threading
import time

import pytest

from internal import heavy_job_gate, job_scheduler
from internal.council import hourly_pick, pick_history, pick_scheduler
from internal.heavy_job_gate import heavy_job_slot
from internal.judges import portfolios, postmortems
from internal.learning import prediction_loop, predictions_store

REAL_RECORD_HOUR_PICK = pick_scheduler._record_hour_pick


def _wait_until(pred, timeout=15.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


def _idle():
    return not pick_scheduler._JUDGE_RECONCILE_LOCK.locked()


@pytest.fixture
def events(monkeypatch):
    """An hour tick with a stub pick; ``events`` is what happened, in order."""
    log = []
    monkeypatch.setattr(pick_scheduler, "_load_subnets_with_source",
                        lambda: ([{"netuid": 7, "name": "Seven", "price": 12.0}], "taomarketcap"))
    monkeypatch.setattr(pick_scheduler, "_market_context", lambda _rows: {})
    monkeypatch.setattr(pick_scheduler, "_record_ab_benchmark", lambda *_a: None)
    monkeypatch.setattr(pick_scheduler, "_hour_pick_already_stored", lambda: None)
    monkeypatch.setattr(hourly_pick, "select_hourly_pick",
                        lambda *_a, **_kw: {"action": "long", "subnet": {"netuid": 7}})
    monkeypatch.setattr(pick_scheduler, "_record_hour_pick",
                        lambda *_a, **_kw: log.append("saved") or "applied")
    monkeypatch.setattr(prediction_loop, "reconcile_judge_positions",
                        lambda **_kw: log.append("swept"))
    heavy_job_gate.reset_for_tests()
    pick_scheduler._JUDGE_SWEEP_PENDING.clear()
    pick_scheduler._STOPPING.clear()
    monkeypatch.setattr(pick_scheduler, "_JUDGE_SWEEP_FAILED_RETRIES", 0)
    monkeypatch.setattr(pick_scheduler, "_JUDGE_SWEEP_DEFERRED", None, raising=False)
    yield log
    assert _wait_until(_idle)
    job_scheduler.cancel_job("judge-sweep-retry")
    pick_scheduler._JUDGE_SWEEP_PENDING.clear()
    pick_scheduler._STOPPING.clear()


def _blocking_sweep(monkeypatch, log):
    entered, release = threading.Event(), threading.Event()

    def sweep(**_kw):
        entered.set()
        release.wait(20)
        log.append("swept")

    monkeypatch.setattr(prediction_loop, "reconcile_judge_positions", sweep)
    return entered, release


def test_no_gated_job_enters_while_the_sweep_runs(monkeypatch, events):
    entered, release = _blocking_sweep(monkeypatch, events)
    try:
        assert pick_scheduler.HourPickScheduler()._tick(reschedule=False)["ok"] is True
        assert entered.wait(10)
        with heavy_job_slot("prediction_resolver") as acquired:
            assert not acquired, "prediction resolver entered while judge sweep was still running"
    finally:
        release.set()


def test_a_sweep_defers_behind_another_heavy_job_and_retries(monkeypatch, events):
    monkeypatch.setattr(pick_scheduler, "JUDGE_SWEEP_RETRY_SECONDS", 0.2, raising=False)
    with heavy_job_slot("prediction_resolver") as acquired:
        assert acquired
        pick_scheduler._start_judge_reconcile_off_clock()
        time.sleep(0.6)
        assert events == []
        skipped = pick_scheduler.HourPickScheduler()._tick(reschedule=False)
        assert "heavy_job_busy" in skipped["judge_sweep_deferred"]
    assert _wait_until(lambda: events == ["swept"])


def test_a_normal_hour_pick_does_not_defer_its_own_sweep(monkeypatch, events):
    monkeypatch.setattr(pick_scheduler, "JUDGE_SWEEP_RETRY_SECONDS", 300, raising=False)
    pick_scheduler.HourPickScheduler()._tick(reschedule=False)
    assert _wait_until(lambda: events == ["saved", "swept"], timeout=5)


def test_next_pick_runs_when_the_sweep_outlasts_its_trigger(monkeypatch, events):
    entered, release = _blocking_sweep(monkeypatch, events)
    sched = pick_scheduler.HourPickScheduler()
    sched.refresh_minutes = 0.01  # next trigger 0.6s after each tick
    monkeypatch.setattr(pick_scheduler, "_hour", sched)
    try:
        job_scheduler.schedule_in_seconds(pick_scheduler.HOUR_JOB_ID, sched._tick, 0)
        assert entered.wait(10)
        time.sleep(2.0)  # at least one trigger fires while the sweep is still running
        assert "swept" not in events
    finally:
        release.set()
    try:
        assert _wait_until(lambda: events.count("saved") >= 2), events
    finally:
        monkeypatch.setattr(pick_scheduler, "_hour", None)
        job_scheduler.cancel_job(pick_scheduler.HOUR_JOB_ID)
        # Leave no pick or sweep behind to run inside the next test.
        time.sleep(1.0)
        assert _wait_until(lambda: sched._inflight_future.done() and _idle())


def test_the_sweep_sees_positions_the_pick_just_opened(monkeypatch, events, tmp_path):
    monkeypatch.setattr(predictions_store, "PREDICTIONS_PATH", str(tmp_path / "predictions.json"))
    monkeypatch.setattr(portfolios, "PORTFOLIOS_PATH", str(tmp_path / "judge_portfolios.json"))
    monkeypatch.setattr(postmortems, "POSTMORTEMS_DIR", str(tmp_path / "postmortems"))
    for name in ("_append_mindmap_trail", "_mirror_pick_to_soul_map"):
        monkeypatch.setattr(prediction_loop, name, lambda *_a, **_kw: None)
    monkeypatch.setattr(prediction_loop, "_link_scenario_memory", lambda *_a: None)
    monkeypatch.setattr("internal.council.prediction_trace.record_prediction_created", lambda *_a, **_kw: None)
    monkeypatch.setattr("internal.learning.trail_bus.emit_conviction_update", lambda **_kw: None)
    monkeypatch.setattr("internal.learning.trail_bus.emit_signal_triggered", lambda **_kw: None)
    monkeypatch.setattr(pick_history, "settle_hour_pick_history", lambda *_a: "applied")
    monkeypatch.setattr(pick_scheduler, "_record_hour_pick", REAL_RECORD_HOUR_PICK)
    seen = []

    def sweep(**_kw):
        book = portfolios.observe_portfolios().get("data") or {}
        seen.append(sorted(
            pos.get("netuid") for judge in book.values() if isinstance(judge, dict)
            for pos in judge.get("open_positions") or []
        ))

    monkeypatch.setattr(prediction_loop, "reconcile_judge_positions", sweep)
    assert pick_scheduler.HourPickScheduler()._tick(reschedule=False)["ok"] is True
    assert _wait_until(lambda: bool(seen))
    assert seen[0] and set(seen[0]) == {7}


def test_a_stuck_pick_reports_the_sweep_it_is_holding_back(monkeypatch, events, caplog):
    release = threading.Event()
    monkeypatch.setattr(pick_scheduler, "HOUR_PICK_TICK_TIMEOUT_SECONDS", 5)
    monkeypatch.setattr(hourly_pick, "select_hourly_pick",
                        lambda *_a, **_kw: release.wait(30) and {})
    sched = pick_scheduler.HourPickScheduler()
    try:
        with caplog.at_level(logging.WARNING):
            first = sched._tick(reschedule=False)
            second = sched._tick(reschedule=False)
        assert first["judge_sweep_deferred"]
        assert second["judge_sweep_deferred"]
        assert "judge sweep deferred" in caplog.text
        assert "swept" not in events
    finally:
        release.set()
    assert _wait_until(lambda: "swept" in events)


def test_a_hung_sweep_does_not_block_a_gated_job_forever(monkeypatch, events):
    monkeypatch.setattr(pick_scheduler, "JUDGE_SWEEP_STUCK_SECONDS", 0.3)
    entered, release = _blocking_sweep(monkeypatch, events)
    results = []

    def hour_pick_runs():
        results.append(pick_scheduler.HourPickScheduler()._tick(reschedule=False))
        return "saved" in events

    try:
        pick_scheduler._start_judge_reconcile_off_clock()
        assert entered.wait(10)
        assert _wait_until(hour_pick_runs, timeout=5), results[-1]
        assert "swept" not in events, "the sweep was still hung when the pick ran"
        assert not _idle(), "the hung sweep keeps the sweep lock, so sweeps never overlap"
    finally:
        release.set()
    assert _wait_until(_idle)


def test_a_sweep_whose_worker_cannot_start_releases_the_lock_and_the_slot(monkeypatch, events):
    real_start = threading.Thread.start
    calls = []

    def start(thread):
        if thread.name == "judge-reconcile":
            calls.append(thread)
            raise RuntimeError("can't start new thread")
        real_start(thread)

    monkeypatch.setattr(threading.Thread, "start", start)
    pick_scheduler._start_judge_reconcile_off_clock()
    assert _wait_until(lambda: calls and _idle(), timeout=5)
    assert _wait_until(lambda: heavy_job_gate.current_holder() is None)
    assert events == []


def _refuse(*_a, **_kw):
    raise RuntimeError("refused")


def test_a_deferred_sweep_whose_retry_cannot_be_scheduled_is_no_longer_reported(monkeypatch, events):
    monkeypatch.setattr(pick_scheduler, "schedule_in_seconds", _refuse)
    with heavy_job_slot("prediction_resolver") as acquired:
        assert acquired
        pick_scheduler._start_judge_reconcile_off_clock()
        assert _wait_until(_idle)
        time.sleep(0.2)
        skipped = pick_scheduler.HourPickScheduler()._tick(reschedule=False)
    assert "judge_sweep_deferred" not in skipped
    # Nothing will retry the owed sweep, so it must not be left pending for a later sweep to run.
    assert not pick_scheduler._JUDGE_SWEEP_PENDING.is_set()


def test_a_sweep_admitted_after_the_stop_fence_starts_no_thread(monkeypatch, events):
    started = []
    real_start = threading.Thread.start
    monkeypatch.setattr(threading.Thread, "start", lambda t: started.append(t.name) or real_start(t))
    monkeypatch.setattr(pick_scheduler, "cancel_job", lambda _job_id: None)
    pick_scheduler.stop_pick_schedulers()
    pick_scheduler._start_judge_reconcile_off_clock()
    assert not [n for n in started if n.startswith("judge-reconcile")]
    assert not pick_scheduler._JUDGE_SWEEP_PENDING.is_set()


def test_stopping_resets_the_retry_budget_for_the_next_run(monkeypatch, events):
    monkeypatch.setattr(pick_scheduler, "cancel_job", lambda _job_id: None)
    monkeypatch.setattr(pick_scheduler, "_JUDGE_SWEEP_FAILED_RETRIES", 3)
    pick_scheduler.stop_pick_schedulers()
    pick_scheduler._STOPPING.clear()  # tests reset with stop, then run as a restart would
    assert pick_scheduler._JUDGE_SWEEP_FAILED_RETRIES == 0


def test_a_deferred_sweep_dropped_because_it_cannot_start_is_no_longer_reported(monkeypatch, events):
    monkeypatch.setattr(pick_scheduler, "_JUDGE_SWEEP_DEFERRED", "heavy_job_busy")
    real_start = threading.Thread.start

    def start(thread):
        if thread.name == "judge-reconcile-slot":
            raise RuntimeError("can't start new thread")
        real_start(thread)

    monkeypatch.setattr(threading.Thread, "start", start)
    pick_scheduler._start_judge_reconcile_off_clock()
    assert pick_scheduler._JUDGE_SWEEP_DEFERRED is None


def test_a_sweep_that_fails_under_the_slot_stays_owed_and_is_retried(monkeypatch, events):
    scheduled = []
    monkeypatch.setattr(pick_scheduler, "schedule_in_seconds",
                        lambda job_id, *_a, **_kw: scheduled.append(job_id))

    def slot_fails(*_a, **_kw):
        raise RuntimeError("gate unavailable")

    monkeypatch.setattr(heavy_job_gate, "heavy_job_slot", slot_fails)
    pick_scheduler._start_judge_reconcile_off_clock()
    assert _wait_until(_idle)
    assert pick_scheduler.JUDGE_SWEEP_RETRY_JOB_ID in scheduled
    assert pick_scheduler._JUDGE_SWEEP_PENDING.is_set()


def test_a_sweep_that_keeps_failing_is_given_up_after_a_bounded_number_of_retries(monkeypatch, events):
    scheduled = []
    monkeypatch.setattr(pick_scheduler, "schedule_in_seconds",
                        lambda job_id, *_a, **_kw: scheduled.append(job_id))

    def slot_fails(*_a, **_kw):
        raise RuntimeError("gate unavailable")

    monkeypatch.setattr(heavy_job_gate, "heavy_job_slot", slot_fails)
    for _ in range(pick_scheduler.JUDGE_SWEEP_MAX_FAILED_RETRIES + 1):
        pick_scheduler._start_judge_reconcile_off_clock()
        assert _wait_until(_idle)
    assert scheduled.count(pick_scheduler.JUDGE_SWEEP_RETRY_JOB_ID) == pick_scheduler.JUDGE_SWEEP_MAX_FAILED_RETRIES
    assert not pick_scheduler._JUDGE_SWEEP_PENDING.is_set()
    assert pick_scheduler._JUDGE_SWEEP_DEFERRED is None
    assert events == []


def test_a_sweep_owed_before_shutdown_is_not_re_armed_after_it(monkeypatch, events):
    scheduled = []
    monkeypatch.setattr(pick_scheduler, "schedule_in_seconds",
                        lambda job_id, *_a, **_kw: scheduled.append(job_id))
    pick_scheduler.stop_pick_schedulers()
    pick_scheduler._defer_judge_sweep("heavy_job_busy")
    assert scheduled == []


def test_stopping_the_schedulers_cancels_a_pending_sweep_retry(monkeypatch, events):
    cancelled = []
    monkeypatch.setattr(pick_scheduler, "cancel_job", lambda job_id: cancelled.append(job_id))
    pick_scheduler.stop_pick_schedulers()
    pick_scheduler._STOPPING.clear()  # tests reset with stop, then run as a restart would
    assert pick_scheduler.JUDGE_SWEEP_RETRY_JOB_ID in cancelled


def test_a_sweep_triggered_while_another_defers_does_not_re_arm_a_stale_deferral(monkeypatch, events):
    monkeypatch.setattr(pick_scheduler, "JUDGE_SWEEP_RETRY_SECONDS", 0.3, raising=False)
    real_defer = pick_scheduler._defer_judge_sweep
    slot = heavy_job_slot("prediction_resolver")
    assert slot.__enter__()

    def defer(reason):
        # The other job ends and a second trigger arrives just as this sweep defers.
        monkeypatch.setattr(pick_scheduler, "_defer_judge_sweep", real_defer)
        slot.__exit__(None, None, None)
        pick_scheduler._start_judge_reconcile_off_clock()
        time.sleep(0.5)
        real_defer(reason)

    monkeypatch.setattr(pick_scheduler, "_defer_judge_sweep", defer)
    pick_scheduler._start_judge_reconcile_off_clock()
    assert _wait_until(lambda: bool(events))
    time.sleep(1.0)  # room for a second, redundant sweep to run
    assert events == ["swept"]
    assert pick_scheduler._JUDGE_SWEEP_DEFERRED is None
    assert not pick_scheduler._JUDGE_SWEEP_PENDING.is_set()


def test_a_hung_sweep_refuses_gated_jobs_for_one_stuck_window_at_most(monkeypatch, events):
    monkeypatch.setattr(pick_scheduler, "JUDGE_SWEEP_STUCK_SECONDS", 2.0)
    entered, release = _blocking_sweep(monkeypatch, events)

    def slot_is_free():
        with heavy_job_slot("daily_pick") as acquired:
            return acquired

    try:
        started = time.monotonic()
        pick_scheduler._start_judge_reconcile_off_clock()
        assert entered.wait(10)
        assert not slot_is_free()
        assert _wait_until(slot_is_free, timeout=6)
        refused_for = time.monotonic() - started
        # The stuck window is 2 s. The test measures the first release only: it fails a first window that runs past 3.5 s.
        assert 2.0 <= refused_for < 3.5, refused_for
        assert "swept" not in events
    finally:
        release.set()
    assert _wait_until(_idle)


def test_a_failing_gate_import_still_frees_the_sweep_lock(monkeypatch, events):
    monkeypatch.setitem(sys.modules, "internal.heavy_job_gate", None)
    assert pick_scheduler._JUDGE_RECONCILE_LOCK.acquire(blocking=False)
    try:
        pick_scheduler._run_judge_reconcile_once()
        assert _idle()
    finally:
        if not _idle():
            pick_scheduler._JUDGE_RECONCILE_LOCK.release()


@pytest.mark.parametrize("raw, seconds", [
    (None, 600.0), ("45", 45.0), ("99999", 3600.0), ("1e300", 3600.0),
    ("inf", 600.0), ("-inf", 600.0), ("nan", 600.0), ("0", 600.0), ("-5", 600.0), ("soon", 600.0),
])
def test_sweep_time_limit_comes_from_env_and_is_capped(monkeypatch, raw, seconds):
    if raw is None:
        monkeypatch.delenv("JUDGE_SWEEP_STUCK_SECONDS", raising=False)
    else:
        monkeypatch.setenv("JUDGE_SWEEP_STUCK_SECONDS", raw)
    assert pick_scheduler._stuck_seconds_from_env() == seconds
