"""Judge sweep runs after the daily pick thread finishes, never inside its limit, and never stacks."""
import threading
import time

from internal.council import pick_scheduler


def _wait_until(pred, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


def _sched_with_pick(monkeypatch, pick_body):
    """Run the real DailyPickScheduler tick; only the pick, loads and sweep are stubbed.

    pick_body(state) is the pick. It sets state["finished"] = True when it is done.
    Returns (scheduler, sweeps), where sweeps records (thread name, pick finished?) per sweep run.
    """
    import internal.council.daily_pick_engine as engine
    import internal.learning.prediction_loop as prediction_loop

    pick_scheduler.stop_pick_schedulers()
    pick_scheduler._JUDGE_RECONCILE_LAST.clear()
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
    assert _wait_until(lambda: pick_scheduler._JUDGE_RECONCILE_LAST)
    # The first tick cannot report an outcome it had not produced yet.
    assert "judge_sweep_previous" not in result
    # The next tick reports the previous sweep, clearly labelled, with its own timestamp.
    second = sched._tick(reschedule=False)
    assert second["judge_sweep_previous"]["reconcile_ok"] is True
    assert second["judge_sweep_previous"]["finished_at"]
    assert "reconcile_ok" not in second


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


def test_hour_reconcile_skips_while_a_daily_sweep_holds_the_lock(monkeypatch):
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


def test_a_skip_keeps_the_last_real_outcome_and_flags_a_stuck_sweep(monkeypatch):
    import internal.learning.prediction_loop as prediction_loop

    monkeypatch.setattr(pick_scheduler, "JUDGE_SWEEP_STUCK_SECONDS", 0.0)
    pick_scheduler._JUDGE_RECONCILE_LAST.clear()
    pick_scheduler._JUDGE_RECONCILE_LAST.update({"reconcile_ok": True, "finished_at": "earlier"})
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
