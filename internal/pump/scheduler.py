
"""Boot + periodic pump ladder scanner (mirrors selector scheduler pattern)."""

from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from internal.job_scheduler import cancel_job, schedule_in_seconds
from internal.liveness import LivenessTracker
from internal.process_memory import log_heavy_job_rss
from internal.pump.state import scan_all_subnets

logger = logging.getLogger(__name__)

PUMP_LADDER_REFRESH_MINUTES = int(os.environ.get("PUMP_LADDER_REFRESH_MINUTES", "20"))
PUMP_LADDER_RETRY_MINUTES = int(os.environ.get("PUMP_LADDER_RETRY_MINUTES", "3"))
PUMP_LADDER_BODY_STALL_SECONDS = float(os.environ.get("PUMP_LADDER_BODY_STALL_SECONDS", "600"))
JOB_ID = "pump-ladder-scheduler"

_scheduler: Optional["PumpLadderScheduler"] = None
_lock = threading.Lock()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _result_summary(result: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    if result.get("skipped"):
        out["skipped"] = result.get("skipped")
    for key in ("scanned", "transitions", "phase_counts", "soul_map"):
        if key in result:
            out[key] = result.get(key)
    return out


def _persist_scheduler_meta(
    run_at: str,
    ok: Optional[bool],
    error: Optional[str],
    last_result: Dict[str, Any],
) -> None:
    try:
        from internal.pump.state import load_state, save_state

        data = load_state()
        meta = data.setdefault("meta", {})
        meta["scheduler_last_run_at"] = run_at
        meta["scheduler_last_run_error"] = error
        if last_result:
            meta["scheduler_last_result"] = last_result
        save_state(data)
    except Exception as exc:
        logger.debug("pump ladder scheduler meta persist failed: %s", exc)


def _read_persisted_scheduler_meta() -> Dict[str, Any]:
    try:
        from internal.pump.state import load_state

        meta = load_state().get("meta") or {}
        last_run_at = meta.get("scheduler_last_run_at") or meta.get("last_scan_at")
        last_result = meta.get("scheduler_last_result")
        if not isinstance(last_result, dict):
            last_result = {}
        if not last_result and meta.get("phase_counts"):
            last_result = {"phase_counts": meta.get("phase_counts")}
        return {
            "last_run_at": last_run_at,
            "last_run_error": meta.get("scheduler_last_run_error"),
            "last_result": last_result,
        }
    except Exception:
        return {}


def _needs_fast_retry(result: Dict[str, Any]) -> bool:
    if result.get("ok"):
        return False
    blob = " ".join(str(result.get(k) or "") for k in ("error", "skipped")).lower()
    needles = (
        "interpreter shutdown",
        "scan_in_progress",
        "heavy_job_busy",
        "abandoned_work_running",
        "no subnet signals",
    )
    return any(n in blob for n in needles)


def record_ladder_scan_run(
    result: Dict[str, Any],
    sched: Optional["PumpLadderScheduler"] = None,
) -> None:
    """Record any ladder scan (scheduler tick or kick) into volume meta + in-memory scheduler."""
    run_at = str(result.get("run_at") or _now_iso())
    ok = result.get("ok")
    error = result.get("error")
    last_result = _result_summary(result)
    _persist_scheduler_meta(run_at, ok, error, last_result)

    target = sched
    if target is None:
        with _lock:
            target = _scheduler
    if target is not None:
        target._apply_run_result(run_at, ok, error, last_result, result)


class PumpLadderScheduler:
    def __init__(self, refresh_minutes: int = PUMP_LADDER_REFRESH_MINUTES):
        self.refresh_minutes = refresh_minutes
        self._active = False
        self._last_tick_at: Optional[str] = None
        self._last_error: Optional[str] = None
        self._last_result: Dict[str, Any] = {}
        self.liveness = LivenessTracker(
            name="pump_ladder",
            interval_seconds=max(60, int(refresh_minutes) * 60),
            staleness_factor=2,
            persist=True,
        )

    def start(self, immediate: bool = False) -> Dict[str, Any]:
        with _lock:
            if self._active:
                return {"started": False, "reason": "already running"}
            self._active = True
        self.liveness.start()
        persisted = _read_persisted_scheduler_meta()
        if persisted.get("last_run_at"):
            self._last_tick_at = str(persisted["last_run_at"])
            self._last_error = persisted.get("last_run_error")
            self._last_result = persisted.get("last_result") or {}
        if immediate:
            threading.Thread(target=self._tick, daemon=True).start()
        else:
            self._schedule(5)
        return {"started": True, "refresh_minutes": self.refresh_minutes}

    def stop(self) -> Dict[str, Any]:
        with _lock:
            self._active = False
        cancel_job(JOB_ID)
        return {"stopped": True}

    def state(self) -> Dict[str, Any]:
        snap = self.liveness.snapshot()
        return {
            "running": self._active,
            "refresh_minutes": self.refresh_minutes,
            "last_run_at": self._last_tick_at,
            "last_run_ok": snap["status"] == "ok",
            "last_run_error": self._last_error,
            "last_result": self._last_result,
            "liveness": snap,
        }

    def _apply_run_result(
        self,
        run_at: str,
        ok: Optional[bool],
        error: Optional[str],
        last_result: Dict[str, Any],
        result: Optional[Dict[str, Any]] = None,
    ) -> None:
        result = result or {}
        with _lock:
            self._last_tick_at = run_at
            self._last_error = error
            self._last_result = last_result

        skipped = result.get("skipped")
        if skipped:
            self.liveness.record_skip(str(skipped))
        elif ok:
            self.liveness.record_success(evidence={
                "scanned": last_result.get("scanned", 0),
                "op": "pump_ladder_scan",
            })
        else:
            self.liveness.record_failure(error or result.get("error") or "scan failed")

    def run_once(self) -> Dict[str, Any]:
        return self._tick()

    def _schedule(self, minutes: int) -> None:
        with _lock:
            if not self._active:
                return
        schedule_in_seconds(JOB_ID, self._tick, minutes * 60)

    def _schedule_next(self, result: Dict[str, Any]) -> None:
        if _needs_fast_retry(result):
            self._schedule(PUMP_LADDER_RETRY_MINUTES)
        else:
            self._schedule(self.refresh_minutes)

    def _tick(self) -> Dict[str, Any]:
        from internal.heavy_job_gate import heavy_job_slot, last_reject_reason

        with heavy_job_slot("pump_ladder") as acquired:
            if not acquired:
                skip_reason = last_reject_reason()
                result = {"ok": False, "run_at": _now_iso(), "skipped": skip_reason}
                record_ladder_scan_run(result, sched=self)
                self._schedule_next(result)
                return result
            return self._run_body_bounded()

    def _run_body_bounded(self) -> Dict[str, Any]:
        # ponytail: the body runs on a worker so a wedged scan cannot pin heavy_job_slot.
        # Ceiling: an abandoned body keeps running and can finish late; _scan_lock stops overlap.
        outcome: Dict[str, Any] = {}
        done = threading.Event()
        body_meta: Dict[str, bool] = {"stalled": False}

        def _body() -> None:
            _rss_t0 = time.perf_counter()
            log_heavy_job_rss("pump_ladder", "start", started_at=_rss_t0)
            try:
                try:
                    outcome["result"] = self._tick_body()
                except BaseException as exc:
                    outcome["exc"] = exc
            finally:
                log_heavy_job_rss("pump_ladder", "end", started_at=_rss_t0)
                if body_meta["stalled"]:
                    log_heavy_job_rss(
                        "pump_ladder_abandoned_body",
                        "end",
                        started_at=_rss_t0,
                    )
                done.set()

        body_thread = threading.Thread(target=_body, daemon=True, name="pump-ladder-body")
        body_thread.start()
        if done.wait(timeout=PUMP_LADDER_BODY_STALL_SECONDS):
            if "exc" in outcome:
                raise outcome["exc"]
            return outcome["result"]
        body_meta["stalled"] = True
        from internal.heavy_job_gate import register_abandoned_work

        register_abandoned_work(
            "pump_ladder",
            is_alive=body_thread.is_alive,
            lease_seconds=PUMP_LADDER_BODY_STALL_SECONDS,
        )
        log_heavy_job_rss("pump_ladder_stall_release", "milestone")
        logger.warning(
            "pump ladder tick body stalled >%.0fs; releasing heavy_job_slot",
            PUMP_LADDER_BODY_STALL_SECONDS,
        )
        result = {"ok": False, "run_at": _now_iso(), "error": "tick_body_stalled"}
        record_ladder_scan_run(result, sched=self)
        self._schedule_next(result)
        return result

    def _tick_body(self) -> Dict[str, Any]:
        result: Dict[str, Any] = {"ok": False, "run_at": _now_iso(), "error": None}
        _scan_t0 = time.perf_counter()
        log_heavy_job_rss("pump_ladder_scan", "start", started_at=_scan_t0)
        try:
            try:
                scan = scan_all_subnets()
                result.update(scan)
                result["ok"] = bool(scan.get("ok"))
            except Exception as exc:
                result["error"] = str(exc)
                logger.warning("Pump ladder scan failed: %s", exc)
        finally:
            log_heavy_job_rss("pump_ladder_scan", "end", started_at=_scan_t0)

        record_ladder_scan_run(result, sched=self)
        self._schedule_next(result)
        return result


def start_pump_ladder_scheduler(immediate: bool = False) -> Dict[str, Any]:
    global _scheduler
    with _lock:
        if _scheduler is None:
            _scheduler = PumpLadderScheduler()
    return _scheduler.start(immediate=immediate)


def stop_pump_ladder_scheduler() -> Dict[str, Any]:
    global _scheduler
    sched: Optional[PumpLadderScheduler] = None
    with _lock:
        sched = _scheduler
        _scheduler = None
    if sched is None:
        return {"stopped": False, "reason": "not running"}
    return sched.stop()


def get_pump_ladder_scheduler_state() -> Dict[str, Any]:
    with _lock:
        if _scheduler is None:
            base: Dict[str, Any] = {
                "running": False,
                "refresh_minutes": PUMP_LADDER_REFRESH_MINUTES,
            }
        else:
            base = _scheduler.state()

    persisted = _read_persisted_scheduler_meta()
    merged = dict(base)
    for key in ("last_run_at", "last_run_ok", "last_run_error", "last_result"):
        if merged.get(key) is None and persisted.get(key) is not None:
            merged[key] = persisted[key]
    if not merged.get("last_result"):
        merged["last_result"] = persisted.get("last_result") or {}
    return merged


def ensure_pump_ladder_scheduler(immediate: bool = False) -> Dict[str, Any]:
    """Idempotent start used by analytics/resolver boot hooks."""
    with _lock:
        if _scheduler is not None and _scheduler._active:
            return {"started": False, "reason": "already running"}
    return start_pump_ladder_scheduler(immediate=immediate)
