"""Traffic-independent daily + hour pick schedulers (Learning Loop Phase 1).

Creates today's daily pick and records the hour #1 pick on a timer so the
learning loop does not depend on homepage / top-pick traffic.

GET /api/daily-pick stays read-only — this module is the background author.
"""

from __future__ import annotations

import contextlib
import logging
import math
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterator, Optional, Tuple

from internal.council import stage_trace
from internal.council.publish_gate import is_live_feed
from internal.job_scheduler import cancel_job, schedule_in_seconds
from internal.liveness import LivenessTracker, get_tracker

logger = logging.getLogger(__name__)


HOUR_PICK_TRACKER_NAME = "hour_pick"
DAILY_PICK_TRACKER_NAME = "daily_pick"

DAILY_JOB_ID = "daily-pick-scheduler"
HOUR_JOB_ID = "hour-pick-scheduler"

HOUR_PICK_REFRESH_MINUTES = int(os.environ.get("HOUR_PICK_REFRESH_MINUTES", "180"))
HOUR_PICK_RETRY_MINUTES = int(os.environ.get("HOUR_PICK_RETRY_MINUTES", "15"))
DAILY_PICK_SLOT_UTC_HOUR = int(os.environ.get("DAILY_PICK_SLOT_UTC_HOUR", "0"))
DAILY_PICK_SLOT_UTC_MINUTE = int(os.environ.get("DAILY_PICK_SLOT_UTC_MINUTE", "15"))
# ponytail: one failed cold-start/slot tick must not wait until tomorrow 00:15.
DAILY_PICK_RETRY_MINUTES = int(os.environ.get("DAILY_PICK_RETRY_MINUTES", "15"))
DAILY_PICK_TICK_TIMEOUT_SECONDS = int(os.environ.get("DAILY_PICK_TICK_TIMEOUT_SECONDS", "90"))
HOUR_PICK_TICK_TIMEOUT_SECONDS = int(os.environ.get("HOUR_PICK_TICK_TIMEOUT_SECONDS", "90"))
PICK_SCHEDULER_STATE_PATH = os.environ.get(
    "PICK_SCHEDULER_STATE_PATH", os.path.join("data", "pick_scheduler_state.json")
)

_lock = threading.Lock()
_daily: Optional["DailyPickScheduler"] = None
_hour: Optional["HourPickScheduler"] = None


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _enabled() -> bool:
    return os.environ.get("PICK_SCHEDULER_ENABLED", "on").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def _rss_bookend(name: str) -> contextlib.AbstractContextManager[None]:
    try:
        from internal.process_memory import heavy_job_rss_scope

        return heavy_job_rss_scope(name)
    except ImportError:
        return contextlib.nullcontext()


def _seconds_until_daily_slot() -> float:
    """Seconds until next DAILY_PICK_SLOT_UTC_* (at least 30s)."""
    now = datetime.now(timezone.utc)
    target = now.replace(
        hour=max(0, min(23, DAILY_PICK_SLOT_UTC_HOUR)),
        minute=max(0, min(59, DAILY_PICK_SLOT_UTC_MINUTE)),
        second=0,
        microsecond=0,
    )
    if target <= now:
        target = target + timedelta(days=1)
    return max(30.0, (target - now).total_seconds())


def _seconds_until_next_daily_tick(*, today_ready: bool) -> float:
    """Next-day slot when today is written; otherwise retry soon."""
    if today_ready:
        return _seconds_until_daily_slot()
    retry_m = max(1, min(DAILY_PICK_RETRY_MINUTES, 120))
    return float(retry_m * 60)


def _seconds_until_next_hour_tick(*, refresh_minutes: int, tick_ok: bool) -> float:
    """Full interval when tick succeeded; bounded retry otherwise."""
    if tick_ok:
        return float(refresh_minutes * 60)
    retry_m = max(1, min(HOUR_PICK_RETRY_MINUTES, 120))
    return float(retry_m * 60)


def _today_pick_ready() -> bool:
    """True when today's record is a finished decision (not a scheduler_hold placeholder)."""
    try:
        from internal.council.daily_pick_engine import _find_today, _load

        rec = _find_today(_load())
        if not isinstance(rec, dict):
            return False
        if rec.get("scheduler_hold") or rec.get("hold_kind") == "data":
            return False
        return True
    except Exception:
        return False


def _today_mirror_pending() -> bool:
    """True when any of today's ledger writes has not reached its legacy JSON mirror."""
    try:
        from internal.council.daily_pick_engine import _today_str
        from internal.council_ledger.paths import council_db_path, council_ledger_enabled
        from internal.council_ledger.store import CouncilLedgerReader

        if not council_ledger_enabled():
            return False
        return CouncilLedgerReader(council_db_path()).has_pending_outbox_for_day(_today_str())
    except FileNotFoundError:
        return False
    except Exception as exc:
        logger.warning("ledger pending mirror check failed: %s", exc)
        return False


def _today_drain_only() -> bool:
    """A pending mirror skips re-scoring only when today's decision is already final.

    A pending hold mirror must not: the hold exists to be re-scored.
    """
    if not _today_mirror_pending():
        return False
    try:
        from internal.council.daily_pick_engine import _terminal_pick_from_ledger, _today_str

        return _today_pick_ready() or _terminal_pick_from_ledger(_today_str()) is not None
    except Exception as exc:
        # Fall back to the full tick, which re-arms the timer itself.
        logger.warning("drain-only gate check failed: %s", exc)
        return False


def _drain_ledger_outbox_now() -> None:
    try:
        from internal.council_ledger.outbox import drain_outbox_events
        from internal.council_ledger.paths import council_db_path, council_ledger_enabled
        from internal.council_ledger.store import CouncilLedgerWriter

        if council_ledger_enabled():
            with CouncilLedgerWriter(council_db_path()) as writer:
                drain_outbox_events(writer)
    except Exception as exc:
        logger.warning("ledger outbox drain skipped: %s", exc)


def _write_scheduler_state(
    extra: Optional[Dict[str, Any]] = None, *, trigger: str = "daily_pick_tick"
) -> None:
    """Volume file so web /api/learning/health can see worker scheduler status."""
    from internal.ops.mutation_log import log_mutation

    writer = "_write_scheduler_state"
    path = PICK_SCHEDULER_STATE_PATH
    log_mutation(
        operation="start", path=path, writer_function=writer, trigger=trigger
    )
    try:
        from internal.file_utils import file_lock, safe_write_json

        with file_lock(path):
            # Keep keys other writers stored (e.g. last_tick) unless this write replaces them.
            prior = load_pick_scheduler_state_file() or {}
            payload = {
                **{k: v for k, v in prior.items() if k not in ("enabled", "daily", "hour", "written_at")},
                **get_pick_scheduler_state(),
            }
            if extra:
                payload = {**payload, **extra}
            payload["written_at"] = _now_iso()
            log_mutation(
                operation="temp-write",
                path=path,
                writer_function=writer,
                trigger=trigger,
            )
            safe_write_json(path, payload, indent=2)
            log_mutation(
                operation="rename", path=path, writer_function=writer, trigger=trigger
            )
            log_mutation(
                operation="completed",
                path=path,
                writer_function=writer,
                trigger=trigger,
            )
    except Exception as exc:
        log_mutation(
            operation="failed", path=path, writer_function=writer, trigger=trigger
        )
        logger.warning("pick scheduler state write failed: %s", exc)


