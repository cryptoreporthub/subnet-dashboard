"""Learning-loop health probe (Phase 0) — read-only, no scoring."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from internal.council.resolver_scheduler import RESOLVER_REFRESH_MINUTES
from internal.council.scheduler_cycle_state import read_last_cycle
from internal.council.watchdog import check_resolver_watchdog
from internal.council.weights import SOUL_MAP_PATH
from internal.learning.predictions_store import PREDICTIONS_PATH, _day_pick_date, load_predictions
from internal.run_mode import inline_worker_expected, is_worker_mode, split_worker_v2_enabled

logger = logging.getLogger(__name__)


SCORE_SNAPSHOTS_PATH = os.environ.get(
    "SCORE_SNAPSHOTS_PATH", os.path.join("data", "score_snapshots.json")
)
# Stall if pending work and resolver quieter than 2x refresh (default 30m).
_STALL_MULTIPLIER = 2
# Snapshot grace after worker boot before reporting stale (seconds).
_SNAPSHOT_BOOT_GRACE_S = int(os.environ.get("LEARNING_SNAPSHOT_BOOT_GRACE_SECONDS", "900"))
_LOOP_BOOT_GRACE_S = int(os.environ.get("LEARNING_LOOP_BOOT_GRACE_SECONDS", "300"))
_SNAPSHOT_STALE_S = int(os.environ.get("LEARNING_SNAPSHOT_STALE_SECONDS", "2700"))
_RESOLVER_LIVENESS_CACHE_TTL_S = float(
    os.environ.get("RESOLVER_LIVENESS_CACHE_SECONDS", "5")
)
_RESOLVER_LIVENESS_CACHE: Dict[str, Any] = {"at": 0.0, "payload": None, "seq": -1}
_RESOLVER_TRACKER_NAME = "prediction_resolver"
_RESOLVER_LIVENESS_CACHE_LOCK = threading.Lock()
_RESOLVER_LIVENESS_BUILDING = False


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _timed_health_stage(label: str, fn, *args, **kwargs):
    started = time.perf_counter()
    try:
        return fn(*args, **kwargs)
    finally:
        logger.debug(
            "learning health stage=%s duration_ms=%.1f",
            label,
            (time.perf_counter() - started) * 1000,
        )


def _parse_iso(value: Any) -> Optional[datetime]:
    if not value or not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _today_row(path: Optional[str], today: str) -> Optional[Dict[str, Any]]:
    picks_path = path or os.environ.get("DAILY_PICKS_PATH", "data/daily_picks.json")
    try:
        with open(picks_path, "r", encoding="utf-8") as handle:
            records = json.load(handle)
        if isinstance(records, list):
            for rec in reversed(records):
                if isinstance(rec, dict) and rec.get("date") == today:
                    return rec
    except Exception:
        pass
    return None


def _summarize_day(today: str, rec: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "date": today,
        "action": None,
        "has_pick": False,
        "pick_netuid": None,
        "reason": None,
    }
    if rec is None:
        return out
    out["action"] = str(rec.get("action") or "").upper() or None
    out["reason"] = rec.get("reason") or rec.get("hold_reason")
    pick = rec.get("pick") if isinstance(rec.get("pick"), dict) else None
    if pick:
        out["has_pick"] = True
        netuid = pick.get("netuid")
        if netuid is None:
            sn = pick.get("subnet") if isinstance(pick.get("subnet"), dict) else {}
            netuid = sn.get("netuid")
        out["pick_netuid"] = netuid
    return out


def _daily_pick_today(path: Optional[str] = None) -> Dict[str, Any]:
    """Today's daily_picks.json row. ledger_heal relies on this being the file only."""
    today = _utcnow().date().isoformat()
    return _summarize_day(today, _today_row(path, today))


def _served_daily_pick_today(path: Optional[str] = None) -> Dict[str, Any]:
    """Today's pick as public readers see it, ledger first."""
    from internal.council.daily_pick_engine import resolve_today_pick_row

    today = _utcnow().date().isoformat()
    return _summarize_day(today, resolve_today_pick_row(_today_row(path, today), today))


