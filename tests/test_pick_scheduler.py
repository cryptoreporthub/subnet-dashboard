"""Phase 1 — traffic-independent pick schedulers."""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import internal.council.pick_scheduler as pick_scheduler
from tests.liveness_conformance import assert_liveness_compliant


REAL_SWEEP = pick_scheduler._start_judge_reconcile_off_clock


@pytest.fixture(autouse=True)
def _no_judge_sweep(monkeypatch):
    """These tests are about pick timing. A real sweep holds the heavy-job slot."""
    monkeypatch.setattr(pick_scheduler, "_start_judge_reconcile_off_clock", lambda: None)


@pytest.fixture(autouse=True)
def isolate_liveness_persistence(liveness_real_soul_map):
    """Point internal.liveness soul-map IO at the real primitive (per-test file)."""
    return liveness_real_soul_map


@pytest.fixture(autouse=True)
def legacy_daily_pick_path(monkeypatch):
    """These tests exercise the pre-PR-C1 tick via get_or_create_today_pick."""
    monkeypatch.setenv("COUNCIL_LEDGER_ENABLED", "off")


def test_pick_scheduler_disabled(monkeypatch):
    monkeypatch.setenv("PICK_SCHEDULER_ENABLED", "off")
    pick_scheduler.stop_pick_schedulers()
    pick_scheduler._STOPPING.clear()  # tests reset with stop, then run as a restart would
    out = pick_scheduler.start_pick_schedulers()
    assert out["started"] is False
    assert out["reason"] == "disabled"


def test_daily_run_once_calls_get_or_create(monkeypatch):
    pick_scheduler.stop_pick_schedulers()
    pick_scheduler._STOPPING.clear()  # tests reset with stop, then run as a restart would
    called = {}

    def _fake_get(subnets, market_context=None, force=False, is_cancelled=None, feed_source=None):
        called["force"] = force
        called["n"] = len(subnets or [])
        return {"action": "HOLD", "date": "2026-07-26", "pick": None}

    monkeypatch.setattr(
        "internal.council.daily_pick_engine.get_or_create_today_pick",
        _fake_get,
    )
    monkeypatch.setattr(pick_scheduler, "_load_subnets_with_source", lambda: ([{"netuid": 1}], "taomarketcap"))
    monkeypatch.setattr(pick_scheduler, "_market_context", lambda _s: {})
    monkeypatch.setattr(pick_scheduler, "_today_pick_ready", lambda: True)

    sched = pick_scheduler.DailyPickScheduler()
    result = sched.run_once()
    assert result["ok"] is True
    assert called["force"] is False
    assert result["action"] == "HOLD"
    assert sched.liveness.snapshot()["status"] == "ok"


def test_daily_pick_scheduler_liveness_conformance():
    def factory():
        return pick_scheduler.DailyPickScheduler().liveness

    assert_liveness_compliant(factory)


def _arm_daily_sched(sched):
    with pick_scheduler._lock:
        pick_scheduler._daily = sched


def _arm_hour_sched(sched):
    with pick_scheduler._lock:
        pick_scheduler._hour = sched


def test_hour_run_once_records_prediction(monkeypatch):
    pick_scheduler.stop_pick_schedulers()
    pick_scheduler._STOPPING.clear()  # tests reset with stop, then run as a restart would
    recorded = {}

    monkeypatch.setattr(
        "internal.council.hourly_pick.select_hourly_pick",
        lambda subnets, ctx, **_kw: {
            "subnet": {"netuid": 7, "name": "T"},
            "final_confidence": 0.5,
        },
    )

    def _record(pick, subnets, ctx):
        recorded["netuid"] = (pick.get("subnet") or {}).get("netuid")

    monkeypatch.setattr(pick_scheduler, "_record_hour_pick", _record)
    monkeypatch.setattr(pick_scheduler, "_load_subnets_with_source", lambda: ([{"netuid": 7, "price": 1.0}], "taomarketcap"))
    monkeypatch.setattr(pick_scheduler, "_market_context", lambda _s: {})

    sched = pick_scheduler.HourPickScheduler(refresh_minutes=180)
    result = sched.run_once()
    assert result["ok"] is True
    assert recorded["netuid"] == 7
    assert result["netuid"] == 7
    assert sched.liveness.snapshot()["status"] == "ok"


def test_hour_pick_scheduler_liveness_conformance():
    def factory():
        return pick_scheduler.HourPickScheduler(refresh_minutes=60).liveness

    assert_liveness_compliant(factory)


