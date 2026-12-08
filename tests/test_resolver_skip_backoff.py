"""Repeated skipped cycles back off. Only losing ownership resets the backoff."""

from __future__ import annotations

import pytest

from internal.council import resolver_scheduler


def _tick(monkeypatch, cycle, *, ticks=3, refresh_minutes=15):
    sched = resolver_scheduler.PredictionResolverScheduler(refresh_minutes=refresh_minutes)
    sched._active = True
    scheduled = []
    monkeypatch.setattr(sched.liveness, "record_skip", lambda reason: None)
    monkeypatch.setattr(sched.liveness, "record_failure", lambda error: None)
    monkeypatch.setattr(sched, "_schedule_next", lambda minutes, *_a, **_k: scheduled.append(minutes))
    monkeypatch.setattr(sched, "_persist_lifecycle_state", lambda: None)
    monkeypatch.setattr(sched, "_persist_cycle_summary", lambda *_a, **_k: None)
    monkeypatch.setattr(sched, "_mark_first_tick", lambda _r: False)
    monkeypatch.setattr(sched, "_run_refresh_cycle_with_timeout", lambda: dict(cycle))
    for _ in range(ticks):
        sched._tick(sync_manual=True)
    return sched, scheduled


@pytest.mark.parametrize("reason", ["cycle_in_flight", "cycle_abandoned"])
def test_repeated_skips_back_off(monkeypatch, reason):
    sched, scheduled = _tick(
        monkeypatch,
        {"ok": False, "skipped": reason, "resolved_now": 0, "expired_now": 0, "pending": 0},
    )

    assert sched._consecutive_failures == 3
    assert sched._backoff_minutes == min(15 * 2**3, sched.max_backoff_minutes)
    assert scheduled[-1] > scheduled[0]


def test_not_owner_skip_keeps_the_refresh_interval(monkeypatch):
    sched, _ = _tick(
        monkeypatch,
        {
            "ok": False,
            "skipped": "persist_skipped",
            "persist_outcome": "skipped_not_owner",
            "resolved_now": 0,
            "expired_now": 0,
            "pending": 0,
        },
    )

    assert sched._consecutive_failures == 0
    assert sched._backoff_minutes == 15


def test_repeated_previous_cycle_inflight_skips_back_off(monkeypatch):
    sched, scheduled = _tick(
        monkeypatch,
        {"ok": False, "skipped": "previous_cycle_inflight", "resolved_now": 0, "expired_now": 0, "pending": 0},
    )

    assert sched._consecutive_failures == 3
    assert sched._backoff_minutes == min(15 * 2**3, sched.max_backoff_minutes)
    assert scheduled[-1] > scheduled[0]