def _prediction_mirror_pending(pick_date: str) -> bool:
    """True while the ledger's day prediction has not reached predictions.json yet."""
    from internal.council_ledger.paths import council_db_path, council_ledger_enabled

    if not council_ledger_enabled():
        return False
    try:
        from internal.council.daily_pick_engine import _LEDGER_SERVE_WAIT_S
        from internal.council_ledger.store import CouncilLedgerReader

        reader = CouncilLedgerReader(council_db_path(), timeout_s=_LEDGER_SERVE_WAIT_S)
        return reader.has_pending_prediction_mirror(pick_date)
    except Exception as exc:
        logger.warning(
            "ledger mirror check failed (%s), assuming not pending: %s", type(exc).__name__, exc
        )
        return False


def _day_ledger_present(
    netuid: Any,
    data: Optional[Dict[str, Any]] = None,
    *,
    predictions_path: Optional[str] = None,
    pick_date: Optional[str] = None,
    prediction_id: Optional[str] = None,
) -> bool:
    """True if the ledger has the specific day row that satisfies the guard.

    Without a ``pick_date``/``prediction_id``, keeps the historical behavior: any
    non-shadow day row for the netuid. With a ``pick_date``, only a row carrying
    that day key (or the given prediction id) counts — an older pending day row
    for the subnet must not satisfy the guard and skip the heal.
    """
    if netuid is None:
        return False
    try:
        want = int(netuid)
    except (TypeError, ValueError):
        return False
    if isinstance(data, dict):
        payload = data
    else:
        payload = load_predictions(path=predictions_path)
    # P2 on #1748: normalize to the date-only day key that _day_pick_date() uses,
    # so a caller passing a full ISO timestamp matches the row. Empty/whitespace
    # falls back to None (the conservative match-any-day-row path) rather than
    # the "" sentinel, so presence isn't falsely gated off (matches B4a).
    if isinstance(pick_date, str):
        pick_date = (pick_date[:10] if pick_date.strip() else None)
    for bucket in ("predictions", "resolved"):
        for row in payload.get(bucket) or []:
            if not isinstance(row, dict):
                continue
            if str(row.get("horizon_type") or "hour") != "day":
                continue
            if row.get("shadow") or row.get("counterfactual"):
                continue
            # B3 on #1748: a retired T=0 duplicate in resolved (outcome/status
            # "duplicate") must not satisfy day-ledger presence, or it masks a
            # missing day pick in both loop_health and ledger_heal.
            if str(row.get("outcome")) == "duplicate" or str(row.get("status")) == "duplicate":
                continue
            try:
                if int(row.get("netuid")) != want:
                    continue
            except (TypeError, ValueError):
                continue
            if prediction_id and row.get("id") == prediction_id:
                return True
            if pick_date is not None:
                if _day_pick_date(row) == pick_date:
                    return True
                continue
            return True
    return False


def _snapshot_age_seconds(
    path: Optional[str] = None,
    soul_path: Optional[str] = None,
) -> Optional[float]:
    snap_path = path or SCORE_SNAPSHOTS_PATH
    try:
        from internal.council.score_snapshots import snapshot_age_seconds

        age = snapshot_age_seconds(snap_path)
        if age is not None:
            return age
    except Exception:
        pass
    try:
        mtime = os.path.getmtime(snap_path)
        return max(0.0, _utcnow().timestamp() - mtime)
    except OSError:
        pass
    # Cross-process: worker may have written cycle summary before file flush.
    try:
        last = read_last_cycle(soul_path or SOUL_MAP_PATH)
        if last.get("run_at"):
            tick = _parse_iso(last.get("run_at"))
            if tick is not None:
                return max(0.0, (_utcnow() - tick).total_seconds())
    except Exception:
        pass
    return None