def test_hour_state_reads_persisted_tracker_after_worker_stops(monkeypatch):
    """Web-orphan fix: hour slot truth survives worker process boundary."""
    pick_scheduler.stop_pick_schedulers()
    pick_scheduler._STOPPING.clear()  # tests reset with stop, then run as a restart would
    monkeypatch.setattr(
        "internal.council.hourly_pick.select_hourly_pick",
        lambda subnets, ctx, **_kw: {"subnet": {"netuid": 3}, "final_confidence": 0.4},
    )
    monkeypatch.setattr(pick_scheduler, "_record_hour_pick", lambda *_a, **_k: None)
    monkeypatch.setattr(pick_scheduler, "_load_subnets_with_source", lambda: ([{"netuid": 3, "price": 1.0}], "taomarketcap"))
    monkeypatch.setattr(pick_scheduler, "_market_context", lambda _s: {})

    sched = pick_scheduler.HourPickScheduler(refresh_minutes=180)
    sched.run_once()
    pick_scheduler.stop_pick_schedulers()
    pick_scheduler._STOPPING.clear()  # tests reset with stop, then run as a restart would

    # Simulate a fresh web process with no in-memory tracker registration.
    monkeypatch.setattr(pick_scheduler, "get_tracker", lambda _name: None)

    state = pick_scheduler.get_pick_scheduler_state()
    hour = state["hour"]
    assert hour["status"] == "ok"
    assert hour["lifecycle"] is not None
    assert hour["source"] == "persisted"
    assert hour["last_success_at"] is not None
    assert hour["liveness"]["status"] == "ok"
    assert hour["liveness"]["source"] == "persisted"


def test_daily_state_reads_persisted_tracker_after_worker_stops(monkeypatch):
    pick_scheduler.stop_pick_schedulers()
    pick_scheduler._STOPPING.clear()  # tests reset with stop, then run as a restart would
    monkeypatch.setattr(
        "internal.council.daily_pick_engine.get_or_create_today_pick",
        lambda subnets, market_context=None, force=False, is_cancelled=None, feed_source=None: {
            "action": "LONG",
            "date": "2026-08-28",
            "pick": {"netuid": 9},
        },
    )
    monkeypatch.setattr(pick_scheduler, "_load_subnets_with_source", lambda: ([{"netuid": 9, "price": 1.0}], "taomarketcap"))
    monkeypatch.setattr(pick_scheduler, "_market_context", lambda _s: {})
    monkeypatch.setattr(pick_scheduler, "_today_pick_ready", lambda: True)
    benchmark_calls = []
    monkeypatch.setattr(pick_scheduler, "_record_ab_benchmark", lambda *_a, **_k: benchmark_calls.append(1))

    sched = pick_scheduler.DailyPickScheduler()
    sched.run_once()
    assert benchmark_calls == []  # the hour pick owns the A/B benchmark
    pick_scheduler.stop_pick_schedulers()
    pick_scheduler._STOPPING.clear()  # tests reset with stop, then run as a restart would

    monkeypatch.setattr(pick_scheduler, "get_tracker", lambda _name: None)

    state = pick_scheduler.get_pick_scheduler_state()
    daily = state["daily"]
    assert daily["status"] == "ok"
    assert daily["lifecycle"] is not None
    assert daily["source"] == "persisted"
    assert daily["last_success_at"] is not None
    assert daily["liveness"]["status"] == "ok"


def test_start_stop_idempotent(monkeypatch):
    monkeypatch.setenv("PICK_SCHEDULER_ENABLED", "on")
    monkeypatch.setattr(pick_scheduler, "schedule_in_seconds", MagicMock())
    pick_scheduler.stop_pick_schedulers()
    pick_scheduler._STOPPING.clear()  # tests reset with stop, then run as a restart would
    first = pick_scheduler.start_pick_schedulers(immediate=False)
    second = pick_scheduler.start_pick_schedulers(immediate=False)
    assert first["started"] is True
    assert second["daily"]["started"] is False
    stop = pick_scheduler.stop_pick_schedulers()
    assert "daily" in stop


def test_daily_tick_retries_when_today_missing(monkeypatch):
    """Failed/missing today must not wait until tomorrow's UTC slot."""
    pick_scheduler.stop_pick_schedulers()
    pick_scheduler._STOPPING.clear()  # tests reset with stop, then run as a restart would
    scheduled = []
    holds = []

    monkeypatch.setattr(
        "internal.council.daily_pick_engine.get_or_create_today_pick",
        lambda subnets, market_context=None, force=False, is_cancelled=None, feed_source=None: (_ for _ in ()).throw(
            RuntimeError("boom")
        ),
    )
    monkeypatch.setattr(
        "internal.council.daily_pick_engine.write_scheduler_hold",
        lambda reason: holds.append(reason) or {
            "action": "HOLD",
            "date": "2026-08-03",
            "scheduler_hold": True,
        },
    )
    monkeypatch.setattr(pick_scheduler, "_load_subnets_with_source", lambda: ([{"netuid": 1}], "taomarketcap"))
    monkeypatch.setattr(pick_scheduler, "_market_context", lambda _s: {})
    monkeypatch.setattr(pick_scheduler, "_today_pick_ready", lambda: False)
    monkeypatch.setattr(pick_scheduler, "_write_scheduler_state", lambda extra=None: None)
    monkeypatch.setattr(
        pick_scheduler,
        "schedule_in_seconds",
        lambda job_id, func, seconds: scheduled.append((job_id, seconds)),
    )
    monkeypatch.setenv("DAILY_PICK_RETRY_MINUTES", "15")
    pick_scheduler.DAILY_PICK_RETRY_MINUTES = 15

    sched = pick_scheduler.DailyPickScheduler()
    _arm_daily_sched(sched)
    result = sched._tick(reschedule=True)
    assert result["ok"] is False
    assert holds
    assert scheduled
    assert scheduled[0][0] == pick_scheduler.DAILY_JOB_ID
    assert scheduled[0][1] == 15 * 60
    assert result["next_delay_seconds"] == 15 * 60


