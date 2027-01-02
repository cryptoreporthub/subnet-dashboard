"""Judge sweep runs after the daily pick thread finishes, never inside its limit, and never stacks."""
import threading
import time

import pytest

from internal.council import pick_scheduler


@pytest.fixture(autouse=True)
def _isolate_sweep_state(monkeypatch, tmp_path):
    """Each test starts and ends with no sweep running and no shared catch-up pending."""
    _reset_sweep_state()
    monkeypatch.setattr(pick_scheduler, "JUDGE_SWEEP_GATE_RETRY_SECONDS", 0.01)
    monkeypatch.setattr(pick_scheduler, "PICK_SCHEDULER_STATE_PATH", str(tmp_path / "pick_scheduler_state.json"))
    yield
    _reset_sweep_state()


def _wait_until(pred, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


def _reset_sweep_state():
    """Let any earlier test's sweep finish, and clear the shared catch-up flag."""
    retry = pick_scheduler._JUDGE_GATE_RETRY
    if retry is not None:
        retry.cancel()
        pick_scheduler._JUDGE_GATE_RETRY = None
    _wait_until(lambda: not pick_scheduler._JUDGE_RECONCILE_LOCK.locked())
    # An earlier test's abandoned pick can finish late and start a sweep; wait for it too.
    from internal.heavy_job_gate import has_active_abandoned_work

    _wait_until(lambda: not has_active_abandoned_work() and not pick_scheduler._JUDGE_RECONCILE_LOCK.locked(), timeout=20)
    _wait_until(lambda: not pick_scheduler._JUDGE_RECONCILE_LOCK.locked())
    pick_scheduler._JUDGE_SWEEP_PENDING.clear()
    pick_scheduler._JUDGE_RECONCILE_LAST.clear()
    pick_scheduler._JUDGE_RECONCILE_LAST_REAL.clear()


def _sched_with_pick(monkeypatch, pick_body):
    """Run the real DailyPickScheduler tick; only the pick, loads and sweep are stubbed.

    pick_body(state) is the pick. It sets state["finished"] = True when it is done.
    Returns (scheduler, sweeps), where sweeps records (thread name, pick finished?) per sweep run.
    """
    import internal.council.daily_pick_engine as engine
    import internal.learning.prediction_loop as prediction_loop

    pick_scheduler.stop_pick_schedulers()
    _reset_sweep_state()
    state = {"finished": False}

    def _pick(subnets, market_context=None, force=False, is_cancelled=None, feed_source=None):
        return pick_body(state)

    monkeypatch.setattr("internal.process_memory.read_rss_kb", lambda pid=None: 1000)
    monkeypatch.setattr("internal.run_mode.get_run_mode", lambda: "worker")
    monkeypatch.setattr("internal.council_ledger.paths.council_ledger_enabled", lambda: False)
    monkeypatch.setattr(engine, "get_or_create_today_pick", _pick)
    monkeypatch.setattr(
        engine,
        "write_scheduler_hold",
        lambda reason: {"action": "HOLD", "date": "2027-01-02", "scheduler_hold": True},
    )
    monkeypatch.setattr(pick_scheduler, "_load_subnets_with_source", lambda: ([{"netuid": 1}], "taomarketcap"))
    monkeypatch.setattr(pick_scheduler, "_market_context", lambda _s: {})
    monkeypatch.setattr(pick_scheduler, "_today_pick_ready", lambda: True)
    published = []
    monkeypatch.setattr(
        pick_scheduler,
        "_write_scheduler_state",
        lambda extra=None, *, trigger="daily_pick_tick": published.append((extra, trigger)),
    )
    monkeypatch.setattr(pick_scheduler, "_published_states", published, raising=False)
    monkeypatch.setattr(pick_scheduler, "schedule_in_seconds", lambda *_a, **_k: None)
    monkeypatch.setattr(pick_scheduler, "DAILY_PICK_TICK_TIMEOUT_SECONDS", 5)

    sweeps = []

    def _sweep(**_kw):
        sweeps.append((threading.current_thread().name, state["finished"]))

    monkeypatch.setattr(prediction_loop, "reconcile_judge_positions", _sweep)
    sched = pick_scheduler.DailyPickScheduler()
    with pick_scheduler._lock:
        pick_scheduler._daily = sched
    return sched, sweeps, state


def test_sweep_runs_on_its_own_thread_after_the_pick_finished(monkeypatch):
    def _quick(state):
        state["finished"] = True
        return {"action": "HOLD", "date": "2027-01-02", "pick": None}

    sched, sweeps, _state = _sched_with_pick(monkeypatch, _quick)
    result = sched._tick(reschedule=False)
    assert result["ok"] is True
    assert _wait_until(lambda: sweeps)
    assert sweeps == [("judge-reconcile", True)]
    assert _wait_until(lambda: "reconcile_ok" in pick_scheduler._JUDGE_RECONCILE_LAST)
    # The tick result carries no sweep fields: the sweep publishes its own status.
    assert not any(k.startswith("judge_sweep") or k.startswith("reconcile") for k in result)
    assert pick_scheduler._JUDGE_RECONCILE_LAST["reconcile_ok"] is True
    assert pick_scheduler._JUDGE_RECONCILE_LAST["finished_at"]


def test_a_later_sweep_publish_keeps_the_stored_last_tick(monkeypatch, tmp_path):
    """Regression: a judge sweep status write must not erase the tick's stored last_tick."""
    import json

    state_path = str(tmp_path / "pick_scheduler_state.json")
    monkeypatch.setattr(pick_scheduler, "PICK_SCHEDULER_STATE_PATH", state_path)
    pick_scheduler._write_scheduler_state({"last_tick": {"ok": True, "netuid": 7}})
    pick_scheduler._publish_judge_sweep_outcome({"reconcile_ok": True}, time.monotonic())
    stored = json.loads(open(state_path, encoding="utf-8").read())
    assert stored["last_tick"] == {"ok": True, "netuid": 7}
    assert stored["last_judge_sweep"]["reconcile_ok"] is True


def test_sweep_waits_for_a_timed_out_pick_and_reports_its_outcome(monkeypatch):
    release = threading.Event()

    def _blocked(state):
        release.wait(20)
        state["finished"] = True
        return {"action": "HOLD", "date": "2027-01-02", "pick": None}

    sched, sweeps, state = _sched_with_pick(monkeypatch, _blocked)
    result = sched._tick(reschedule=False)
    assert "timed out" in str(result.get("error") or "")
    time.sleep(0.3)
    assert sweeps == [], "sweep must not start while the abandoned pick is still running"

    release.set()
    assert _wait_until(lambda: sweeps)
    assert sweeps == [("judge-reconcile", True)]
    assert _wait_until(lambda: not pick_scheduler._JUDGE_RECONCILE_LOCK.locked())
    assert pick_scheduler._JUDGE_RECONCILE_LAST.get("reconcile_ok") is True


def test_pick_returns_without_waiting_for_a_slow_sweep(monkeypatch):
    """Scheduler-level: a sweep that blocks must not hold up the pick's result."""
    import internal.learning.prediction_loop as prediction_loop

    release = threading.Event()
    started = threading.Event()

    def _quick(state):
        state["finished"] = True
        return {"action": "HOLD", "date": "2027-01-02", "pick": None}

    sched, _sweeps, _state = _sched_with_pick(monkeypatch, _quick)

    def _blocking_sweep(**_kw):
        started.set()
        release.wait(20)

    monkeypatch.setattr(prediction_loop, "reconcile_judge_positions", _blocking_sweep)
    began = time.monotonic()
    result = sched._tick(reschedule=False)
    assert result["ok"] is True
    assert time.monotonic() - began < 5.0
    assert _wait_until(lambda: started.is_set())
    release.set()
    assert _wait_until(lambda: not pick_scheduler._JUDGE_RECONCILE_LOCK.locked())


def test_hour_reconcile_skips_while_a_daily_sweep_holds_the_lock(monkeypatch):
    _reset_sweep_state()
    calls = []
    monkeypatch.setattr(pick_scheduler, "_reconcile_judge_positions_for_tick", lambda r: calls.append(1))
    assert pick_scheduler._JUDGE_RECONCILE_LOCK.acquire(blocking=False)
    try:
        result = {}
        pick_scheduler._reconcile_inline_single_flight(result)
    finally:
        pick_scheduler._JUDGE_RECONCILE_LOCK.release()
    assert calls == []
    assert result["reconcile_skipped"] == "daily judge sweep still running"
    pick_scheduler._JUDGE_SWEEP_PENDING.clear()


def test_a_finished_sweep_publishes_its_outcome_to_health_state(monkeypatch):
    def _quick(state):
        state["finished"] = True
        return {"action": "HOLD", "date": "2027-01-02", "pick": None}

    sched, sweeps, _state = _sched_with_pick(monkeypatch, _quick)
    sched._tick(reschedule=False)
    assert _wait_until(lambda: sweeps)
    assert _wait_until(lambda: not pick_scheduler._JUDGE_RECONCILE_LOCK.locked())
    published = pick_scheduler._published_states
    assert any(
        extra and "last_judge_sweep" in extra and extra["last_judge_sweep"].get("reconcile_ok") is True
        and trigger == "judge_sweep"
        for extra, trigger in published
    )


def test_a_sweep_skipped_while_busy_is_recorded_and_caught_up(monkeypatch):
    import internal.learning.prediction_loop as prediction_loop

    def _quick(state):
        state["finished"] = True
        return {"action": "HOLD", "date": "2027-01-02", "pick": None}

    sched, sweeps, _state = _sched_with_pick(monkeypatch, _quick)
    release = threading.Event()

    def _slow(**_kw):
        sweeps.append("slow")
        release.wait(20)

    monkeypatch.setattr(prediction_loop, "reconcile_judge_positions", _slow)
    pick_scheduler._start_judge_reconcile_off_clock()
    assert _wait_until(lambda: "slow" in sweeps)
    pick_scheduler._start_judge_reconcile_off_clock()  # skipped while the first is busy
    assert pick_scheduler._JUDGE_RECONCILE_LAST.get("reconcile_skipped")
    assert pick_scheduler._JUDGE_SWEEP_PENDING.is_set()

    # Later sweeps record normally; the pending catch-up runs once the lock frees.
    monkeypatch.setattr(prediction_loop, "reconcile_judge_positions", lambda **_kw: sweeps.append("caught-up"))
    release.set()
    assert _wait_until(lambda: "caught-up" in sweeps)


def test_a_sweep_past_the_limit_publishes_a_stuck_alert_without_waiting_for_a_skip(monkeypatch):
    import internal.learning.prediction_loop as prediction_loop

    published = []
    monkeypatch.setattr(
        pick_scheduler,
        "_write_scheduler_state",
        lambda extra=None, *, trigger="daily_pick_tick": published.append(extra),
    )
    monkeypatch.setattr(pick_scheduler, "JUDGE_SWEEP_STUCK_SECONDS", 0.05)
    release = threading.Event()
    monkeypatch.setattr(prediction_loop, "reconcile_judge_positions", lambda **_kw: release.wait(20))
    pick_scheduler._start_judge_reconcile_off_clock()
    assert _wait_until(lambda: any(e and e.get("last_judge_sweep", {}).get("reconcile_stuck") for e in published))
    release.set()


def test_a_skip_keeps_the_last_real_outcome_and_flags_a_stuck_sweep(monkeypatch):
    import internal.learning.prediction_loop as prediction_loop

    monkeypatch.setattr(pick_scheduler, "_write_scheduler_state", lambda extra=None, **_kw: None)
    monkeypatch.setattr(pick_scheduler, "JUDGE_SWEEP_STUCK_SECONDS", 0.0)
    pick_scheduler._JUDGE_RECONCILE_LAST_REAL.clear()
    pick_scheduler._JUDGE_RECONCILE_LAST_REAL.update({"reconcile_ok": True, "finished_at": "earlier"})
    release = threading.Event()
    started = threading.Event()

    def _hung(**_kw):
        started.set()
        release.wait(20)

    monkeypatch.setattr(prediction_loop, "reconcile_judge_positions", _hung)
    pick_scheduler._start_judge_reconcile_off_clock()
    assert _wait_until(lambda: started.is_set())
    pick_scheduler._start_judge_reconcile_off_clock()
    record = pick_scheduler._JUDGE_RECONCILE_LAST
    assert "may be stuck" in record["reconcile_skipped"]
    assert record["last_real_sweep"] == {"reconcile_ok": True, "finished_at": "earlier"}
    release.set()


def test_repeated_skips_keep_the_same_real_outcome_without_nesting(monkeypatch):
    import internal.learning.prediction_loop as prediction_loop

    pick_scheduler._JUDGE_RECONCILE_LAST_REAL.clear()
    pick_scheduler._JUDGE_RECONCILE_LAST_REAL.update({"reconcile_ok": True, "finished_at": "real-1"})
    release = threading.Event()
    started = threading.Event()

    def _hung(**_kw):
        started.set()
        release.wait(20)

    monkeypatch.setattr(prediction_loop, "reconcile_judge_positions", _hung)
    pick_scheduler._start_judge_reconcile_off_clock()
    assert _wait_until(lambda: started.is_set())
    pick_scheduler._start_judge_reconcile_off_clock()
    pick_scheduler._start_judge_reconcile_off_clock()
    record = pick_scheduler._JUDGE_RECONCILE_LAST
    assert record["last_real_sweep"] == {"reconcile_ok": True, "finished_at": "real-1"}
    assert "last_real_sweep" not in record["last_real_sweep"]
    release.set()


def test_hour_tick_reports_a_skipped_daily_sweep(monkeypatch):
    calls = []
    monkeypatch.setattr(pick_scheduler, "_reconcile_judge_positions_for_tick", lambda r: calls.append(1))
    assert pick_scheduler._JUDGE_RECONCILE_LOCK.acquire(blocking=False)
    try:
        result = {}
        pick_scheduler._reconcile_inline_single_flight(result)
    finally:
        pick_scheduler._JUDGE_RECONCILE_LOCK.release()
    assert result["reconcile_skipped"] == "daily judge sweep still running"
    pick_scheduler._JUDGE_SWEEP_PENDING.clear()


def test_a_failed_stuck_timer_does_not_leak_the_sweep_lock(monkeypatch):
    """Regression: if the stuck-alert timer cannot start, the sweep still runs and releases the lock."""
    import internal.learning.prediction_loop as prediction_loop

    ran = []
    monkeypatch.setattr(prediction_loop, "reconcile_judge_positions", lambda **_kw: ran.append(1))
    monkeypatch.setattr(pick_scheduler, "_write_scheduler_state", lambda extra=None, **_kw: None)

    class _NoTimer:
        def __init__(self, *_a, **_kw):
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(pick_scheduler.threading, "Timer", _NoTimer)
    pick_scheduler._start_judge_reconcile_off_clock()
    assert _wait_until(lambda: ran)
    assert _wait_until(lambda: not pick_scheduler._JUDGE_RECONCILE_LOCK.locked())
    assert pick_scheduler._JUDGE_RECONCILE_LAST.get("reconcile_ok") is True


def test_sweep_waits_for_the_heavy_job_gate_and_holds_it_while_running(monkeypatch):
    import internal.learning.prediction_loop as prediction_loop
    from internal.heavy_job_gate import heavy_job_slot, reset_for_tests

    reset_for_tests()
    started = threading.Event()
    release = threading.Event()

    def blocked_reconcile(**_kw):
        started.set()
        release.wait(5)

    monkeypatch.setattr(prediction_loop, "reconcile_judge_positions", blocked_reconcile, raising=False)
    with heavy_job_slot("other_heavy_job") as got:
        assert got is True
        pick_scheduler._start_judge_reconcile_off_clock()
        time.sleep(0.1)
        assert not started.is_set(), "sweep must not run beside a held heavy job"
        assert pick_scheduler._JUDGE_RECONCILE_LAST.get("reconcile_skipped", "").startswith("waiting for heavy job")
    assert _wait_until(started.is_set), "sweep should run once the gate is free"
    with heavy_job_slot("score_snapshot_probe") as probe:
        assert probe is False, "a heavy job must be refused while the sweep holds the gate"
    release.set()
    assert _wait_until(lambda: "reconcile_ok" in pick_scheduler._JUDGE_RECONCILE_LAST)
    reset_for_tests()


def test_a_skip_after_restart_keeps_the_saved_real_outcome(tmp_path, monkeypatch):
    import json

    state_path = str(tmp_path / "scheduler_state.json")
    monkeypatch.setattr(pick_scheduler, "PICK_SCHEDULER_STATE_PATH", state_path)
    with open(state_path, "w", encoding="utf-8") as handle:
        json.dump({"last_judge_sweep": {"reconcile_ok": True, "finished_at": "earlier"}}, handle)

    assert pick_scheduler._JUDGE_RECONCILE_LAST_REAL == {}  # simulates a fresh process
    pick_scheduler._JUDGE_RECONCILE_LOCK.acquire()
    try:
        pick_scheduler._record_skipped_sweep("another judge sweep still running")
    finally:
        pick_scheduler._JUDGE_RECONCILE_LOCK.release()

    with open(state_path, encoding="utf-8") as handle:
        saved = json.load(handle)["last_judge_sweep"]
    assert saved["reconcile_skipped"] == "another judge sweep still running"
    assert saved["last_real_sweep"]["reconcile_ok"] is True


def test_a_gate_deferral_after_restart_keeps_the_saved_real_outcome(tmp_path, monkeypatch):
    import json

    from internal.heavy_job_gate import heavy_job_slot, reset_for_tests

    state_path = str(tmp_path / "scheduler_state.json")
    monkeypatch.setattr(pick_scheduler, "PICK_SCHEDULER_STATE_PATH", state_path)
    with open(state_path, "w", encoding="utf-8") as handle:
        json.dump({"last_judge_sweep": {"reconcile_ok": True, "finished_at": "earlier"}}, handle)

    reset_for_tests()
    assert pick_scheduler._JUDGE_RECONCILE_LAST_REAL == {}  # simulates a fresh process
    with heavy_job_slot("other_heavy_job") as got:
        assert got is True
        pick_scheduler._start_judge_reconcile_off_clock()
        assert _wait_until(lambda: "reconcile_skipped" in pick_scheduler._JUDGE_RECONCILE_LAST)

    with open(state_path, encoding="utf-8") as handle:
        saved = json.load(handle)["last_judge_sweep"]
    assert saved["reconcile_skipped"].startswith("waiting for heavy job")
    assert saved["last_real_sweep"]["reconcile_ok"] is True
    reset_for_tests()


def test_a_hung_sweep_releases_the_heavy_job_slot_after_its_limit(monkeypatch):
    import internal.learning.prediction_loop as prediction_loop
    from internal.heavy_job_gate import current_holder as heavy_job_gate_current_holder
    from internal.heavy_job_gate import heavy_job_slot, reset_for_tests

    reset_for_tests()
    monkeypatch.setattr(pick_scheduler, "JUDGE_SWEEP_STUCK_SECONDS", 0.2)
    release = threading.Event()

    def hung_reconcile(**_kw):
        release.wait(10)

    monkeypatch.setattr(prediction_loop, "reconcile_judge_positions", hung_reconcile, raising=False)
    def probe_admitted():
        with heavy_job_slot("score_snapshot_probe") as got:
            return got

    pick_scheduler._start_judge_reconcile_off_clock()
    try:
        # The sweep must hold the slot first, and other heavy jobs must be refused while it does.
        assert _wait_until(lambda: heavy_job_gate_current_holder() == "judge_sweep", timeout=5)
        assert probe_admitted() is False, "a running sweep must refuse other heavy jobs"
        started = time.monotonic()
        assert _wait_until(probe_admitted, timeout=5), "a hung sweep must not hold the heavy-job slot forever"
        elapsed = time.monotonic() - started
        assert elapsed < 5, "the slot must be released near the limit, not at the wait timeout"
        assert pick_scheduler._JUDGE_RECONCILE_LOCK.locked(), "the hung body still owns the sweep lock"
    finally:
        release.set()
    assert _wait_until(lambda: not pick_scheduler._JUDGE_RECONCILE_LOCK.locked(), timeout=5)
    reset_for_tests()


def test_a_sweep_that_starts_by_another_route_cancels_the_pending_gate_retry(monkeypatch):
    """A pending gate retry must not start a second full sweep after a sweep already ran."""
    monkeypatch.setattr(pick_scheduler, "JUDGE_SWEEP_GATE_RETRY_SECONDS", 30.0)
    ran = []
    monkeypatch.setattr(
        pick_scheduler, "_reconcile_judge_positions_for_tick", lambda outcome: ran.append(1) or outcome.update(reconcile_ok=True)
    )
    pending = threading.Timer(30.0, lambda: None)
    pending.daemon = True
    pending.start()
    pick_scheduler._JUDGE_GATE_RETRY = pending

    assert pick_scheduler._JUDGE_RECONCILE_LOCK.acquire(blocking=False)
    pick_scheduler._run_judge_reconcile_body()

    assert pending.finished.is_set()
    assert pick_scheduler._JUDGE_GATE_RETRY is None
    assert ran == [1]


def test_a_retry_that_cannot_start_keeps_the_sweep_pending_and_frees_the_lock(monkeypatch):
    """If the gate-retry thread cannot start, the lock is free and the sweep is still owed."""
    monkeypatch.setattr(pick_scheduler, "JUDGE_SWEEP_GATE_RETRY_SECONDS", 30.0)

    def _cannot_start(self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(pick_scheduler.threading.Timer, "start", _cannot_start)
    pick_scheduler._JUDGE_RECONCILE_LOCK.acquire()

    pick_scheduler._defer_sweep_for_heavy_gate("daily_pick")

    assert not pick_scheduler._JUDGE_RECONCILE_LOCK.locked()
    assert pick_scheduler._JUDGE_SWEEP_PENDING.is_set()


def test_a_non_finite_stuck_limit_from_env_falls_back_to_the_default(monkeypatch):
    """An infinite or NaN limit would hold heavy jobs forever, so it must fall back."""
    for raw in ("inf", "nan", "-5", "0"):
        monkeypatch.setenv("JUDGE_SWEEP_STUCK_SECONDS", raw)
        assert pick_scheduler._stuck_seconds_from_env() == 600.0


def test_a_failing_retry_arm_still_frees_the_lock_and_keeps_the_sweep_owed(monkeypatch):
    """If arming the retry raises while the sweep lock is held, the lock is still released."""
    monkeypatch.setattr(pick_scheduler, "JUDGE_SWEEP_GATE_RETRY_SECONDS", 30.0)

    class _Broken:
        def cancel(self):
            raise RuntimeError("cancel failed")

    pick_scheduler._JUDGE_GATE_RETRY = _Broken()
    pick_scheduler._JUDGE_RECONCILE_LOCK.acquire()

    pick_scheduler._defer_sweep_for_heavy_gate("daily_pick")

    assert not pick_scheduler._JUDGE_RECONCILE_LOCK.locked()
    assert pick_scheduler._JUDGE_SWEEP_PENDING.is_set()
    pick_scheduler._JUDGE_GATE_RETRY = None


def test_a_huge_stuck_limit_from_env_is_capped(monkeypatch):
    """A very large finite limit would pin heavy jobs for days, so it is capped."""
    monkeypatch.setenv("JUDGE_SWEEP_STUCK_SECONDS", "1e9")
    assert pick_scheduler._stuck_seconds_from_env() == 3600.0


def test_the_sweep_is_not_refused_by_the_daily_pick_that_just_finished(monkeypatch):
    """With the real gate and the real retry delay, a finished pick must not make its own sweep wait."""
    monkeypatch.setattr(pick_scheduler, "JUDGE_SWEEP_GATE_RETRY_SECONDS", 30.0)

    def _quick(state):
        state["finished"] = True
        return {"action": "HOLD", "date": "2027-01-02", "pick": None}

    sched, sweeps, _state = _sched_with_pick(monkeypatch, _quick)
    monkeypatch.setattr(pick_scheduler, "JUDGE_SWEEP_GATE_RETRY_SECONDS", 30.0)
    sched._tick(reschedule=False)
    # The retry delay is 30s, so a sweep that waited for it would miss this 5s window.
    assert _wait_until(lambda: sweeps, timeout=5), "the sweep must start right after the pick, not after a retry"
    assert "reconcile_skipped" not in pick_scheduler._JUDGE_RECONCILE_LAST


def test_overlapping_ticks_do_not_share_the_post_slot_flag():
    """A tick on another thread must not clear a flag that this thread's pick still needs."""
    flag = pick_scheduler._SWEEP_AFTER_DAILY_SLOT
    flag.pending = True
    done = threading.Event()

    def _other_tick():
        flag.pending = False  # another thread's tick resets its own flag only
        done.set()

    t = threading.Thread(target=_other_tick)
    t.start()
    assert done.wait(5)
    t.join(5)
    assert flag.pending is True
    flag.pending = False