def _score_snapshot_meta(
    path: Optional[str] = None,
    soul_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Snapshot scheduler visibility for ops (file + soul_map)."""
    age = _snapshot_age_seconds(path, soul_path=soul_path)
    file_ok = False
    snap_path = path or SCORE_SNAPSHOTS_PATH
    try:
        file_ok = os.path.isfile(snap_path)
    except Exception:
        pass
    last_cycle: Dict[str, Any] = {}
    try:
        last_cycle = read_last_cycle(soul_path or SOUL_MAP_PATH)
    except Exception:
        pass
    try:
        from internal.council.score_snapshots import get_score_snapshot_scheduler_state

        sched_state = get_score_snapshot_scheduler_state()
    except Exception:
        sched_state = {}
    return {
        "age_seconds": age,
        "file_present": file_ok,
        "last_cycle": last_cycle if isinstance(last_cycle, dict) else {},
        "scheduler": _merge_snapshot_scheduler_state(sched_state, last_cycle, soul_path),
    }


def _merge_snapshot_scheduler_state(
    mem_state: Dict[str, Any],
    soul_last_cycle: Dict[str, Any],
    soul_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Cross-process: worker runs scheduler; web reads soul_map + worker heartbeat."""
    enabled = bool(mem_state.get("enabled"))
    if not enabled:
        try:
            from internal.council.score_snapshots import _enabled

            enabled = _enabled()
        except Exception:
            enabled = False
    mem_running = bool(mem_state.get("running"))
    peer = _worker_peer()
    running = mem_running
    if (inline_worker_expected() or split_worker_v2_enabled()) and not is_worker_mode():
        running = bool(peer.get("alive")) or mem_running
    tick_at = soul_last_cycle.get("run_at") or mem_state.get("last_run_at")
    return {
        **mem_state,
        "enabled": enabled,
        "running": running,
        "last_run_at": tick_at,
        "last_run_ok": soul_last_cycle.get("ok") if soul_last_cycle else mem_state.get("last_run_ok"),
        "last_run_error": soul_last_cycle.get("error") if soul_last_cycle else mem_state.get("last_run_error"),
        "last_cycle": soul_last_cycle,
        "peer": peer.get("peer"),
    }


def _snapshot_stale(
    worker_peer: Dict[str, Any],
    snapshot_age: Optional[float],
    sched: Dict[str, Any],
) -> bool:
    """True when snapshot scheduler is enabled but volume has no fresh file/cycle."""
    if not sched.get("enabled"):
        return False
    if not inline_worker_expected() and not split_worker_v2_enabled():
        return False
    if not worker_peer.get("alive"):
        return False
    hb_age = _heartbeat_age_seconds(worker_peer)
    if hb_age is not None and hb_age < _SNAPSHOT_BOOT_GRACE_S:
        return False
    if snapshot_age is not None and snapshot_age <= _SNAPSHOT_STALE_S:
        return False
    last = sched.get("last_cycle") if isinstance(sched.get("last_cycle"), dict) else {}
    tick = _parse_iso(last.get("run_at") or sched.get("last_run_at"))
    if tick is not None:
        cycle_age = max(0.0, (_utcnow() - tick).total_seconds())
        if cycle_age <= _SNAPSHOT_STALE_S:
            return False
    return True


def _worker_peer() -> Dict[str, Any]:
    """Worker liveness — file heartbeat (inline) or HTTP probe (split v2 web)."""
    from internal.worker_peer import get_worker_peer

    return get_worker_peer()


def _build_resolver_liveness_view() -> Dict[str, Any]:
    """Resolver health from the LivenessTracker registry (persisted worker truth)."""
    from internal.council.resolver_scheduler import RESOLVER_REFRESH_MINUTES
    from internal.liveness import LivenessTracker, build_liveness_registry, get_tracker

    stage_ms: Dict[str, float] = {}
    refresh_m = RESOLVER_REFRESH_MINUTES
    lifecycle_fallback = "stopped"
    persistence_started = time.perf_counter()
    try:
        from internal.council.resolver_scheduler import get_prediction_resolver_scheduler_state

        state = get_prediction_resolver_scheduler_state()
        refresh_m = int(state.get("refresh_minutes") or RESOLVER_REFRESH_MINUTES)
        lifecycle_fallback = str(state.get("lifecycle") or "stopped")
    except Exception:
        state = {}

    interval_s = max(60, refresh_m * 60)
    tracker = get_tracker("prediction_resolver")
    if tracker is None:
        tracker = LivenessTracker(
            name="prediction_resolver",
            interval_seconds=interval_s,
            staleness_factor=2,
            persist=True,
        )
    snap = tracker.snapshot()
    try:
        merged = (build_liveness_registry(probe_worker=False).get("trackers") or {}).get(
            "prediction_resolver"
        )
        if isinstance(merged, dict) and merged:
            cur_status = snap.get("status")
            merged_status = merged.get("status")
            # Prefer persisted worker truth when it is strictly fresher, or when
            # the in-process web snapshot degraded but worker liveness is still ok
            # at an equal-or-newer success instant (DIT-02).
            cur_success = _parse_iso(snap.get("last_success_at"))
            merged_success = _parse_iso(merged.get("last_success_at"))
            use_merged = merged_success is not None and (
                cur_success is None or merged_success > cur_success
            )
            if (
                not use_merged
                and merged_status == "ok"
                and cur_status not in (None, "ok", "no_success_yet")
                and merged_success is not None
                and cur_success is not None
                and merged_success >= cur_success
            ):
                use_merged = True
            if use_merged:
                snap = merged
    except Exception:
        pass
    finally:
        stage_ms["persistence"] = (time.perf_counter() - persistence_started) * 1000
        logger.info(
            "resolver liveness stage=persistence duration_ms=%.1f",
            stage_ms["persistence"],
        )
    peer_started = time.perf_counter()
    try:
        peer = _worker_peer()
    finally:
        stage_ms["peer_access"] = (time.perf_counter() - peer_started) * 1000
        logger.info(
            "resolver liveness stage=peer_access duration_ms=%.1f",
            stage_ms["peer_access"],
        )
    status = str(snap.get("status") or "no_success_yet")
    lifecycle = str(snap.get("lifecycle") or lifecycle_fallback)
    success_at = snap.get("last_success_at")
    event_at = snap.get("last_event_at")
    success_age = snap.get("success_age_seconds")
    warming = status == "no_success_yet" and lifecycle in {
        "starting",
        "started",
        "scheduled",
        "ticking",
    }

    return {
        "at": success_at or event_at,
        "lifecycle": lifecycle,
        "warming": warming,
        "refresh_minutes": refresh_m,
        "worker_peer": peer,
        "liveness": snap,
        "status": status,
        "last_success_at": success_at,
        "success_age_seconds": success_age,
        "stage_timing_ms": stage_ms,
    }


def _resolver_tracker_seq() -> int:
    from internal.liveness import write_seq

    return write_seq(_RESOLVER_TRACKER_NAME)


def _cached_resolver_liveness_view(*, allow_stale: bool = False) -> Optional[Dict[str, Any]]:
    """Return the last shared resolver view without performing I/O.

    A view is dropped as soon as the resolver tracker has been written in this
    process, so a fresh tick shows up on the next read rather than after the TTL.
    ``allow_stale`` ignores both the TTL and the write counter.
    """
    now = time.monotonic()
    ttl = _RESOLVER_LIVENESS_CACHE_TTL_S if not allow_stale else float("inf")
    with _RESOLVER_LIVENESS_CACHE_LOCK:
        payload = _RESOLVER_LIVENESS_CACHE.get("payload")
        captured = float(_RESOLVER_LIVENESS_CACHE.get("at") or 0.0)
        if not isinstance(payload, dict) or now - captured > ttl:
            return None
        if not allow_stale and _RESOLVER_LIVENESS_CACHE.get("seq") != _resolver_tracker_seq():
            return None
        return dict(payload)


def cached_resolver_liveness_view(*, allow_stale: bool = False) -> Optional[Dict[str, Any]]:
    """Public read-only accessor for the shared resolver snapshot."""
    return _cached_resolver_liveness_view(allow_stale=allow_stale)


def _resolver_liveness_view() -> Dict[str, Any]:
    """Return a cached resolver view, with one in-flight builder per process."""
    global _RESOLVER_LIVENESS_BUILDING

    cached = _cached_resolver_liveness_view()
    if cached is not None:
        return cached

    with _RESOLVER_LIVENESS_CACHE_LOCK:
        if _RESOLVER_LIVENESS_BUILDING:
            stale = _RESOLVER_LIVENESS_CACHE.get("payload")
            if isinstance(stale, dict):
                if _RESOLVER_LIVENESS_CACHE.get("seq") == _resolver_tracker_seq():
                    return dict(stale)
            return {
                "at": None,
                "lifecycle": "stopped",
                "warming": False,
                "refresh_minutes": RESOLVER_REFRESH_MINUTES,
                "worker_peer": {},
                "liveness": {},
                "status": "unavailable",
                "last_success_at": None,
                "success_age_seconds": None,
                "stage_timing_ms": {},
            }
        _RESOLVER_LIVENESS_BUILDING = True

    try:
        seq_before = _resolver_tracker_seq()
        view = _build_resolver_liveness_view()
        if _resolver_tracker_seq() != seq_before:
            view = {
                "at": None,
                "lifecycle": "stopped",
                "warming": False,
                "refresh_minutes": RESOLVER_REFRESH_MINUTES,
                "worker_peer": {},
                "liveness": {},
                "status": "unavailable",
                "last_success_at": None,
                "success_age_seconds": None,
                "stage_timing_ms": {},
            }
        elif isinstance(view, dict):
            with _RESOLVER_LIVENESS_CACHE_LOCK:
                if _resolver_tracker_seq() == seq_before:
                    _RESOLVER_LIVENESS_CACHE["at"] = time.monotonic()
                    _RESOLVER_LIVENESS_CACHE["payload"] = dict(view)
                    _RESOLVER_LIVENESS_CACHE["seq"] = seq_before
        return view
    finally:
        with _RESOLVER_LIVENESS_CACHE_LOCK:
            _RESOLVER_LIVENESS_BUILDING = False


def _last_resolver_tick(soul_path: Optional[str] = None) -> Dict[str, Any]:
    """Compatibility view for callers that still use the legacy tick contract.

    The resolver liveness registry is the sole source of truth. ``soul_path`` is
    accepted for signature compatibility with the removed implementation.
    """
    view = _resolver_liveness_view()
    at = view.get("at")
    lifecycle = str(view.get("lifecycle") or "stopped")
    warming = bool(view.get("warming"))
    try:
        refresh_m = max(1, int(view.get("refresh_minutes") or RESOLVER_REFRESH_MINUTES))
    except (TypeError, ValueError):
        refresh_m = RESOLVER_REFRESH_MINUTES

    tick_at = _parse_iso(at)
    tick_fresh = False
    if tick_at is not None:
        tick_fresh = max(0.0, (_utcnow() - tick_at).total_seconds()) <= (
            refresh_m * _STALL_MULTIPLIER * 60
        )

    peer = view.get("worker_peer") if isinstance(view.get("worker_peer"), dict) else {}
    running = lifecycle in {"starting", "started", "scheduled", "ticking", "running"} and (
        tick_fresh or warming
    )
    if (inline_worker_expected() or split_worker_v2_enabled()) and not is_worker_mode():
        # On the web process, a fresh persisted tick and a fresh worker
        # heartbeat are both required; the in-process scheduler is not truth.
        running = bool(peer.get("alive")) and tick_fresh

    return {
        **view,
        "at": at,
        "ok": view.get("status") == "ok",
        "running": running,
        "lifecycle": lifecycle,
        "warming": warming,
        "refresh_minutes": refresh_m,
        "worker_peer": peer,
    }


def _heartbeat_age_seconds(peer: Dict[str, Any]) -> Optional[float]:
    hb = peer.get("heartbeat") if isinstance(peer.get("heartbeat"), dict) else {}
    ts = _parse_iso(hb.get("ts"))
    if ts is None:
        return None
    return max(0.0, (_utcnow() - ts).total_seconds())


def _machine_restarted_since_tick(
    worker_peer: Dict[str, Any],
    tick_age_s: Optional[float],
    *,
    window_s: int = 900,
) -> bool:
    """True when inline worker heartbeat is fresh but soul_map tick predates this boot."""
    if is_worker_mode() or (not inline_worker_expected() and not split_worker_v2_enabled()):
        return False
    if not worker_peer.get("alive") or tick_age_s is None:
        return False
    hb_age = _heartbeat_age_seconds(worker_peer)
    if hb_age is None or hb_age > window_s:
        return False
    return tick_age_s > hb_age + 60.0


def build_learning_loop_health(
    *,
    daily_picks_path: Optional[str] = None,
    predictions_path: Optional[str] = None,
    snapshots_path: Optional[str] = None,
    soul_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Cheap JSON probe for pick→ledger→resolver loop status."""
    daily = _timed_health_stage("daily_pick", _served_daily_pick_today, daily_picks_path)

    try:
        from internal.council.pick_scheduler import (
            get_pick_scheduler_state,
            load_pick_scheduler_state_file,
        )

        pick_scheduler = _timed_health_stage("pick_scheduler", get_pick_scheduler_state)
        # Web process has BACKGROUND_ON_WEB=off — prefer worker-written volume state.
        daily_running = bool((pick_scheduler.get("daily") or {}).get("running"))
        if not daily_running:
            file_state = _timed_health_stage("pick_scheduler_file", load_pick_scheduler_state_file)
            if isinstance(file_state, dict):
                pick_scheduler = {**pick_scheduler, **file_state, "source": "volume"}
    except Exception:
        pick_scheduler = {
            "enabled": None,
            "daily": {"running": False},
            "hour": {"status": "no_success_yet"},
        }

    pred_path = predictions_path or PREDICTIONS_PATH
    if predictions_path:
        # Test hook: load from alternate path without mutating global.
        try:
            with open(pred_path, "r", encoding="utf-8") as handle:
                pred_data = json.load(handle)
            if not isinstance(pred_data, dict):
                pred_data = {"predictions": [], "resolved": [], "stats": {}}
        except Exception:
            pred_data = {"predictions": [], "resolved": [], "stats": {}}
    else:
        pred_data = _timed_health_stage("predictions", load_predictions)

    pending_rows: List[Any] = list(pred_data.get("predictions") or [])
    pending = len(pending_rows)
    stats = pred_data.get("stats") or {}
    if isinstance(stats.get("pending"), int) and stats["pending"] >= 0:
        pending = int(stats["pending"])

    action = (daily.get("action") or "").upper()
    is_published_long = bool(
        daily.get("has_pick")
        and action
        and action not in ("HOLD", "NONE", "")
    )
    present = (
        # MED on #1748: key the presence check by today's pick date so a stale
        # pending/resolved day row for the netuid does not mask today's gap the
        # way ledger_heal already does (pick_date=today_date at ledger_heal.py:134).
        _day_ledger_present(
            daily.get("pick_netuid"), pred_data, pick_date=daily.get("date")
        )
        if is_published_long
        else False
    )
    ledger = {
        "required": is_published_long,
        "present": present if is_published_long else False,
        "gap": bool(
            is_published_long and not present and not _prediction_mirror_pending(daily.get("date"))
        ),
        "netuid": daily.get("pick_netuid") if is_published_long else None,
    }

    resolver = _timed_health_stage("resolver_tick", _resolver_liveness_view)
    tick_at = _parse_iso(resolver.get("at"))
    refresh_m = max(1, int(resolver.get("refresh_minutes") or RESOLVER_REFRESH_MINUTES))
    stall_after_s = refresh_m * _STALL_MULTIPLIER * 60
    tick_age_s: Optional[float] = None
    if tick_at is not None:
        tick_age_s = max(0.0, (_utcnow() - tick_at).total_seconds())

    score_snapshot = _timed_health_stage(
        "score_snapshot",
        _score_snapshot_meta,
        snapshots_path,
        soul_path=soul_path,
    )
    snapshot_age = score_snapshot.get("age_seconds")
    watchdog = _timed_health_stage("watchdog", check_resolver_watchdog, pending_rows)
    worker_peer = resolver.get("worker_peer") or {}
    hb = worker_peer.get("heartbeat") if isinstance(worker_peer.get("heartbeat"), dict) else {}
    hb_ts = _parse_iso(hb.get("ts"))
    boot_grace = False
    if hb_ts is not None:
        boot_grace = (_utcnow() - hb_ts).total_seconds() < _LOOP_BOOT_GRACE_S

    status = "ok"
    if ledger["gap"]:
        status = "stalled"
    elif worker_peer.get("expected") and worker_peer.get("alive") is False:
        status = "stalled" if not boot_grace else "degraded"
    elif watchdog.get("warning"):
        status = "stalled" if not boot_grace else "degraded"
    elif pending > 0 and (
        tick_at is None or (tick_age_s is not None and tick_age_s > stall_after_s)
    ):
        if _machine_restarted_since_tick(worker_peer, tick_age_s) and not watchdog.get("warning"):
            status = "degraded"
        elif boot_grace:
            status = "degraded"
        else:
            status = "stalled"
    elif resolver.get("warming") and boot_grace:
        status = "warming"
    elif resolver.get("status") != "ok" or tick_at is None:
        status = "degraded"
    elif _snapshot_stale(worker_peer, snapshot_age, score_snapshot.get("scheduler") or {}):
        status = "degraded"

    return {
        "status": status,
        "checked_at": _utcnow().isoformat().replace("+00:00", "Z"),
        "pending": pending,
        "last_resolver_tick": resolver.get("at"),
        "resolver": {
            "lifecycle": resolver.get("lifecycle"),
            "warming": resolver.get("warming", False),
            "status": resolver.get("status"),
            "last_success_at": resolver.get("last_success_at"),
            "success_age_seconds": resolver.get("success_age_seconds"),
            "age_seconds": tick_age_s,
            "refresh_minutes": refresh_m,
            "peer": worker_peer.get("peer"),
            "liveness": resolver.get("liveness"),
        },
        "worker_peer": worker_peer,
        "watchdog": watchdog,
        "daily_pick": daily,
        "pick_scheduler": pick_scheduler,
        "ledger": ledger,
        "snapshot_age_seconds": snapshot_age,
        "score_snapshot": score_snapshot,
    }