def test_daily_tick_uses_slot_when_today_ready(monkeypatch):
    pick_scheduler.stop_pick_schedulers()
    pick_scheduler._STOPPING.clear()  # tests reset with stop, then run as a restart would
    scheduled = []

    monkeypatch.setattr(
        "internal.council.daily_pick_engine.get_or_create_today_pick",
        lambda subnets, market_context=None, force=False, is_cancelled=None, feed_source=None: {
            "action": "HOLD",
            "date": "2026-08-03",
            "pick": None,
        },
    )
    monkeypatch.setattr(pick_scheduler, "_load_subnets_with_source", lambda: ([{"netuid": 1}], "taomarketcap"))
    monkeypatch.setattr(pick_scheduler, "_market_context", lambda _s: {})
    monkeypatch.setattr(pick_scheduler, "_today_pick_ready", lambda: True)
    monkeypatch.setattr(pick_scheduler, "_write_scheduler_state", lambda extra=None: None)
    monkeypatch.setattr(
        pick_scheduler, "_seconds_until_daily_slot", lambda: 12_345.0
    )
    monkeypatch.setattr(
        pick_scheduler,
        "schedule_in_seconds",
        lambda job_id, func, seconds: scheduled.append((job_id, seconds)),
    )

    sched = pick_scheduler.DailyPickScheduler()
    _arm_daily_sched(sched)
    result = sched._tick(reschedule=True)
    assert result["ok"] is True
    assert scheduled[0][1] == 12_345.0


def test_daily_tick_timeout_writes_scheduler_hold(monkeypatch):
    pick_scheduler.stop_pick_schedulers()
    pick_scheduler._STOPPING.clear()  # tests reset with stop, then run as a restart would
    holds = []

    def _hang(*_a, **_k):
        import time

        time.sleep(12)
        return {"action": "HOLD"}

    monkeypatch.setattr(
        "internal.council.daily_pick_engine.get_or_create_today_pick", _hang
    )
    monkeypatch.setattr(
        "internal.council.daily_pick_engine.write_scheduler_hold",
        lambda reason: holds.append(reason) or {
            "action": "HOLD",
            "date": "2026-08-03",
            "scheduler_hold": True,
        },
    )
    monkeypatch.setattr(pick_scheduler, "_load_subnets_with_source", lambda: ([{"netuid": 1}], "taomarketcap"))
    monkeypatch.setattr(pick_scheduler, "_market_context", lambda _s: {})
    monkeypatch.setattr(pick_scheduler, "_today_pick_ready", lambda: False)
    monkeypatch.setattr(pick_scheduler, "_write_scheduler_state", lambda extra=None: None)
    monkeypatch.setattr(pick_scheduler, "schedule_in_seconds", lambda *_a, **_k: None)
    pick_scheduler.DAILY_PICK_TICK_TIMEOUT_SECONDS = 5

    sched = pick_scheduler.DailyPickScheduler()
    _arm_daily_sched(sched)
    result = sched._tick(reschedule=False)
    assert holds, result
    assert result.get("scheduler_hold") is True
    assert "timed out" in str(result.get("error") or holds[0])


