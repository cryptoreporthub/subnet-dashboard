"""Judge paper-portfolio bookkeeping must not spend a pick's timeout."""

import time

import pytest

from internal.council import daily_pick_engine, hourly_pick, pick_scheduler
from internal.learning import prediction_loop

TIMEOUT = 5  # the scheduler's floor


@pytest.fixture
def slow_reconcile(monkeypatch):
    events = []

    def slow(**_kw):
        time.sleep(TIMEOUT + 1)
        events.append("reconciled")

    monkeypatch.setattr(prediction_loop, "reconcile_judge_positions", slow)
    monkeypatch.setattr(pick_scheduler, "HOUR_PICK_TICK_TIMEOUT_SECONDS", TIMEOUT)
    monkeypatch.setattr(pick_scheduler, "DAILY_PICK_TICK_TIMEOUT_SECONDS", TIMEOUT)
    monkeypatch.setattr(pick_scheduler, "_load_subnets_with_source",
                        lambda: ([{"netuid": 7, "price": 12}], "taomarketcap"))
    monkeypatch.setattr(pick_scheduler, "_market_context", lambda _rows: {})
    monkeypatch.setattr(pick_scheduler, "_record_ab_benchmark", lambda *_a: None)
    return events


def test_hour_pick_is_saved_and_ok_when_bookkeeping_outlasts_the_timeout(monkeypatch, slow_reconcile):
    monkeypatch.setattr(pick_scheduler, "_hour_pick_already_stored", lambda: None)
    monkeypatch.setattr(hourly_pick, "select_hourly_pick",
                        lambda *_a, **_kw: {"action": "long", "subnet": {"netuid": 7}})
    monkeypatch.setattr(pick_scheduler, "_record_hour_pick",
                        lambda *_a, **_kw: slow_reconcile.append("saved") or "applied")
    result = pick_scheduler.HourPickScheduler(refresh_minutes=15).run_once()
    assert result["ok"] is True, result
    assert result["reconcile_ok"] is True
    assert slow_reconcile == ["saved", "reconciled"]


def test_daily_pick_is_saved_without_a_hold_when_bookkeeping_outlasts_the_timeout(monkeypatch, slow_reconcile):
    monkeypatch.setattr(pick_scheduler, "_today_pick_ready", lambda: True)
    monkeypatch.setattr(pick_scheduler, "_today_drain_only", lambda: False)
    monkeypatch.setattr(
        daily_pick_engine, "get_or_create_today_pick",
        lambda *_a, **_kw: slow_reconcile.append("saved") or {"action": "long", "date": "2027-01-02"},
    )
    result = pick_scheduler.DailyPickScheduler().run_once()
    assert result["ok"] is True, result
    assert not result.get("scheduler_hold")
    assert slow_reconcile == ["saved", "reconciled"]