def load_pick_scheduler_state_file() -> Optional[Dict[str, Any]]:
    try:
        import json

        with open(PICK_SCHEDULER_STATE_PATH, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _load_subnets_with_source() -> Tuple[Any, Optional[str]]:
    """Lazy ``(subnets, feed_source)`` snapshot for the pick scheduler."""
    try:
        from server import _get_subnets_with_source

        subnets, source = _get_subnets_with_source()
        return subnets or [], source
    except Exception as exc:
        logger.warning("pick scheduler subnet load failed: %s", exc)
        return [], None


def _market_context(subnets: Any) -> Dict[str, Any]:
    try:
        from server import _market_context_with_weights

        return _market_context_with_weights(subnets or [])
    except Exception:
        return {}


def _hour_pick_already_stored() -> Optional[Dict[str, Any]]:
    """This hour's pick, if the ledger already holds one. Survives a restart.

    A save that lands after its tick timed out is only remembered in memory, and the
    ledger dedupes by subnet, so a new process could store a second pick.
    """
    from internal.learning.predictions_store import pending_rows

    cutoff = datetime.now(timezone.utc) - timedelta(hours=1)
    # Unreadable is not "no pick": fail the tick and retry instead of storing a second one.
    for row in pending_rows(fail_closed=True):
        if row.get("pick_source") != "council" or row.get("horizon_type", "hour") != "hour":
            continue
        try:
            created = datetime.fromisoformat(str(row.get("created_at")).replace("Z", "+00:00"))
        except ValueError:
            continue
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        if created > cutoff:
            return row
    return None


def _repair_stored_hour_pick(row: Dict[str, Any]) -> Dict[str, Any]:
    """Make pick history agree with the stored row and report it as this tick's pick."""
    from internal.council import pick_history
    from internal.learning.prediction_loop import PickRecord, PickRecordKind

    stored = PickRecord(PickRecordKind.SKIPPED, prediction=row, reason="duplicate")
    subnet = {"netuid": row.get("netuid")}
    outcome = pick_history.settle_hour_pick_history(stored, {}, subnet)
    return {"pick_record_outcome": outcome, "pick": {"subnet": subnet}}


def _record_hour_pick(pick: Dict[str, Any], subnets: Any, market_context: Dict[str, Any]) -> Optional[str]:
    if not pick:
        return
    try:
        from internal.council import pick_history
        from internal.learning.prediction_loop import record_hold_decision, record_pick

        netuid = None
        sn = pick.get("subnet") if isinstance(pick.get("subnet"), dict) else {}
        if sn:
            netuid = sn.get("netuid")
        subnet_row = next(
            (s for s in (subnets or []) if isinstance(s, dict) and s.get("netuid") == netuid),
            None,
        )
        if not subnet_row:
            subnet_row = dict(sn) if sn else {}
            if netuid is not None:
                subnet_row.setdefault("netuid", netuid)

        if str(pick.get("action") or "").upper() == "HOLD":
            data_hold = pick.get("hold_kind") == "data"
            record_hold_decision(
                candidate=None if data_hold else pick,
                reason=pick.get("hold_reason") or pick.get("reason"),
                horizon_type="hour",
                subnet=subnet_row or None,
                market_context=market_context,
                record_shadow=not data_hold,
            )
            return

        if float(subnet_row.get("price", 0) or 0) <= 0:
            return
        stored = record_pick(
            pick,
            subnet_row,
            horizon_type="hour",
            market_context=market_context,
        )
        return pick_history.settle_hour_pick_history(stored, pick, subnet_row)
    except Exception as exc:
        logger.warning("hour pick learning record failed: %s", exc)
        return "indeterminate"


def _record_ab_benchmark(
    subnets: Any,
    market_context: Dict[str, Any],
    source: str,
    feed_source: Any = None,
) -> Optional[str]:
    """Capture one dynamic-ranking observation without making it request-driven."""
    if not is_live_feed(feed_source):
        return None
    try:
        from internal.council.ab_benchmark import record_snapshot, settle_due_snapshots

        settle_due_snapshots(subnets)
        snapshot = record_snapshot(subnets, market_context, source=source)
        return str(snapshot.get("observation_slot") or snapshot.get("captured_at") or "")
    except Exception as exc:
        logger.warning("A/B benchmark snapshot failed: %s", exc)
        return None


def _prewarm_tmc_before_daily_snapshot() -> None:
    try:
        from internal.indicators.tmc_singleflight import install_once, prewarm

        install_once()
        prewarm()
    except Exception as exc:
        logger.debug("daily pick tmc prewarm skipped: %s", exc)


def _shadow_ledger_parity(
    subnets: Any,
    market_context: Dict[str, Any],
    feed_source: Any,
    legacy_pick: Optional[Dict[str, Any]],
) -> None:
    """Compare pure ledger path to the served pick; never changes the served pick."""
    try:
        from internal.council_ledger.paths import council_ledger_enabled

        if council_ledger_enabled():
            return
    except Exception:
        pass
    if not isinstance(legacy_pick, dict):
        return
    try:
        from internal.council_ledger.scorer import first_parity_mismatch, select_daily_decision_pure
        from internal.council_ledger.snapshot import resolve_scoring_snapshot

        feed_meta = {
            "feed_source_raw": feed_source,
            "market_context": market_context,
            "_universe_snapshot_read": True,
            "snapshot_status": market_context.get("snapshot_status", "ok"),
            "snapshot_degraded": bool(market_context.get("snapshot_degraded")),
        }
        snapshot = resolve_scoring_snapshot(
            list(subnets or []),
            feed_meta,
            as_of=_now_iso(),
        )
        pure = select_daily_decision_pure(snapshot)
        mismatch = first_parity_mismatch(legacy_pick, pure)
        if mismatch:
            field, legacy_val, pure_val = mismatch
            logger.warning(
                "ledger.parity_mismatch field=%s legacy=%r pure=%r netuid=%s",
                field,
                legacy_val,
                pure_val,
                (legacy_pick.get("subnet") or {}).get("netuid"),
            )
    except Exception as exc:
        logger.debug("ledger parity shadow skipped: %s", exc)


def _reconcile_judge_positions_for_tick(result: Dict[str, Any]) -> None:
    """Best-effort reconcile; a lock timeout must not drop the pick."""
    from internal.judges.portfolios import PortfolioLockTimeout
    from internal.learning.prediction_loop import reconcile_judge_positions

    try:
        reconcile_judge_positions()
        result["reconcile_ok"] = True
    except Exception as exc:
        kind = "timed out" if isinstance(exc, PortfolioLockTimeout) else "failed"
        logger.warning("judge position reconcile %s: %s", kind, exc)
        result["reconcile_ok"] = False
        result["reconcile_error"] = str(exc)


_JUDGE_RECONCILE_LOCK = threading.Lock()
# Outcome of the most recent completed sweep (also published as last_judge_sweep).
_JUDGE_RECONCILE_LAST: Dict[str, Any] = {}
# The most recent REAL sweep outcome. Skips never write here, so a skip can show it.
_JUDGE_RECONCILE_LAST_REAL: Dict[str, Any] = {}
_JUDGE_RECONCILE_LAST_LOCK = threading.Lock()
# Set when a sweep was skipped because the lock was busy. The holder runs one more sweep after release.
_JUDGE_SWEEP_PENDING = threading.Event()
# Set by a daily pick whose future is already done; _tick starts the sweep once the slot is free.
# Per calling thread, so overlapping ticks cannot clear or consume each other's flag.
_SWEEP_AFTER_DAILY_SLOT = threading.local()
# When the current sweep started (monotonic), for the "may be stuck" report.
_JUDGE_SWEEP_STARTED_AT: Optional[float] = None
_JUDGE_SWEEP_STARTED_ISO: Optional[str] = None
def _stuck_seconds_from_env() -> float:
    try:
        value = float(os.environ.get("JUDGE_SWEEP_STUCK_SECONDS", "600"))
    except ValueError:
        logger.warning("JUDGE_SWEEP_STUCK_SECONDS is not a number; using 600")
        return 600.0
    if not math.isfinite(value) or value <= 0:
        logger.warning("JUDGE_SWEEP_STUCK_SECONDS must be a positive finite number; using 600")
        return 600.0
    if value > 3600.0:
        logger.warning("JUDGE_SWEEP_STUCK_SECONDS above 3600 is capped at 3600")
        return 3600.0
    return value


JUDGE_SWEEP_STUCK_SECONDS = _stuck_seconds_from_env()


@contextlib.contextmanager
def _timed_step(name: str) -> Iterator[None]:
    """Stage-trace entry plus one log line, so a slow daily pick names its slow step."""
    started = time.monotonic()
    with stage_trace.stage(name):
        try:
            yield
        finally:
            logger.info(
                "daily_pick.step name=%s elapsed_ms=%.0f",
                name,
                (time.monotonic() - started) * 1000,
            )


def _flag_if_still_stuck(started: float) -> None:
    """Runs once the sweep has passed JUDGE_SWEEP_STUCK_SECONDS. Publishes the alert now,
    rather than waiting for the next skip to report it.

    The check and the write both hold _JUDGE_RECONCILE_LAST_LOCK, and the finishing
    sweep clears _JUDGE_SWEEP_STARTED_AT under the same lock, so an alert can't be
    written after a sweep has finished and overwrite its outcome.
    """
    with _JUDGE_RECONCILE_LAST_LOCK:
        if _JUDGE_SWEEP_STARTED_AT != started or not _JUDGE_RECONCILE_LOCK.locked():
            return
        logger.warning("judge sweep has run past %.0fs and may be stuck", JUDGE_SWEEP_STUCK_SECONDS)
        try:
            _write_scheduler_state(
                {"last_judge_sweep": {"reconcile_stuck": True, "started_at": _JUDGE_SWEEP_STARTED_ISO,
                                      "last_real_sweep": _last_real_sweep_outcome()}},
                trigger="judge_sweep",
            )
        except Exception as exc:
            logger.warning("judge sweep stuck alert not published: %s", exc)


JUDGE_SWEEP_GATE_RETRY_SECONDS = 30.0
# The pending gate retry, kept so tests can cancel it between cases.
_JUDGE_GATE_RETRY: Optional[threading.Timer] = None


def _defer_sweep_for_heavy_gate(reason: str) -> None:
    """The shared heavy-job gate is held, so the sweep waits for it instead of running beside it.

    Releases the sweep lock and retries in a short timer. It does not catch up at once,
    because the gate would refuse again straight away. The sweep lock is held on entry, and
    it is released in the finally below on every path.
    """
    global _JUDGE_SWEEP_STARTED_AT, _JUDGE_GATE_RETRY
    retry = None
    try:
        logger.info("judge sweep deferred: %s", reason)
        # Read the saved outcome (may touch disk) before taking the state lock.
        last_real = _last_real_sweep_outcome()
        with _JUDGE_RECONCILE_LAST_LOCK:
            _JUDGE_SWEEP_STARTED_AT = None
            skipped = {"reconcile_skipped": f"waiting for heavy job: {reason}", "finished_at": _now_iso(),
                       "last_real_sweep": last_real}
            _JUDGE_RECONCILE_LAST.clear()
            _JUDGE_RECONCILE_LAST.update(skipped)
            try:
                _write_scheduler_state({"last_judge_sweep": dict(skipped)}, trigger="judge_sweep")
            except Exception as exc:
                logger.warning("judge sweep deferral not published: %s", exc)
        _JUDGE_SWEEP_PENDING.clear()
        retry = threading.Timer(JUDGE_SWEEP_GATE_RETRY_SECONDS, _start_judge_reconcile_off_clock)
        retry.daemon = True
        # Swap the pending retry under the lock, and set it before the sweep lock is released.
        with _JUDGE_RECONCILE_LAST_LOCK:
            if _JUDGE_GATE_RETRY is not None:
                _JUDGE_GATE_RETRY.cancel()
            _JUDGE_GATE_RETRY = retry
    except Exception as exc:
        # Any failure above still leaves the sweep owed, so the next sweep trigger runs it.
        logger.warning("judge sweep retry not armed: %s", exc)
        _JUDGE_SWEEP_PENDING.set()
        retry = None
    finally:
        # Always released, whatever happened above, so later sweeps are never blocked.
        _JUDGE_RECONCILE_LOCK.release()
    if retry is None:
        return
    # A timer for a sweep that was cancelled meanwhile never fires, so starting it is safe.
    # If the thread cannot start, keep the sweep pending so the next sweep trigger still runs it.
    try:
        retry.start()
    except Exception as exc:
        logger.warning("judge sweep retry not started: %s", exc)
        _JUDGE_SWEEP_PENDING.set()


def _run_judge_reconcile_once() -> None:
    """Hold the shared heavy-job slot while the sweep runs, but only for a bounded time.

    The body runs on a worker thread. If it is still running after JUDGE_SWEEP_STUCK_SECONDS,
    this thread gives up the slot and registers the worker as abandoned, with a lease, so a
    hung sweep cannot refuse every heavy job. The body still holds the sweep lock until it
    ends, so a later sweep still cannot overlap it.
    """
    deferred_reason: Optional[str] = None
    handed_off = False  # True once the body thread owns the sweep lock
    try:
        from internal.heavy_job_gate import heavy_job_slot, last_reject_reason, register_abandoned_work

        with heavy_job_slot("judge_sweep") as acquired:
            if not acquired:
                deferred_reason = last_reject_reason("heavy_job_busy")
            else:
                worker = threading.Thread(target=_run_judge_reconcile_body, daemon=False, name="judge-reconcile")
                worker.start()
                handed_off = True
                worker.join(timeout=JUDGE_SWEEP_STUCK_SECONDS)
                if worker.is_alive():
                    logger.warning(
                        "judge sweep still running after %.0fs; releasing the heavy-job slot",
                        JUDGE_SWEEP_STUCK_SECONDS,
                    )
                    register_abandoned_work(
                        "judge_sweep",
                        is_alive=worker.is_alive,
                        lease_seconds=float(JUDGE_SWEEP_STUCK_SECONDS),
                    )
    except Exception as exc:
        logger.warning("judge sweep could not run under the heavy-job slot: %s", exc)
        if not handed_off:
            # The body never started, so this thread still holds the sweep lock.
            _JUDGE_RECONCILE_LOCK.release()
        return
    if deferred_reason is not None:
        _defer_sweep_for_heavy_gate(deferred_reason)


def _run_judge_reconcile_body() -> None:
    """Judge bookkeeping body. Never raises: a failure is logged, not a failed pick."""
    # Logs its own timing: it runs after the tick, so it must not write into the tick's stage trace.
    global _JUDGE_SWEEP_STARTED_AT, _JUDGE_SWEEP_STARTED_ISO, _JUDGE_GATE_RETRY
    started = time.monotonic()
    stuck_timer = None
    outcome: Dict[str, Any] = {}
    try:
        # Inside the try, so the sweep lock is released on every path below.
        with _JUDGE_RECONCILE_LAST_LOCK:
            _JUDGE_SWEEP_STARTED_AT = started
            _JUDGE_SWEEP_STARTED_ISO = _now_iso()
            # A sweep that starts by another route makes any pending gate retry redundant.
            if _JUDGE_GATE_RETRY is not None:
                _JUDGE_GATE_RETRY.cancel()
                _JUDGE_GATE_RETRY = None
        try:
            stuck_timer = threading.Timer(JUDGE_SWEEP_STUCK_SECONDS, _flag_if_still_stuck, args=(started,))
            stuck_timer.daemon = True
            stuck_timer.start()
        except Exception as exc:
            # A missing alert must not leak the lock or stop the sweep.
            logger.warning("judge sweep stuck timer not started: %s", exc)
        _reconcile_judge_positions_for_tick(outcome)
    except Exception as exc:
        logger.warning("judge reconcile crashed: %s", exc)
        outcome = {"reconcile_ok": False, "reconcile_error": str(exc)}
    finally:
        try:
            if stuck_timer is not None:
                stuck_timer.cancel()
        except Exception as exc:
            logger.warning("judge sweep stuck timer not cancelled: %s", exc)
        try:
            with _JUDGE_RECONCILE_LAST_LOCK:
                _JUDGE_SWEEP_STARTED_AT = None
            _publish_judge_sweep_outcome(outcome, started)
        finally:
            # Always released, even if publishing raised above.
            _JUDGE_RECONCILE_LOCK.release()
        _catch_up_skipped_sweep()


def _catch_up_skipped_sweep() -> None:
    """If a sweep was skipped while the lock was busy, run it now that the lock is free."""
    if _JUDGE_SWEEP_PENDING.is_set():
        _JUDGE_SWEEP_PENDING.clear()
        _start_judge_reconcile_off_clock()


def _record_skipped_sweep(reason: str) -> None:
    """Make a skipped sweep visible and mark it to run once the lock is free.

    Keeps the last real sweep outcome alongside the skip. Flags a sweep that has
    run past JUDGE_SWEEP_STUCK_SECONDS as possibly stuck, since a stuck sweep
    holds the lock and blocks every later sweep.
    """
    _JUDGE_SWEEP_PENDING.set()
    started_at = _JUDGE_SWEEP_STARTED_AT
    running_for = (time.monotonic() - started_at) if started_at is not None else 0.0
    if running_for > JUDGE_SWEEP_STUCK_SECONDS:
        reason = f"{reason}; running {running_for:.0f}s, may be stuck"
        logger.warning("judge sweep has run %.0fs and may be stuck", running_for)
    with _JUDGE_RECONCILE_LAST_LOCK:
        skipped = {
            "reconcile_skipped": reason,
            "finished_at": _now_iso(),
            "last_real_sweep": _last_real_sweep_outcome(),
        }
        _JUDGE_RECONCILE_LAST.clear()
        _JUDGE_RECONCILE_LAST.update(skipped)
        try:
            _write_scheduler_state({"last_judge_sweep": dict(skipped)}, trigger="judge_sweep")
        except Exception as exc:
            logger.warning("judge sweep skip not published: %s", exc)
    # The holder may have released before the flag was visible. Re-check, so the skip is not lost.
    if not _JUDGE_RECONCILE_LOCK.locked():
        _catch_up_skipped_sweep()


def _last_real_sweep_outcome() -> Dict[str, Any]:
    """The last completed sweep. After a restart the in-memory copy is empty, so read the saved one."""
    if _JUDGE_RECONCILE_LAST_REAL:
        return dict(_JUDGE_RECONCILE_LAST_REAL)
    saved = ((load_pick_scheduler_state_file() or {}).get("last_judge_sweep")) or {}
    if not isinstance(saved, dict):
        return {}
    if "reconcile_ok" in saved:
        return dict(saved)
    real = saved.get("last_real_sweep")
    return dict(real) if isinstance(real, dict) else {}


def _publish_judge_sweep_outcome(outcome: Dict[str, Any], started: float) -> None:
    """Record the sweep outcome for later ticks and health state. Never raises.

    The state write happens under _JUDGE_RECONCILE_LAST_LOCK, so a stuck alert that
    is already writing finishes before this outcome, and cannot overwrite it.
    """
    try:
        outcome["finished_at"] = _now_iso()
        with _JUDGE_RECONCILE_LAST_LOCK:
            _JUDGE_RECONCILE_LAST.clear()
            _JUDGE_RECONCILE_LAST.update(outcome)
            _JUDGE_RECONCILE_LAST_REAL.clear()
            _JUDGE_RECONCILE_LAST_REAL.update(outcome)
            _write_scheduler_state({"last_judge_sweep": dict(outcome)}, trigger="judge_sweep")
    except Exception as exc:
        logger.warning("judge sweep status not published: %s", exc)
    logger.info(
        "daily_pick.step name=judge_reconcile elapsed_ms=%.0f",
        (time.monotonic() - started) * 1000,
    )


def _reconcile_inline_single_flight(result: Dict[str, Any]) -> None:
    """Hour path: run the sweep inline, but never alongside a daily sweep."""
    if not _JUDGE_RECONCILE_LOCK.acquire(blocking=False):
        result["reconcile_skipped"] = "daily judge sweep still running"
        logger.info("hour judge reconcile skipped: daily sweep still running")
        _JUDGE_SWEEP_PENDING.set()
        return
    global _JUDGE_SWEEP_STARTED_AT
    _JUDGE_SWEEP_STARTED_AT = time.monotonic()
    try:
        _reconcile_judge_positions_for_tick(result)
    finally:
        _JUDGE_SWEEP_STARTED_AT = None
        _JUDGE_RECONCILE_LOCK.release()
    _catch_up_skipped_sweep()


def _start_judge_reconcile_off_clock() -> None:
    """Run judge bookkeeping in a background thread, one copy at a time.

    Called only once the pick thread that started it has finished (see
    _daily_tick_exec), so it never overlaps that pick and never runs inside the
    90s limit. A run still going when the next tick fires is skipped, not
    stacked. Later picks (next tick, hour scheduler) are not gated on the sweep,
    so they can briefly contend with it for portfolio locks. A pick that loses
    that race skips its judge-position writes, as it already does on a lock timeout.
    """
    if not _JUDGE_RECONCILE_LOCK.acquire(blocking=False):
        logger.info("judge reconcile skipped: another sweep is still running")
        _record_skipped_sweep("another judge sweep still running")
        return
    try:
        # Non-daemon: interpreter exit waits for an in-flight sweep, as it did when
        # the sweep ran on the pick's worker pool, so a portfolio write is not cut off.
        threading.Thread(
            target=_run_judge_reconcile_once,
            daemon=False,
            name="judge-reconcile",
        ).start()
    except Exception as exc:
        _JUDGE_RECONCILE_LOCK.release()
        logger.warning("judge reconcile could not start: %s", exc)
        # Record it, without a catch-up: a start failure would just fail again.
        try:
            _write_scheduler_state(
                {"last_judge_sweep": {
                    "reconcile_skipped": f"could not start sweep: {exc}",
                    "finished_at": _now_iso(),
                    "last_real_sweep": _last_real_sweep_outcome(),
                }},
                trigger="judge_sweep",
            )
        except Exception as state_exc:
            logger.warning("judge sweep start failure not published: %s", state_exc)


class DailyPickScheduler:
    def __init__(self) -> None:
        self._last_result: Dict[str, Any] = {}
        self._work_lock = threading.Lock()
        self._submit_lock = threading.Lock()
        # ponytail: timeout abandons in-flight work via generation bump; orphan
        # threads may still finish in the background but cannot commit results.
        self._work_generation = 0
        self._inflight_future: Optional[Any] = None
        retry_seconds = max(1, min(DAILY_PICK_RETRY_MINUTES, 120)) * 60
        self.liveness = LivenessTracker(
            name=DAILY_PICK_TRACKER_NAME,
            interval_seconds=max(retry_seconds, 3600),
            staleness_factor=2,
            persist=True,
        )

    def start(self, immediate: bool = False) -> Dict[str, Any]:
        with _lock:
            already = (
                _daily is self and self.liveness.snapshot().get("lifecycle") == "started"
            )
        self.liveness.start()
        _drain_ledger_outbox_now()
        if immediate:
            threading.Thread(target=self._tick, daemon=True, name="daily-pick-tick").start()
        else:
            # Cold start: create today soon, then align to UTC slot.
            # Persisted lifecycle=started is not proof a DateTrigger is armed
            # (new process generation after prior boot).
            schedule_in_seconds(DAILY_JOB_ID, self._tick, 45)
        if already:
            return {"started": False, "reason": "already running"}
        return {"started": True, "job": DAILY_JOB_ID}

    def stop(self) -> Dict[str, Any]:
        cancel_job(DAILY_JOB_ID)
        return {"stopped": True}

    def state(self) -> Dict[str, Any]:
        snap = self.liveness.snapshot()
        last_result = self._last_result
        if not last_result and isinstance(snap.get("last_evidence"), dict):
            ev = snap["last_evidence"]
            last_result = {
                k: ev.get(k)
                for k in ("action", "date", "netuid", "scheduler_hold")
                if k in ev
            }
        return {
            "last_run_at": snap.get("last_event_at"),
            "last_run_error": snap.get("last_error"),
            "last_result": last_result,
            "slot_utc": f"{DAILY_PICK_SLOT_UTC_HOUR:02d}:{DAILY_PICK_SLOT_UTC_MINUTE:02d}",
            "lifecycle": snap.get("lifecycle"),
            "status": snap.get("status"),
            "last_success_at": snap.get("last_success_at"),
            "success_age_seconds": snap.get("success_age_seconds"),
            "liveness": snap,
        }

    def run_once(self) -> Dict[str, Any]:
        return self._tick(reschedule=False)

    def _refuse_inflight(self, reschedule: bool) -> Dict[str, Any]:
        logger.warning("daily pick tick skipped: previous worker still running")
        result = {
            "ok": False,
            "skipped": "previous_cycle_inflight",
            "run_at": _now_iso(),
            "error": None,
        }
        if reschedule:
            with _lock:
                still_scheduled = _daily is self
            if still_scheduled:
                delay = _seconds_until_next_daily_tick(today_ready=False)
                schedule_in_seconds(DAILY_JOB_ID, self._tick, delay)
                result["next_delay_seconds"] = delay
        return result

    def _tick(self, reschedule: bool = True) -> Dict[str, Any]:
        # A flag left over from an earlier tick must not start a sweep during this one.
        _SWEEP_AFTER_DAILY_SLOT.pending = False
        try:
            return self._tick_body(reschedule)
        finally:
            # The daily_pick slot is released once _tick_body returns, so the sweep starts now.
            if getattr(_SWEEP_AFTER_DAILY_SLOT, "pending", False):
                _SWEEP_AFTER_DAILY_SLOT.pending = False
                _start_judge_reconcile_off_clock()

    def _tick_body(self, reschedule: bool = True) -> Dict[str, Any]:
        from internal.heavy_job_gate import heavy_job_slot, last_reject_reason

        with self._submit_lock:
            inflight = self._inflight_future
            if inflight is not None and not inflight.done():
                return self._refuse_inflight(reschedule)

        with heavy_job_slot("daily_pick") as acquired:
            if not acquired:
                skip_reason = last_reject_reason()
                result: Dict[str, Any] = {
                    "ok": False,
                    "skipped": skip_reason,
                    "run_at": _now_iso(),
                    "error": None,
                }
                self.liveness.record_skip(skip_reason)
                if reschedule:
                    with _lock:
                        still_scheduled = _daily is self
                    if still_scheduled:
                        delay = min(120, _seconds_until_next_daily_tick(today_ready=False))
                        schedule_in_seconds(DAILY_JOB_ID, self._tick, delay)
                        result["next_delay_seconds"] = delay
                return result
            if _today_drain_only():
                return self._drain_only_tick()
            exec_state = self._daily_tick_exec(reschedule)
            if exec_state.get("return_now") is not None:
                return exec_state["return_now"]
        return self._daily_tick_after_slot(exec_state, reschedule)

    def _drain_only_tick(self) -> Dict[str, Any]:
        """Retry a pending mirror without scoring or writing a new ledger row."""
        _drain_ledger_outbox_now()
        pending = _today_mirror_pending()
        today_ready = not pending and _today_pick_ready()
        result: Dict[str, Any] = {
            "ok": not pending,
            "drain_only": True,
            "run_at": _now_iso(),
            "error": "today pick mirror pending" if pending else None,
            "today_ready": today_ready,
        }
        if today_ready:
            self.liveness.record_success(evidence={"op": "daily_pick_mirror_drain"})
        else:
            self.liveness.record_failure(error=result["error"] or "today pick not ready")
        with _lock:
            still_scheduled = _daily is self
        if still_scheduled:
            delay = _seconds_until_next_daily_tick(today_ready=today_ready)
            schedule_in_seconds(DAILY_JOB_ID, self._tick, delay)
            result["next_delay_seconds"] = delay
        _write_scheduler_state({"last_tick": result})
        return result

    def _daily_tick_exec(self, reschedule: bool) -> Dict[str, Any]:
        result: Dict[str, Any] = {"ok": False, "run_at": _now_iso(), "error": None}
        from internal.council.daily_pick_engine import get_or_create_today_pick

        timeout = max(5, min(DAILY_PICK_TICK_TIMEOUT_SECONDS, 600))
        work_output: Optional[Dict[str, Any]] = None
        tick_started = time.monotonic()
        timed_out = False
        with self._work_lock:
            self._work_generation += 1
            tick_gen = self._work_generation

        def _run_pick() -> Dict[str, Any]:
            import contextlib

            scope: contextlib.AbstractContextManager[None] = contextlib.nullcontext()
            try:
                from internal.process_memory import heavy_job_rss_scope

                scope = heavy_job_rss_scope("daily_pick_scheduler")
            except ImportError:
                pass
            with scope:
                with _timed_step("tmc_prewarm"):
                    with _rss_bookend("daily_pick_scheduler:tmc_prewarm"):
                        _prewarm_tmc_before_daily_snapshot()
                with self._work_lock:
                    cancelled = self._work_generation != tick_gen
                if cancelled:
                    return {"payload": None, "meta": {}}
                work_meta: Dict[str, Any] = {}
                with _timed_step("load_subnets"):
                    with _rss_bookend("daily_pick_scheduler:load_subnets"):
                        subnets, feed_source = _load_subnets_with_source()
                with _timed_step("market_context"):
                    with _rss_bookend("daily_pick_scheduler:market_context"):
                        ctx = _market_context(subnets)
                ledger_on = False
                try:
                    from internal.council_ledger.paths import council_ledger_enabled

                    ledger_on = council_ledger_enabled()
                except Exception:
                    ledger_on = False
                if ledger_on:
                    try:
                        from internal.owner_guard import owner_guard_reason

                        if owner_guard_reason() is not None:
                            return {
                                "payload": None,
                                "meta": {
                                    **work_meta,
                                    "ledger_refused": "write_owner_lock_not_held",
                                },
                            }
                    except Exception:
                        pass
                with _timed_step("pick"):
                    if ledger_on:
                        from internal.council_ledger.tick import run_daily_ledger_tick

                        pick_payload = run_daily_ledger_tick(
                            list(subnets or []),
                            ctx,
                            feed_source=feed_source,
                            is_cancelled=lambda: self._work_generation != tick_gen,
                        )
                    else:
                        pick_payload = get_or_create_today_pick(
                            subnets,
                            ctx,
                            False,
                            is_cancelled=lambda: self._work_generation != tick_gen,
                            feed_source=feed_source,
                        )
                return {
                    "payload": pick_payload,
                    "meta": work_meta,
                    "subnets": subnets,
                    "ctx": ctx,
                    "feed_source": feed_source,
                }

        with self._submit_lock:
            inflight = self._inflight_future
            if inflight is not None and not inflight.done():
                return {"return_now": self._refuse_inflight(reschedule)}
            trace = stage_trace.begin()
            pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="daily-pick-work")
            fut = pool.submit(_run_pick)
            self._inflight_future = fut

        try:
            work_output = fut.result(timeout=timeout)
        except FuturesTimeoutError:
            timed_out = True
            with self._work_lock:
                self._work_generation += 1
            from internal.heavy_job_gate import register_abandoned_work

            register_abandoned_work(
                "daily_pick",
                is_alive=lambda f=fut: not f.done(),
                lease_seconds=float(timeout),
            )
            result["error"] = f"daily pick tick timed out after {timeout}s"
            result["stall"] = stage_trace.describe_stall(trace)
            logger.warning("%s (worker abandoned)", result["error"])
        except Exception as exc:
            result["error"] = str(exc)
            logger.warning("daily pick scheduler tick failed: %s", exc)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
            # Off the pick's clock, and only after the pick thread has finished.
            # On a timeout the abandoned pick may still run; the sweep waits for it.
            # The sweep publishes its own outcome to scheduler state (last_judge_sweep),
            # so this tick's result does not carry any sweep fields.
            if fut.done():
                # Still inside the daily_pick slot here, so _tick starts the sweep after the slot is released.
                _SWEEP_AFTER_DAILY_SLOT.pending = True
            else:
                fut.add_done_callback(lambda _f: _start_judge_reconcile_off_clock())
        result["stages"] = trace.report()
        logger.info(
            "daily_pick.tick elapsed_ms=%.0f timed_out=%s",
            (time.monotonic() - tick_started) * 1000,
            timed_out,
        )
        return {
            "return_now": None,
            "result": result,
            "work_output": work_output,
            "reschedule": reschedule,
        }

    def _daily_tick_after_slot(self, exec_state: Dict[str, Any], reschedule: bool) -> Dict[str, Any]:
        result = exec_state["result"]
        work_output = exec_state["work_output"]
        today_ready = False
        try:
            payload = work_output.get("payload") if isinstance(work_output, dict) else None
            if isinstance(work_output, dict):
                for k, v in (work_output.get("meta") or {}).items():
                    result[k] = v
            tick_succeeded = isinstance(payload, dict)
            if tick_succeeded:
                pick_payload = payload.get("pick") if isinstance(payload.get("pick"), dict) else None
                if pick_payload is not None and isinstance(work_output, dict):
                    _shadow_ledger_parity(
                        work_output.get("subnets"),
                        work_output.get("ctx") or {},
                        work_output.get("feed_source"),
                        pick_payload,
                    )
                result["ok"] = True
                result["action"] = payload.get("action")
                result["date"] = payload.get("date")
                pick = payload.get("pick")
                if isinstance(pick, dict):
                    sn = pick.get("subnet") if isinstance(pick.get("subnet"), dict) else {}
                    result["netuid"] = pick.get("netuid") or sn.get("netuid")
                today_ready = _today_pick_ready()
            else:
                # ponytail: timeout/error ticks must retry soon — abandoned worker
                # writes to disk must not defer scheduling to tomorrow's UTC slot.
                today_ready = False
            if not today_ready and result.get("error"):
                try:
                    from internal.council.daily_pick_engine import write_scheduler_hold

                    hold = write_scheduler_hold(str(result["error"]))
                    if hold.get("scheduler_hold") and hold.get("persisted") is not False:
                        result["scheduler_hold"] = True
                    result["action"] = hold.get("action")
                    result["date"] = hold.get("date")
                except Exception as hold_exc:
                    logger.warning("scheduler hold write failed: %s", hold_exc)
            elif result["ok"] and not today_ready:
                # Placeholder HOLD still counts as progress for GET, but keep retrying.
                label = (
                    "today pick mirror pending"
                    if _today_mirror_pending()
                    else "today pick not ready (scheduler_hold)"
                )
                result["error"] = result.get("error") or label
        except Exception as exc:
            result["error"] = str(exc)
            logger.warning("daily pick scheduler tick failed: %s", exc)
            today_ready = False
            if not _today_pick_ready():
                try:
                    from internal.council.daily_pick_engine import write_scheduler_hold

                    hold = write_scheduler_hold(str(exc))
                    if hold.get("scheduler_hold") and hold.get("persisted") is not False:
                        result["scheduler_hold"] = True
                except Exception as hold_exc:
                    logger.warning("scheduler hold write failed: %s", hold_exc)

        tick_ok = bool(result.get("ok")) and today_ready
        evidence: Dict[str, Any] = {
            "op": "daily_pick",
            "action": result.get("action"),
            "date": result.get("date"),
            "netuid": result.get("netuid"),
            "today_ready": today_ready,
        }
        if result.get("scheduler_hold"):
            evidence["scheduler_hold"] = True
        if tick_ok:
            self.liveness.record_success(evidence=evidence)
        else:
            failure = str(result.get("error") or "today pick not ready")
            if result.get("stall"):
                failure = f"{failure} | {result['stall']}"
            self.liveness.record_failure(error=failure)

        with _lock:
            self._last_result = {
                k: result.get(k)
                for k in ("action", "date", "netuid", "scheduler_hold")
                if k in result
            }
            still_scheduled = _daily is self

        mirror_pending = _today_mirror_pending()
        if still_scheduled and (reschedule or tick_ok or mirror_pending):
            delay = _seconds_until_next_daily_tick(today_ready=today_ready and not mirror_pending)
            schedule_in_seconds(DAILY_JOB_ID, self._tick, delay)
            result["next_delay_seconds"] = delay
            result["today_ready"] = today_ready
        _write_scheduler_state({"last_tick": result})
        return result