def test_daily_tick_timeout_then_immediate_retry_starts_new_worker(monkeypatch, caplog):
    """After timeout, the next tick must start fresh work — not skip forever."""
    import logging

    caplog.set_level(logging.INFO, logger="process_memory")
    monkeypatch.setattr("internal.process_memory.read_rss_kb", lambda pid=None: 1000)
    monkeypatch.setattr("internal.run_mode.get_run_mode", lambda: "worker")
    pick_scheduler.stop_pick_schedulers()
    pick_scheduler._STOPPING.clear()  # tests reset with stop, then run as a restart would
    calls = {"n": 0}
    second_started = threading.Event()

    def _slow_then_fast(subnets, market_context=None, force=False, is_cancelled=None, feed_source=None):
        calls["n"] += 1
        if calls["n"] == 1:
            import time

            time.sleep(12)
            return {"action": "HOLD", "date": "2026-08-03", "pick": None}
        second_started.set()
        return {"action": "HOLD", "date": "2026-08-03", "pick": None}

    monkeypatch.setattr(
        "internal.council.daily_pick_engine.get_or_create_today_pick",
        _slow_then_fast,
    )
    monkeypatch.setattr(
        "internal.council.daily_pick_engine.write_scheduler_hold",
        lambda reason: {
            "action": "HOLD",
            "date": "2026-08-03",
            "scheduler_hold": True,
        },
    )
    monkeypatch.setattr(pick_scheduler, "_load_subnets_with_source", lambda: ([{"netuid": 1}], "taomarketcap"))
    monkeypatch.setattr(pick_scheduler, "_market_context", lambda _s: {})
    monkeypatch.setattr(pick_scheduler, "_today_pick_ready", lambda: False)
    monkeypatch.setattr(pick_scheduler, "_write_scheduler_state", lambda extra=None: None)
    monkeypatch.setattr(pick_scheduler, "schedule_in_seconds", lambda *_a, **_k: None)
    pick_scheduler.DAILY_PICK_TICK_TIMEOUT_SECONDS = 5

    sched = pick_scheduler.DailyPickScheduler()
    _arm_daily_sched(sched)
    first = sched._tick(reschedule=False)
    assert "timed out" in str(first.get("error") or "")

    second = sched._tick(reschedule=False)
    assert second.get("skipped") == "previous_cycle_inflight"
    assert calls["n"] == 1
    assert "name=daily_pick_scheduler:load_subnets phase=end" in caplog.text
    assert "name=daily_pick_scheduler phase=end" not in caplog.text
    sched._inflight_future.result(timeout=15)
    assert "name=daily_pick_scheduler phase=end" in caplog.text

    third = sched._tick(reschedule=False)
    assert calls["n"] >= 2
    assert second_started.wait(timeout=2)
    assert third.get("skipped") != "previous_cycle_inflight"


def test_daily_tick_timeout_schedules_retry_not_slot_when_disk_ready(monkeypatch):
    """Timeout must retry in 15m even if a zombie wrote a finished HOLD to disk."""
    pick_scheduler.stop_pick_schedulers()
    pick_scheduler._STOPPING.clear()  # tests reset with stop, then run as a restart would
    scheduled = []

    def _hang(*_a, **_k):
        import time

        time.sleep(12)
        return {"action": "HOLD", "date": "2026-08-03", "pick": None}

    monkeypatch.setattr(
        "internal.council.daily_pick_engine.get_or_create_today_pick", _hang
    )
    monkeypatch.setattr(
        "internal.council.daily_pick_engine.write_scheduler_hold",
        lambda reason: {
            "action": "HOLD",
            "date": "2026-08-03",
            "scheduler_hold": True,
        },
    )
    monkeypatch.setattr(pick_scheduler, "_load_subnets_with_source", lambda: ([{"netuid": 1}], "taomarketcap"))
    monkeypatch.setattr(pick_scheduler, "_market_context", lambda _s: {})
    monkeypatch.setattr(pick_scheduler, "_today_pick_ready", lambda: True)
    monkeypatch.setattr(pick_scheduler, "_write_scheduler_state", lambda extra=None: None)
    monkeypatch.setattr(
        pick_scheduler,
        "schedule_in_seconds",
        lambda job_id, func, seconds: scheduled.append((job_id, seconds)),
    )
    monkeypatch.setenv("DAILY_PICK_RETRY_MINUTES", "15")
    pick_scheduler.DAILY_PICK_RETRY_MINUTES = 15
    pick_scheduler.DAILY_PICK_TICK_TIMEOUT_SECONDS = 5

    sched = pick_scheduler.DailyPickScheduler()
    _arm_daily_sched(sched)
    result = sched._tick(reschedule=True)

    assert "timed out" in str(result.get("error") or "")
    assert result.get("today_ready") is False
    assert scheduled
    assert scheduled[0][1] == 15 * 60
    assert result["next_delay_seconds"] == 15 * 60


def test_seconds_until_next_daily_tick_branches():
    assert pick_scheduler._seconds_until_next_daily_tick(today_ready=False) == float(
        max(1, min(pick_scheduler.DAILY_PICK_RETRY_MINUTES, 120)) * 60
    )

def test_boot_wires_pick_schedulers():
    boot = Path("internal/background_boot.py").read_text(encoding="utf-8")
    assert "_start_pick_schedulers" in boot
    assert "start_pick_schedulers" in boot
    assert "stop_pick_schedulers" in boot
    # Still read-only hydrate API
    server = Path("server.py").read_text(encoding="utf-8")
    # api_daily_pick must not call get_or_create on the GET path — coarse guard
    assert "def api_daily_pick" in server or "@app.get(\"/api/daily-pick\")" in server


def test_attach_council_prediction_uses_timezone_utc():
    """Regression: datetime imported as _dt must not call _dt.timezone."""
    from internal.council import state_vector as sv

    src = Path(sv.__file__).read_text(encoding="utf-8")
    assert "_dt.timezone" not in src
    assert "timezone as _tz" in src


