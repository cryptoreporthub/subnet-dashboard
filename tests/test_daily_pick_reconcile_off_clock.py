"""Judge bookkeeping runs off the daily pick's clock, one copy at a time, and never fails the pick."""
import threading

from internal.council import pick_scheduler


def test_reconcile_failure_is_logged_and_never_raises(monkeypatch):
    def _boom(_result):
        raise RuntimeError("portfolio book unreadable")

    monkeypatch.setattr(pick_scheduler, "_reconcile_judge_positions_for_tick", _boom)
    assert pick_scheduler._JUDGE_RECONCILE_LOCK.acquire(blocking=False)
    pick_scheduler._run_judge_reconcile_once()  # must not raise
    assert pick_scheduler._JUDGE_RECONCILE_LOCK.acquire(blocking=False)  # lock released
    pick_scheduler._JUDGE_RECONCILE_LOCK.release()


def test_second_reconcile_is_skipped_while_first_is_running(monkeypatch):
    started = threading.Event()
    release = threading.Event()
    calls = []

    def _slow(_result):
        calls.append(1)
        started.set()
        release.wait(5)

    monkeypatch.setattr(pick_scheduler, "_reconcile_judge_positions_for_tick", _slow)
    pick_scheduler._start_judge_reconcile_off_clock()
    assert started.wait(5)
    pick_scheduler._start_judge_reconcile_off_clock()  # must be skipped, not stacked
    release.set()
    for _ in range(100):
        if pick_scheduler._JUDGE_RECONCILE_LOCK.acquire(blocking=False):
            pick_scheduler._JUDGE_RECONCILE_LOCK.release()
            break
        threading.Event().wait(0.05)
    assert calls == [1]


def test_reconcile_is_not_called_inside_the_pick_work(monkeypatch):
    """The sweep must not run on the pick's thread: the 90s clock must not cover it."""
    seen_threads = []

    def _record(_result):
        seen_threads.append(threading.current_thread().name)

    monkeypatch.setattr(pick_scheduler, "_reconcile_judge_positions_for_tick", _record)
    pick_scheduler._start_judge_reconcile_off_clock()
    for _ in range(100):
        if seen_threads:
            break
        threading.Event().wait(0.05)
    assert seen_threads and seen_threads[0] == "judge-reconcile"