class HourPickScheduler:
    def __init__(self, refresh_minutes: int = HOUR_PICK_REFRESH_MINUTES) -> None:
        self.refresh_minutes = max(15, min(int(refresh_minutes), 24 * 60))
        self._last_result: Dict[str, Any] = {}
        self._submit_lock = threading.Lock()
        self._work_lock = threading.Lock()
        self._work_generation = 0
        self._inflight_future: Optional[Any] = None
        # (record, time) of a timed-out attempt whose save may still land.
        self._late_record: Optional[Tuple[Dict[str, Any], float]] = None
        self.liveness = LivenessTracker(
            name=HOUR_PICK_TRACKER_NAME,
            interval_seconds=self.refresh_minutes * 60,
            staleness_factor=2,
            persist=True,
        )

    def start(self, immediate: bool = False) -> Dict[str, Any]:
        with _lock:
            already = (
                _hour is self and self.liveness.snapshot().get("lifecycle") == "started"
            )
        self.liveness.start()
        if immediate:
            threading.Thread(target=self._tick, daemon=True, name="hour-pick-tick").start()
        else:
            # Persisted lifecycle=started is not proof a DateTrigger is armed.
            schedule_in_seconds(HOUR_JOB_ID, self._tick, 90)
        if already:
            return {"started": False, "reason": "already running"}
        return {"started": True, "refresh_minutes": self.refresh_minutes}

    def stop(self) -> Dict[str, Any]:
        cancel_job(HOUR_JOB_ID)
        return {"stopped": True}

    def state(self) -> Dict[str, Any]:
        snap = self.liveness.snapshot()
        return {
            "refresh_minutes": self.refresh_minutes,
            "last_run_at": snap.get("last_event_at"),
            "last_run_error": snap.get("last_error"),
            "last_result": self._last_result,
            "lifecycle": snap.get("lifecycle"),
            "status": snap.get("status"),
            "last_success_at": snap.get("last_success_at"),
            "success_age_seconds": snap.get("success_age_seconds"),
            "liveness": snap,
        }

    def run_once(self) -> Dict[str, Any]:
        return self._tick(reschedule=False)

    def _refuse_inflight(self, reschedule: bool) -> Dict[str, Any]:
        logger.warning("hour pick tick skipped: previous worker still running")
        result: Dict[str, Any] = {
            "ok": False,
            "skipped": "previous_cycle_inflight",
            "run_at": _now_iso(),
            "error": None,
        }
        self.liveness.record_skip("previous_cycle_inflight")
        if reschedule:
            with _lock:
                still_scheduled = _hour is self
            if still_scheduled:
                delay = min(120, self.refresh_minutes * 60)
                schedule_in_seconds(HOUR_JOB_ID, self._tick, delay)
                result["next_delay_seconds"] = delay
        return result

    def _tick(self, reschedule: bool = True) -> Dict[str, Any]:
        from internal.heavy_job_gate import heavy_job_slot, last_reject_reason

        with self._submit_lock:
            inflight = self._inflight_future
            if inflight is not None and not inflight.done():
                return self._refuse_inflight(reschedule)

        with heavy_job_slot("hour_pick") as acquired:
            if not acquired:
                skip_reason = last_reject_reason()
                result: Dict[str, Any] = {
                    "ok": False,
                    "skipped": skip_reason,
                    "run_at": _now_iso(),
                    "error": None,
                }
                self.liveness.record_skip(skip_reason)
                if reschedule:
                    with _lock:
                        still_scheduled = _hour is self
                    if still_scheduled:
                        delay = min(120, self.refresh_minutes * 60)
                        schedule_in_seconds(HOUR_JOB_ID, self._tick, delay)
                        result["next_delay_seconds"] = delay
                return result
            exec_state = self._hour_tick_exec(reschedule)
            if exec_state.get("return_now") is not None:
                return exec_state["return_now"]
        return self._hour_tick_after_slot(exec_state, reschedule)

    def _hour_tick_exec(self, reschedule: bool) -> Dict[str, Any]:
        result: Dict[str, Any] = {"ok": False, "run_at": _now_iso(), "error": None}
        timeout = max(5, min(HOUR_PICK_TICK_TIMEOUT_SECONDS, 600))
        with self._work_lock:
            self._work_generation += 1
        # Filled once the pick is stored, so a slow benchmark cannot undo it.
        recorded: Dict[str, Any] = {}

        def _run_hour_pick() -> Dict[str, Any]:
            import contextlib

            scope: contextlib.AbstractContextManager[None] = contextlib.nullcontext()
            try:
                from internal.process_memory import heavy_job_rss_scope

                scope = heavy_job_rss_scope("hour_pick_scheduler")
            except ImportError:
                pass
            with scope:
                from internal.council.hourly_pick import select_hourly_pick

                from internal.council.scoring_context import enrich_scoring_market_context

                with self._work_lock:
                    tick_gen = self._work_generation
                work_out: Dict[str, Any] = {}
                prior = _hour_pick_already_stored()
                if prior is not None:
                    work_out = _repair_stored_hour_pick(prior)
                    _reconcile_inline_single_flight(work_out)
                    return work_out
                with stage_trace.stage("feed_load"):
                    subnets, feed_source = _load_subnets_with_source()
                with stage_trace.stage("market_context"):
                    ctx = enrich_scoring_market_context(_market_context(subnets))
                with stage_trace.stage("select_pick"):
                    pick = select_hourly_pick(subnets, ctx, feed_source=feed_source)
                with stage_trace.stage("reconcile_judges"):
                    _reconcile_inline_single_flight(work_out)
                with self._work_lock:
                    cancelled = self._work_generation != tick_gen
                if cancelled:
                    work_out["pick_record_outcome"] = "cancelled"
                    return work_out
                with stage_trace.stage("record_pick"):
                    pick_outcome = _record_hour_pick(
                        pick if isinstance(pick, dict) else {}, subnets, ctx
                    )
                work_out["pick_record_outcome"] = pick_outcome
                with self._work_lock:
                    if pick_outcome not in ("indeterminate", "failed"):
                        work_out["pick"] = pick
                        recorded.update(work_out)
                    cancelled = self._work_generation != tick_gen
                if cancelled:
                    return work_out
                with stage_trace.stage("ab_benchmark"):
                    work_out["ab_benchmark"] = _record_ab_benchmark(
                        subnets, ctx, "hour-pick-scheduler", feed_source
                    )
                return work_out

        with self._submit_lock:
            inflight = self._inflight_future
            if inflight is not None and not inflight.done():
                return {"return_now": self._refuse_inflight(reschedule)}
            late, self._late_record = self._late_record, None
            if late and late[0] and time.monotonic() - late[1] < self.refresh_minutes * 60:
                # The save landed after the timeout; selecting again could store a second pick.
                return {"return_now": None, "result": result, "work_out": dict(late[0]), "reschedule": reschedule}
            trace = stage_trace.begin()
            pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="hour-pick-work")
            fut = pool.submit(_run_hour_pick)
            self._inflight_future = fut

        work_out: Optional[Dict[str, Any]] = None
        try:
            work_out = fut.result(timeout=timeout)
        except FuturesTimeoutError:
            with self._work_lock:
                self._work_generation += 1
                recorded_snapshot = dict(recorded)
            from internal.heavy_job_gate import register_abandoned_work

            register_abandoned_work(
                "hour_pick",
                is_alive=lambda f=fut: not f.done(),
                lease_seconds=float(timeout),
            )
            message = f"hour pick tick timed out after {timeout}s"
            stall = stage_trace.describe_stall(trace)
            result["stall"] = stall
            if recorded_snapshot:
                # The pick is stored; retrying would be able to store a second one.
                work_out = recorded_snapshot
                result["ab_benchmark_error"] = message
            else:
                result["error"] = message
                self._late_record = (recorded, time.monotonic())
            if stall:
                logger.warning("%s | %s (worker abandoned)", message, stall)
            else:
                logger.warning("%s (worker abandoned)", message)
        except Exception as exc:
            result["error"] = str(exc)
            logger.warning("hour pick scheduler tick failed: %s", exc)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        result["stages"] = trace.report()
        return {
            "return_now": None,
            "result": result,
            "work_out": work_out,
            "reschedule": reschedule,
        }

    def _hour_tick_after_slot(self, exec_state: Dict[str, Any], reschedule: bool) -> Dict[str, Any]:
        result = exec_state["result"]
        work_out = exec_state["work_out"]
        try:
            if isinstance(work_out, dict):
                for k in ("ab_benchmark", "pick_record_outcome", "reconcile_ok", "reconcile_error", "reconcile_skipped"):
                    if k in work_out:
                        result[k] = work_out[k]
                pick_outcome = work_out.get("pick_record_outcome")
                if pick_outcome == "cancelled":
                    pass
                elif pick_outcome in ("indeterminate", "failed"):
                    result["error"] = f"pick_record_{pick_outcome}"
                    logger.warning("hour pick scheduler tick failed: %s", result["error"])
                elif not result.get("error"):
                    pick = work_out.get("pick")
                    result["ok"] = True
                    sn = (pick or {}).get("subnet") if isinstance(pick, dict) else {}
                    if isinstance(sn, dict):
                        result["netuid"] = sn.get("netuid")
                    if isinstance(pick, dict):
                        result["final_confidence"] = pick.get("final_confidence")
                    evidence: Dict[str, Any] = {"op": "hour_pick"}
                    if result.get("netuid") is not None:
                        evidence["netuid"] = result["netuid"]
                    else:
                        evidence["noop"] = True
                    self.liveness.record_success(evidence=evidence)
        except Exception as exc:
            result["error"] = str(exc)
            logger.warning("hour pick scheduler tick failed: %s", exc)

        tick_ok = bool(result.get("ok"))
        if not tick_ok and result.get("error") and not result.get("skipped"):
            failure = str(result["error"])
            if result.get("stall"):
                failure = f"{failure} | {result['stall']}"
            self.liveness.record_failure(error=failure)

        with _lock:
            self._last_result = {
                k: result.get(k) for k in ("netuid", "final_confidence") if k in result
            }
            still_scheduled = _hour is self

        if still_scheduled and (reschedule or tick_ok):
            delay = _seconds_until_next_hour_tick(
                refresh_minutes=self.refresh_minutes, tick_ok=tick_ok
            )
            schedule_in_seconds(HOUR_JOB_ID, self._tick, delay)
            result["next_delay_seconds"] = delay
        return result