def test_daily_start_schedules_when_persisted_lifecycle_started(monkeypatch):
    pick_scheduler.stop_pick_schedulers()
    pick_scheduler._STOPPING.clear()  # tests reset with stop, then run as a restart would
    scheduled = []
    monkeypatch.setattr(
        pick_scheduler,
        "schedule_in_seconds",
        lambda job_id, func, seconds: scheduled.append((job_id, seconds)),
    )
    sched = pick_scheduler.DailyPickScheduler()
    _arm_daily_sched(sched)
    sched.liveness.start()
    assert sched.liveness.snapshot().get("lifecycle") == "started"
    out = sched.start(immediate=False)
    assert scheduled
    assert scheduled[0][0] == pick_scheduler.DAILY_JOB_ID
    assert out["started"] is False
    assert out["reason"] == "already running"


def test_hour_start_schedules_when_persisted_lifecycle_started(monkeypatch):
    pick_scheduler.stop_pick_schedulers()
    pick_scheduler._STOPPING.clear()  # tests reset with stop, then run as a restart would
    scheduled = []
    monkeypatch.setattr(
        pick_scheduler,
        "schedule_in_seconds",
        lambda job_id, func, seconds: scheduled.append((job_id, seconds)),
    )
    sched = pick_scheduler.HourPickScheduler(refresh_minutes=180)
    _arm_hour_sched(sched)
    sched.liveness.start()
    assert sched.liveness.snapshot().get("lifecycle") == "started"
    out = sched.start(immediate=False)
    assert scheduled
    assert scheduled[0][0] == pick_scheduler.HOUR_JOB_ID
    assert out["started"] is False
    assert out["reason"] == "already running"


def test_daily_run_once_rearms_when_singleton(monkeypatch):
    pick_scheduler.stop_pick_schedulers()
    pick_scheduler._STOPPING.clear()  # tests reset with stop, then run as a restart would
    scheduled = []
    monkeypatch.setattr(
        "internal.council.daily_pick_engine.get_or_create_today_pick",
        lambda subnets, market_context=None, force=False, is_cancelled=None, feed_source=None: {
            "action": "HOLD",
            "date": "2026-08-29",
            "pick": None,
        },
    )
    monkeypatch.setattr(pick_scheduler, "_load_subnets_with_source", lambda: ([{"netuid": 1}], "taomarketcap"))
    monkeypatch.setattr(pick_scheduler, "_market_context", lambda _s: {})
    monkeypatch.setattr(pick_scheduler, "_today_pick_ready", lambda: True)
    monkeypatch.setattr(pick_scheduler, "_write_scheduler_state", lambda extra=None: None)
    monkeypatch.setattr(pick_scheduler, "_record_ab_benchmark", lambda *_a, **_k: None)
    monkeypatch.setattr(
        pick_scheduler,
        "schedule_in_seconds",
        lambda job_id, func, seconds: scheduled.append((job_id, seconds)),
    )
    sched = pick_scheduler.DailyPickScheduler()
    _arm_daily_sched(sched)
    result = sched.run_once()
    assert result["ok"] is True
    assert scheduled
    assert scheduled[0][0] == pick_scheduler.DAILY_JOB_ID


def test_hour_run_once_rearms_when_singleton(monkeypatch):
    pick_scheduler.stop_pick_schedulers()
    pick_scheduler._STOPPING.clear()  # tests reset with stop, then run as a restart would
    scheduled = []
    monkeypatch.setattr(
        "internal.council.hourly_pick.select_hourly_pick",
        lambda subnets, ctx, **_kw: {"subnet": {"netuid": 3}, "final_confidence": 0.4},
    )
    monkeypatch.setattr(pick_scheduler, "_record_hour_pick", lambda *_a, **_k: None)
    monkeypatch.setattr(pick_scheduler, "_load_subnets_with_source", lambda: ([{"netuid": 3}], "taomarketcap"))
    monkeypatch.setattr(pick_scheduler, "_market_context", lambda _s: {})
    monkeypatch.setattr(pick_scheduler, "_record_ab_benchmark", lambda *_a, **_k: None)
    monkeypatch.setattr(
        pick_scheduler,
        "schedule_in_seconds",
        lambda job_id, func, seconds: scheduled.append((job_id, seconds)),
    )
    sched = pick_scheduler.HourPickScheduler(refresh_minutes=180)
    _arm_hour_sched(sched)
    result = sched.run_once()
    assert result["ok"] is True
    assert scheduled
    assert scheduled[0][0] == pick_scheduler.HOUR_JOB_ID
    assert scheduled[0][1] == 180 * 60


def test_daily_run_once_does_not_schedule_when_not_singleton(monkeypatch):
    pick_scheduler.stop_pick_schedulers()
    pick_scheduler._STOPPING.clear()  # tests reset with stop, then run as a restart would
    scheduled = []
    monkeypatch.setattr(
        "internal.council.daily_pick_engine.get_or_create_today_pick",
        lambda subnets, market_context=None, force=False, is_cancelled=None, feed_source=None: {
            "action": "HOLD",
            "date": "2026-08-29",
            "pick": None,
        },
    )
    monkeypatch.setattr(pick_scheduler, "_load_subnets_with_source", lambda: ([{"netuid": 1}], "taomarketcap"))
    monkeypatch.setattr(pick_scheduler, "_market_context", lambda _s: {})
    monkeypatch.setattr(pick_scheduler, "_today_pick_ready", lambda: True)
    monkeypatch.setattr(pick_scheduler, "_write_scheduler_state", lambda extra=None: None)
    monkeypatch.setattr(pick_scheduler, "_record_ab_benchmark", lambda *_a, **_k: None)
    monkeypatch.setattr(
        pick_scheduler,
        "schedule_in_seconds",
        lambda job_id, func, seconds: scheduled.append((job_id, seconds)),
    )
    sched = pick_scheduler.DailyPickScheduler()
    result = sched.run_once()
    assert result["ok"] is True
    assert scheduled == []


