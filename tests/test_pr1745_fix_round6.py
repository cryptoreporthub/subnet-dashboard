"""PR #1745 Fix Round 6 — abandon handshake, slot timing, reschedule, empty cancel."""

from __future__ import annotations

import threading
import time

import internal.council.daily_pick_engine as engine
import internal.council.pick_scheduler as pick_scheduler
from internal import heavy_job_gate


def test_empty_subnets_respects_is_cancelled_before_save(tmp_path, monkeypatch):
  path = tmp_path / "daily_picks.json"
  monkeypatch.setattr(engine, "DAILY_PICKS_PATH", str(path))
  save_calls = {"n": 0}
  real_save = engine._save

  def counting_save(records, save_path=None, **kwargs):
    save_calls["n"] += 1
    return real_save(records, save_path, **kwargs)

  monkeypatch.setattr(engine, "_save", counting_save)
  recorded = {"n": 0}
  monkeypatch.setattr(
    "internal.learning.prediction_loop.record_hold_decision",
    lambda *_a, **_k: recorded.__setitem__("n", recorded["n"] + 1),
  )

  out = engine.get_or_create_today_pick([], {}, is_cancelled=lambda: True)

  assert out is None
  assert save_calls["n"] == 0
  assert not path.exists()
  assert recorded["n"] == 0


def test_slot_release_after_abandon_peer_sees_abandoned_not_busy(monkeypatch):
  pick_scheduler.stop_pick_schedulers()
  pick_scheduler._STOPPING.clear()  # tests reset with stop, then run as a restart would
  heavy_job_gate.reset_for_tests()
  gate_ev = threading.Event()
  release = threading.Event()
  peer = {}
  sched = None

  def slow_hold(reason):
    gate_ev.set()
    time.sleep(0.3)
    return {"action": "HOLD", "date": "2026-08-03", "scheduler_hold": True}

  def hang(*_a, **_k):
    release.wait(timeout=12)
    return {"action": "HOLD", "date": "2026-08-03", "pick": None}

  monkeypatch.setattr("internal.council.daily_pick_engine.get_or_create_today_pick", hang)
  monkeypatch.setattr("internal.council.daily_pick_engine.write_scheduler_hold", slow_hold)
  monkeypatch.setattr(pick_scheduler, "_load_subnets_with_source", lambda: ([{"netuid": 1}], "taomarketcap"))
  monkeypatch.setattr(pick_scheduler, "_market_context", lambda _s: {})
  monkeypatch.setattr(pick_scheduler, "_today_pick_ready", lambda: False)
  monkeypatch.setattr(pick_scheduler, "_write_scheduler_state", lambda extra=None: None)
  monkeypatch.setattr(pick_scheduler, "_record_ab_benchmark", lambda *a, **k: None)
  monkeypatch.setattr(pick_scheduler, "schedule_in_seconds", lambda *_a, **_k: None)
  monkeypatch.setattr(pick_scheduler, "DAILY_PICK_TICK_TIMEOUT_SECONDS", 5)

  def peer_acquire():
    gate_ev.wait(10)
    with heavy_job_gate.heavy_job_slot("prediction_resolver") as acquired:
      peer["acquired"] = acquired
      if not acquired:
        peer["reason"] = heavy_job_gate.last_reject_reason()

  t = threading.Thread(target=peer_acquire, daemon=True)
  t.start()
  try:
    sched = pick_scheduler.DailyPickScheduler()
    sched._tick(reschedule=False)
    t.join(3)
    assert peer.get("acquired") is False
    assert peer.get("reason") == "abandoned_work_running"
  finally:
    release.set()
    if sched is not None and sched._inflight_future is not None:
      try:
        sched._inflight_future.result(timeout=5)
      except Exception:
        pass
    t.join(3)
    heavy_job_gate.reset_for_tests()


def test_daily_run_once_failure_does_not_rearm_when_singleton(monkeypatch):
  pick_scheduler.stop_pick_schedulers()
  pick_scheduler._STOPPING.clear()  # tests reset with stop, then run as a restart would
  scheduled = []
  monkeypatch.setattr(
    pick_scheduler,
    "schedule_in_seconds",
    lambda job_id, func, seconds: scheduled.append((job_id, seconds)),
  )

  def boom(*_a, **_k):
    raise RuntimeError("simulated tick failure")

  monkeypatch.setattr("internal.council.daily_pick_engine.get_or_create_today_pick", boom)
  monkeypatch.setattr(pick_scheduler, "_load_subnets_with_source", lambda: ([{"netuid": 1}], "taomarketcap"))
  monkeypatch.setattr(pick_scheduler, "_market_context", lambda _s: {})
  monkeypatch.setattr(pick_scheduler, "_write_scheduler_state", lambda extra=None: None)
  monkeypatch.setattr(pick_scheduler, "_record_ab_benchmark", lambda *a, **k: None)

  sched = pick_scheduler.DailyPickScheduler()
  with pick_scheduler._lock:
    pick_scheduler._daily = sched
  scheduled.clear()
  out = sched.run_once()
  assert out.get("ok") is not True
  assert scheduled == []