def start_pick_schedulers(immediate: bool = False) -> Dict[str, Any]:
    if not _enabled():
        return {"started": False, "reason": "disabled"}
    global _daily, _hour
    with _lock:
        if _daily is None:
            _daily = DailyPickScheduler()
        if _hour is None:
            _hour = HourPickScheduler()
        daily, hour = _daily, _hour
    return {
        "started": True,
        "daily": daily.start(immediate=immediate),
        "hour": hour.start(immediate=immediate),
    }


def stop_pick_schedulers() -> Dict[str, Any]:
    global _daily, _hour
    with _lock:
        daily, hour = _daily, _hour
        _daily = None
        _hour = None
    out: Dict[str, Any] = {}
    if daily is not None:
        out["daily"] = daily.stop()
    if hour is not None:
        out["hour"] = hour.stop()
    return out or {"stopped": False, "reason": "not running"}


def _hour_state_from_tracker() -> Dict[str, Any]:
    """Persisted worker truth when web has no in-process hour scheduler."""
    refresh_m = max(15, min(HOUR_PICK_REFRESH_MINUTES, 24 * 60))
    tracker = get_tracker(HOUR_PICK_TRACKER_NAME)
    if tracker is None:
        tracker = LivenessTracker(
            name=HOUR_PICK_TRACKER_NAME,
            interval_seconds=refresh_m * 60,
            staleness_factor=2,
            persist=True,
        )
    snap = tracker.snapshot()
    last_result = snap.get("last_evidence") if isinstance(snap.get("last_evidence"), dict) else {}
    return {
        "refresh_minutes": refresh_m,
        "last_run_at": snap.get("last_event_at"),
        "last_run_error": snap.get("last_error"),
        "last_result": last_result,
        "lifecycle": snap.get("lifecycle"),
        "status": snap.get("status"),
        "last_success_at": snap.get("last_success_at"),
        "success_age_seconds": snap.get("success_age_seconds"),
        "liveness": snap,
        "source": snap.get("source"),
    }