def _hour_tick_fixture(monkeypatch, record):
    pick_scheduler.stop_pick_schedulers()
    pick_scheduler._STOPPING.clear()  # tests reset with stop, then run as a restart would
    scheduled = []
    monkeypatch.setattr(
        "internal.council.hourly_pick.select_hourly_pick",
        lambda subnets, ctx, **_kw: {"subnet": {"netuid": 3}, "final_confidence": 0.4},
    )
    monkeypatch.setattr(pick_scheduler, "_record_hour_pick", record)
    monkeypatch.setattr(pick_scheduler, "_load_subnets_with_source", lambda: ([{"netuid": 3}], "taomarketcap"))
    monkeypatch.setattr(pick_scheduler, "_market_context", lambda _s: {})
    monkeypatch.setattr(pick_scheduler, "_reconcile_judge_positions_for_tick", lambda _o: None)
    monkeypatch.setattr(
        pick_scheduler,
        "schedule_in_seconds",
        lambda job_id, func, seconds: scheduled.append(seconds),
    )
    sched = pick_scheduler.HourPickScheduler(refresh_minutes=180)
    _arm_hour_sched(sched)
    return sched, scheduled


def test_hour_failed_tick_retries_soon(monkeypatch):
    sched, scheduled = _hour_tick_fixture(monkeypatch, lambda *_a: "failed")
    monkeypatch.setattr(pick_scheduler, "_record_ab_benchmark", lambda *_a, **_k: None)
    result = sched._tick()
    assert result["ok"] is False
    assert scheduled == [15 * 60]


def test_hour_benchmark_runs_after_pick_is_recorded(monkeypatch):
    order = []
    sched, _ = _hour_tick_fixture(monkeypatch, lambda *_a: order.append("record"))
    monkeypatch.setattr(pick_scheduler, "_record_ab_benchmark", lambda *_a, **_k: order.append("benchmark"))
    sched.run_once()
    assert order == ["record", "benchmark"]


def test_hour_slow_benchmark_keeps_recorded_pick_and_does_not_retry(monkeypatch):
    release = threading.Event()
    records = []
    sched, scheduled = _hour_tick_fixture(monkeypatch, lambda *_a: records.append(1))
    monkeypatch.setattr(pick_scheduler, "HOUR_PICK_TICK_TIMEOUT_SECONDS", 5)
    monkeypatch.setattr(pick_scheduler, "_record_ab_benchmark", lambda *_a, **_k: release.wait(30))
    try:
        result = sched.run_once()
    finally:
        release.set()
        if sched._inflight_future is not None:
            try:
                sched._inflight_future.result(timeout=5)
            except Exception:
                pass
    assert records == [1]
    assert result["ok"] is True
    assert "timed out" in result["ab_benchmark_error"]
    assert scheduled == [180 * 60]


def test_score_all_subnets_loads_judge_weights_once(monkeypatch):
    from internal.judges import subnet_judges, weights

    calls = []
    monkeypatch.setattr(
        weights,
        "normalized_judge_weights",
        lambda *_a, **_k: calls.append(1) or dict(weights.DEFAULT_JUDGE_WEIGHTS),
    )
    rows = [{"netuid": i, "name": f"SN{i}", "price": 1.0} for i in (1, 2, 3)]
    out = subnet_judges.score_all_subnets(rows, market_context={})
    assert len(out) == 3 and not any("error" in r for r in out)
    assert len(calls) == 1


@pytest.mark.parametrize("cached", [False, True])
def test_load_judge_weights_does_not_copy_soul_map(monkeypatch, tmp_path, cached):
    import copy

    from internal.judges.weights import load_judge_weights
    from internal.store import soul_map_io

    path = str(tmp_path / "soul_map.json")
    soul_map_io.write_soul_map(lambda blob: blob.update({"history": [{"a": 1}]}), path=path)
    soul_map_io._cache.clear()
    if cached:
        soul_map_io.read_soul_map(path, copy_blob=False)
    copies = []
    real = copy.deepcopy
    monkeypatch.setattr(copy, "deepcopy", lambda x, *a: copies.append(x) or real(x, *a))
    load_judge_weights(path)
    assert not [c for c in copies if isinstance(c, dict) and "history" in c]


