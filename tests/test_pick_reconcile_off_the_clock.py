"""Judge paper-portfolio bookkeeping must not spend the hour pick's timeout."""

import time

from internal.council import hourly_pick, pick_scheduler
from internal.learning import prediction_loop

TIMEOUT = 5  # the scheduler's floor


def _wait_until(pred, timeout=15.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


def test_hour_pick_is_saved_and_ok_when_bookkeeping_outlasts_the_timeout(monkeypatch):
    events = []

    def slow_reconcile(**_kw):
        time.sleep(TIMEOUT + 1)
        events.append("reconciled")

    monkeypatch.setattr(prediction_loop, "reconcile_judge_positions", slow_reconcile)
    monkeypatch.setattr(pick_scheduler, "HOUR_PICK_TICK_TIMEOUT_SECONDS", TIMEOUT)
    monkeypatch.setattr(pick_scheduler, "_load_subnets_with_source",
                        lambda: ([{"netuid": 7, "price": 12}], "taomarketcap"))
    monkeypatch.setattr(pick_scheduler, "_market_context", lambda _rows: {})
    monkeypatch.setattr(pick_scheduler, "_record_ab_benchmark", lambda *_a: None)
    monkeypatch.setattr(pick_scheduler, "_hour_pick_already_stored", lambda: None)
    monkeypatch.setattr(hourly_pick, "select_hourly_pick",
                        lambda *_a, **_kw: {"action": "long", "subnet": {"netuid": 7}})
    monkeypatch.setattr(pick_scheduler, "_record_hour_pick",
                        lambda *_a, **_kw: events.append("saved") or "applied")

    result = pick_scheduler.HourPickScheduler(refresh_minutes=15).run_once()

    assert result["ok"] is True, result
    assert _wait_until(lambda: "reconciled" in events)
    assert events == ["saved", "reconciled"]
    assert _wait_until(lambda: not pick_scheduler._JUDGE_RECONCILE_LOCK.locked())