def _daily_state_from_tracker() -> Dict[str, Any]:
    """Persisted worker truth when web has no in-process daily scheduler."""
    retry_seconds = max(1, min(DAILY_PICK_RETRY_MINUTES, 120)) * 60
    tracker = get_tracker(DAILY_PICK_TRACKER_NAME)
    if tracker is None:
        tracker = LivenessTracker(
            name=DAILY_PICK_TRACKER_NAME,
            interval_seconds=max(retry_seconds, 3600),
            staleness_factor=2,
            persist=True,
        )
    snap = tracker.snapshot()
    last_evidence = snap.get("last_evidence") if isinstance(snap.get("last_evidence"), dict) else {}
    last_result = {
        k: last_evidence.get(k)
        for k in ("action", "date", "netuid", "scheduler_hold")
        if k in last_evidence
    }
    return {
        "last_run_at": snap.get("last_event_at"),
        "last_run_error": snap.get("last_error"),
        "last_result": last_result,
        "slot_utc": f"{DAILY_PICK_SLOT_UTC_HOUR:02d}:{DAILY_PICK_SLOT_UTC_MINUTE:02d}",
        "lifecycle": snap.get("lifecycle"),
        "status": snap.get("status"),
        "last_success_at": snap.get("last_success_at"),
        "success_age_seconds": snap.get("success_age_seconds"),
        "liveness": snap,
        "source": snap.get("source"),
    }


def get_pick_scheduler_state() -> Dict[str, Any]:
    with _lock:
        daily_local = _daily.state() if _daily is not None else None
        hour_local = _hour.state() if _hour is not None else None
    daily_state = daily_local if daily_local is not None else _daily_state_from_tracker()
    hour_state = hour_local if hour_local is not None else _hour_state_from_tracker()
    return {
        "enabled": _enabled(),
        "daily": daily_state,
        "hour": hour_state,
    }