def test_market_context_makes_no_macro_overlay_calls(monkeypatch):
    import server as srv

    calls = []
    monkeypatch.setattr(
        "internal.integrations.macro_overlay.build_macro_overlay",
        lambda **_kw: calls.append(1) or {},
    )
    monkeypatch.setattr(srv, "_market_mood_proxy", lambda _s: 0.0)
    ctx = srv._market_context_with_weights([])
    assert calls == []
    assert "macro_overlay" not in ctx


def test_hour_timeout_reports_stall_to_liveness_and_logs(monkeypatch, caplog):
    import logging

    release = threading.Event()
    sched, scheduled = _hour_tick_fixture(monkeypatch, lambda *_a: None)
    monkeypatch.setattr(pick_scheduler, "HOUR_PICK_TICK_TIMEOUT_SECONDS", 5)
    monkeypatch.setattr(
        "internal.council.hourly_pick.select_hourly_pick",
        lambda *_a, **_k: release.wait(30) or {},
    )
    monkeypatch.setattr(pick_scheduler, "_record_ab_benchmark", lambda *_a, **_k: None)
    with caplog.at_level(logging.WARNING, logger="internal.council.pick_scheduler"):
        try:
            result = sched._tick()
        finally:
            release.set()
            if sched._inflight_future is not None:
                try:
                    sched._inflight_future.result(timeout=5)
                except Exception:
                    pass
    assert result["ok"] is False
    assert "select_pick" in (result.get("stall") or "")
    snap = sched.liveness.snapshot()
    assert "select_pick" in (snap.get("last_error") or "")
    assert any("select_pick" in rec.getMessage() for rec in caplog.records)
    assert scheduled == [15 * 60]


def test_enrich_scoring_context_dispositions_isolated_from_cache(tmp_path, monkeypatch):
    from internal.council import scoring_context, weights
    from internal.store import soul_map_io

    path = str(tmp_path / "soul_map.json")
    soul_map_io.write_soul_map(
        lambda blob: blob.update(
            {
                "soul_map_state": {
                    "message_intel_dispositions": {
                        "7": {"disposition": "bullish", "confidence": 0.8}
                    }
                }
            }
        ),
        path=path,
    )
    soul_map_io._cache.clear()
    monkeypatch.setattr(weights, "SOUL_MAP_PATH", path)

    ctx = scoring_context.enrich_scoring_market_context({})
    ctx["soul_map_dispositions_by_netuid"]["7"]["disposition"] = "mutated"

    cached = soul_map_io.read_soul_map(path, copy_blob=False)
    assert cached["soul_map_state"]["message_intel_dispositions"]["7"]["disposition"] == "bullish"


def test_score_subnet_for_hour_uses_hoisted_impact_strength(monkeypatch):
    from internal.council import state_vector
    from internal.store import soul_map_io

    reads = []
    real_read = soul_map_io.read_soul_map

    def _spy_read(*args, **kwargs):
        reads.append(1)
        return real_read(*args, **kwargs)

    monkeypatch.setattr(soul_map_io, "read_soul_map", _spy_read)
    ctx = {
        "impact_strength": 0.75,
        "signal_weights": {"hour": {}, "day": {}},
        "soul_map_dispositions_by_netuid": {},
        "scenario_memory_scenarios": [],
        "skip_pump_overlay": True,
    }
    sn = {
        "netuid": 12,
        "name": "SN12",
        "price": 0.25,
        "price_change_24h": 5.0,
        "volume_24h": 500.0,
        "market_cap": 10000.0,
        "tao_in": 2000.0,
    }
    out = state_vector.score_subnet_for_hour(sn, ctx)
    assert isinstance(out, dict) and "total_score" in out
    assert reads == []


def test_score_all_subnets_degrades_judge_weights_once(monkeypatch):
    from internal.judges import subnet_judges, weights

    calls = []

    def _fail(*_a, **_k):
        calls.append(1)
        raise RuntimeError("weights boom")

    monkeypatch.setattr(weights, "normalized_judge_weights", _fail)
    rows = [{"netuid": i, "name": f"SN{i}", "price": 1.0} for i in (1, 2, 3)]
    out = subnet_judges.score_all_subnets(rows, market_context={})
    assert len(out) == 3
    assert len(calls) == 1
    assert all(r["consensus"].get("weights_degraded") is True for r in out)


def test_hour_failed_save_stays_failed_when_benchmark_times_out(monkeypatch):
    release = threading.Event()
    sched, scheduled = _hour_tick_fixture(monkeypatch, lambda *_a: "failed")
    monkeypatch.setattr(pick_scheduler, "HOUR_PICK_TICK_TIMEOUT_SECONDS", 5)
    monkeypatch.setattr(pick_scheduler, "_record_ab_benchmark", lambda *_a, **_k: release.wait(30))
    try:
        result = sched._tick()
    finally:
        release.set()
        sched._inflight_future.result(timeout=10)
    assert result["ok"] is False
    assert "timed out" in result["error"]
    assert scheduled == [15 * 60]