def test_hour_pick_timeout_bumps_work_generation_and_cancels_late_record(monkeypatch):
  pick_scheduler.stop_pick_schedulers()
  pick_scheduler._STOPPING.clear()  # tests reset with stop, then run as a restart would
  heavy_job_gate.reset_for_tests()
  release = threading.Event()
  record_calls = {"n": 0}

  def slow_pick(*_a, **_k):
    release.wait(timeout=15)
    return {"subnet": {"netuid": 7, "name": "T"}, "final_confidence": 0.5, "action": "long"}

  def skip_record(*_a, **_k):
    record_calls["n"] += 1
    return None

  monkeypatch.setattr("internal.council.hourly_pick.select_hourly_pick", slow_pick)
  monkeypatch.setattr(pick_scheduler, "_record_hour_pick", skip_record)
  monkeypatch.setattr(pick_scheduler, "_record_ab_benchmark", lambda *a, **k: None)
  monkeypatch.setattr(pick_scheduler, "_reconcile_judge_positions_for_tick", lambda *a, **k: None)
  monkeypatch.setattr(
    pick_scheduler,
    "_load_subnets_with_source",
    lambda: ([{"netuid": 7, "price": 1.0}], "taomarketcap"),
  )
  monkeypatch.setattr(pick_scheduler, "_market_context", lambda _s: {})
  monkeypatch.setattr(pick_scheduler, "schedule_in_seconds", lambda *_a, **_k: None)
  monkeypatch.setattr(pick_scheduler, "HOUR_PICK_TICK_TIMEOUT_SECONDS", 5)

  sched = pick_scheduler.HourPickScheduler(refresh_minutes=60)
  with pick_scheduler._lock:
    pick_scheduler._hour = sched
  assert hasattr(sched, "_work_generation")
  gen_before = sched._work_generation

  try:
    res = sched._tick(reschedule=False)
    assert "timed out" in str(res.get("error") or "")
    assert sched._work_generation > gen_before
    release.set()
    if sched._inflight_future is not None:
      try:
        sched._inflight_future.result(timeout=5)
      except Exception:
        pass
    assert record_calls["n"] == 0
  finally:
    release.set()
    if sched._inflight_future is not None:
      try:
        sched._inflight_future.result(timeout=5)
      except Exception:
        pass
    heavy_job_gate.reset_for_tests()


def test_hour_pick_single_record_failure_on_failed_write(liveness_real_soul_map, monkeypatch):
  pick_scheduler.stop_pick_schedulers()
  pick_scheduler._STOPPING.clear()  # tests reset with stop, then run as a restart would
  monkeypatch.setattr(pick_scheduler, "schedule_in_seconds", lambda *_a, **_k: None)
  sched = pick_scheduler.HourPickScheduler(refresh_minutes=60)
  exec_state = {
    "result": {"ok": False, "error": None},
    "work_out": {"pick_record_outcome": "failed"},
  }
  out = sched._hour_tick_after_slot(exec_state, reschedule=False)
  assert out.get("error") == "pick_record_failed"
  assert sched.liveness.snapshot()["consecutive_failures"] == 1


def test_hour_pick_single_record_failure_on_after_slot_exception(monkeypatch):
  """Exception in _hour_tick_after_slot must record failure exactly once (tail only)."""
  pick_scheduler.stop_pick_schedulers()
  pick_scheduler._STOPPING.clear()  # tests reset with stop, then run as a restart would
  monkeypatch.setattr(pick_scheduler, "schedule_in_seconds", lambda *_a, **_k: None)
  sched = pick_scheduler.HourPickScheduler(refresh_minutes=60)
  record_calls = []
  real_record_failure = sched.liveness.record_failure

  def spy_record_failure(**kwargs):
    record_calls.append(kwargs)
    return real_record_failure(**kwargs)

  monkeypatch.setattr(sched.liveness, "record_failure", spy_record_failure)

  class _WorkOutRaisesOnOutcome(dict):
    def get(self, key, default=None):
      if key == "pick_record_outcome":
        raise RuntimeError("simulated bad work_out")
      return super().get(key, default)

  exec_state = {
    "result": {"ok": False, "error": None},
    "work_out": _WorkOutRaisesOnOutcome(),
  }
  out = sched._hour_tick_after_slot(exec_state, reschedule=False)
  assert "simulated bad work_out" in str(out.get("error") or "")
  assert len(record_calls) == 1