def test_hour_save_that_lands_after_the_timeout_is_not_picked_again(monkeypatch):
    release = threading.Event()
    records = []
    sched, scheduled = _hour_tick_fixture(
        monkeypatch, lambda *_a: records.append(1) or release.wait(30) and "recorded"
    )
    monkeypatch.setattr(pick_scheduler, "HOUR_PICK_TICK_TIMEOUT_SECONDS", 5)
    monkeypatch.setattr(pick_scheduler, "_record_ab_benchmark", lambda *_a, **_k: None)
    try:
        first = sched._tick()
    finally:
        release.set()
    sched._inflight_future.result(timeout=5)
    second = sched._tick()
    assert records == [1]
    assert first["ok"] is False and second["ok"] is True
    assert second["netuid"] == 3
    assert scheduled == [15 * 60, 180 * 60]
    sched._tick()
    assert records == [1, 1]


def test_hour_pick_is_not_repeated_by_a_new_process_in_the_same_hour(monkeypatch, tmp_path):
    from internal.learning import predictions_store

    monkeypatch.setattr(predictions_store, "PREDICTIONS_PATH", str(tmp_path / "predictions.json"))
    monkeypatch.setattr("internal.council.pick_history.PICK_HISTORY_PATH", str(tmp_path / "pick_history.json"))
    predictions_store.append_prediction({
        "id": "late", "netuid": 9, "horizon_type": "hour", "status": "pending",
        "pick_source": "council", "signal_source": "momentum", "reference_price": 1.0,
        "created_at": datetime.now(timezone.utc).isoformat(),
    })
    records = []
    sched, _ = _hour_tick_fixture(monkeypatch, lambda *_a: records.append(1) or "recorded")
    monkeypatch.setattr(pick_scheduler, "_record_ab_benchmark", lambda *_a, **_k: None)
    result = sched._tick()
    assert records == []
    assert result["ok"] is True and result["netuid"] == 9


def test_hour_pick_prior_row_still_reconciles_judge_positions(monkeypatch, tmp_path):
    from internal.learning import predictions_store

    monkeypatch.setattr(predictions_store, "PREDICTIONS_PATH", str(tmp_path / "predictions.json"))
    monkeypatch.setattr("internal.council.pick_history.PICK_HISTORY_PATH", str(tmp_path / "pick_history.json"))
    predictions_store.append_prediction({
        "id": "late", "netuid": 9, "horizon_type": "hour", "status": "pending",
        "pick_source": "council", "signal_source": "momentum", "reference_price": 1.0,
        "created_at": datetime.now(timezone.utc).isoformat(),
    })
    reconcile_calls = []

    def _reconcile(out):
        reconcile_calls.append(1)
        out["reconcile_ok"] = True

    records = []
    sched, _ = _hour_tick_fixture(monkeypatch, lambda *_a: records.append(1) or "recorded")
    monkeypatch.setattr(pick_scheduler, "_reconcile_judge_positions_for_tick", _reconcile)
    monkeypatch.setattr(pick_scheduler, "_start_judge_reconcile_off_clock", REAL_SWEEP)
    monkeypatch.setattr(pick_scheduler, "_record_ab_benchmark", lambda *_a, **_k: None)
    result = sched._tick()
    assert records == []
    assert result["ok"] is True
    # The sweep runs off the pick's clock, on its own thread.
    deadline = time.monotonic() + 10
    while not (reconcile_calls and not pick_scheduler._JUDGE_RECONCILE_LOCK.locked()):
        assert time.monotonic() < deadline, "judge sweep did not run"
        time.sleep(0.02)
    assert reconcile_calls == [1]


def test_hour_tick_fails_instead_of_picking_when_the_ledger_is_unreadable(monkeypatch):
    from internal.learning import predictions_db

    def _broken(*_a, **_k):
        raise OSError("disk read error")
        yield

    monkeypatch.setattr(predictions_db, "iter_rows", _broken)
    records = []
    sched, scheduled = _hour_tick_fixture(monkeypatch, lambda *_a: records.append(1) or "recorded")
    result = sched._tick()
    assert records == []
    assert result["ok"] is False
    assert scheduled == [15 * 60]


@pytest.mark.parametrize("other", [
    {"pick_source": "pump_lead"},
    {"pick_source": "council_shadow", "shadow": True},
    {"pick_source": "council", "horizon_type": "day"},
])
def test_hour_pick_is_not_blocked_by_other_pending_rows(monkeypatch, tmp_path, other):
    from internal.learning import predictions_store

    monkeypatch.setattr(predictions_store, "PREDICTIONS_PATH", str(tmp_path / "predictions.json"))
    predictions_store.append_prediction({
        "id": "other", "netuid": 9, "horizon_type": "hour", "status": "pending", "reference_price": 1.0,
        "created_at": datetime.now(timezone.utc).isoformat(), **other,
    })
    records = []
    sched, _ = _hour_tick_fixture(monkeypatch, lambda *_a: records.append(1) or "recorded")
    monkeypatch.setattr(pick_scheduler, "_record_ab_benchmark", lambda *_a, **_k: None)
    sched._tick()
    assert records == [1]
