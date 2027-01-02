"""Serialize CPU-heavy background jobs on a single Fly VM.

Covered heavy jobs serialized by ``heavy_job_slot``:
- ``prediction_resolver`` (registers abandoned future on timeout)
- ``pump_ladder`` (registers abandoned body thread on stall)
- ``score_snapshot`` (registers abandoned write future on write_timeout)
- ``daily_pick`` (registers abandoned pick future on timeout)
- ``hour_pick`` (registers abandoned pick future on timeout)
- ``judge_sweep`` (defers and retries when refused; gives up the slot past its limit, with no abandoned-work lease)

Out of scope for Fix 1 (not gated here): ``pump_desk_snapshot`` and
``live_subnets_sync`` retain their own per-scheduler guards.

Abandoned-work lease semantics (explicit fail-open backoff policy):
When a heavy worker outlives its caller timeout, ``register_abandoned_work``
records a bounded backoff lease (``lease_seconds``). While the worker reports
alive and remains within its lease, new ``heavy_job_slot`` callers skip with
``abandoned_work_running``. Once the worker finishes OR its lease elapses, the
entry is pruned (logging a one-time warning on expiry) so subsequent heavy jobs
can proceed. This bounds admission backoff per abandoned worker to avoid
permanent deadlock; Python threads cannot be killed, so expiry does not cap
total live threads if multiple workers wedge indefinitely.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Callable, Dict, Iterator, List, Optional, Tuple

logger = logging.getLogger(__name__)

_state_lock = threading.Lock()
_held: bool = False
_holder: Optional[str] = None
_local = threading.local()
_next_entry_id: int = 0


@dataclass
class _AbandonedWork:
    entry_id: int
    name: str
    is_alive: Callable[[], bool]
    started_monotonic: float
    lease_seconds: float


_abandoned_entries: List[_AbandonedWork] = []


def _monotonic() -> float:
    """Local monotonic clock helper (patchable in tests without touching global time.monotonic)."""
    return time.monotonic()


def _safe_is_alive(is_alive: Callable[[], bool]) -> bool:
    """Evaluate liveness outside ``_state_lock`` so callbacks can never deadlock the gate.

    If the callback raises, liveness is unknown; treat as alive so the lease bounds admission.
    """
    try:
        return bool(is_alive())
    except Exception:
        try:
            logger.warning(
                "heavy_job_gate is_alive callback raised; treating abandoned work as alive",
                exc_info=True,
            )
        except Exception:
            pass
        return True


def _snapshot_liveness() -> Dict[int, Tuple[_AbandonedWork, bool]]:
    if not _abandoned_entries:
        return {}
    with _state_lock:
        snapshot = list(_abandoned_entries)
    return {entry.entry_id: (entry, _safe_is_alive(entry.is_alive)) for entry in snapshot}


def _prune_abandoned_locked(
    now: float,
    alive_map: Dict[int, Tuple[_AbandonedWork, bool]],
) -> Tuple[Optional[_AbandonedWork], List[Tuple[str, float, float]]]:
    """Prune finished/expired abandoned entries under ``_state_lock``.

    Liveness must be evaluated in ``alive_map`` outside ``_state_lock``; entries
    registered concurrently (absent from ``alive_map``) or mismatched by identity
    are treated as alive. Returns ``(blocking_entry, expired_warnings)`` where
    ``expired_warnings`` is a list of ``(name, elapsed_s, lease_s)`` tuples to
    log outside the lock.
    """
    global _abandoned_entries
    kept: List[_AbandonedWork] = []
    expired_warnings: List[Tuple[str, float, float]] = []
    blocking: Optional[_AbandonedWork] = None

    for entry in _abandoned_entries:
        snap = alive_map.get(entry.entry_id)
        if snap is not None:
            snap_entry, snap_alive = snap
            if snap_entry is entry and not snap_alive:
                continue
        elapsed = now - entry.started_monotonic
        if elapsed >= entry.lease_seconds:
            expired_warnings.append((entry.name, elapsed, entry.lease_seconds))
            continue
        kept.append(entry)
        if blocking is None:
            blocking = entry

    _abandoned_entries = kept
    return blocking, expired_warnings


def _log_expired_warnings(warnings: List[Tuple[str, float, float]]) -> None:
    for name, elapsed_s, lease_s in warnings:
        try:
            logger.warning(
                "heavy_job_slot abandoned work lease expired name=%s elapsed_s=%.1f lease_s=%.1f; allowing new heavy jobs",
                name,
                elapsed_s,
                lease_s,
            )
        except Exception:
            pass


def register_abandoned_work(
    name: str,
    is_alive: Callable[[], bool],
    lease_seconds: float,
) -> None:
    """Register an abandoned heavy-job worker so new heavy jobs skip until it finishes or its lease expires.

    ``is_alive`` is evaluated outside ``_state_lock`` so callbacks can never deadlock the gate.
    Non-positive or non-finite ``lease_seconds`` values are rejected with a warning.
    """
    global _next_entry_id
    try:
        lease = float(lease_seconds)
    except (TypeError, ValueError):
        lease = 0.0
    if not math.isfinite(lease) or lease <= 0.0:
        try:
            logger.warning(
                "heavy_job_slot register_abandoned_work ignored non-positive lease name=%s lease_s=%r",
                name,
                lease_seconds,
            )
        except Exception:
            pass
        return

    entry_alive = _safe_is_alive(is_alive)
    alive_map = _snapshot_liveness()
    now = _monotonic()
    with _state_lock:
        _, expired_warnings = _prune_abandoned_locked(now, alive_map)
        if entry_alive:
            _next_entry_id += 1
            _abandoned_entries.append(
                _AbandonedWork(
                    entry_id=_next_entry_id,
                    name=name,
                    is_alive=is_alive,
                    started_monotonic=now,
                    lease_seconds=lease,
                )
            )
    _log_expired_warnings(expired_warnings)


def has_active_abandoned_work() -> bool:
    """True when at least one registered abandoned heavy job is alive within its lease."""
    alive_map = _snapshot_liveness()
    now = _monotonic()
    with _state_lock:
        blocking, expired_warnings = _prune_abandoned_locked(now, alive_map)
    _log_expired_warnings(expired_warnings)
    return blocking is not None


def last_reject_reason(default: str = "heavy_job_busy") -> str:
    """Consume and return the rejection reason from this thread's last ``heavy_job_slot`` reject."""
    reason = getattr(_local, "last_reject_reason", None)
    _local.last_reject_reason = None
    return str(reason) if reason else default


def reset_for_tests() -> None:
    """Clear gate holder, abandoned-work registrations, and thread-local reject state (tests only)."""
    global _held, _holder, _abandoned_entries
    with _state_lock:
        _held = False
        _holder = None
        _abandoned_entries = []
    _local.last_reject_reason = None


def current_holder() -> Optional[str]:
    with _state_lock:
        return _holder


@contextmanager
def heavy_job_slot(name: str) -> Iterator[bool]:
    """Acquire exclusive heavy-job slot; yield False if another job or active abandoned work is running."""
    global _held, _holder
    reject_holder: Optional[str] = None
    reject_reason: Optional[str] = None
    acquired = False
    expired_warnings: List[Tuple[str, float, float]] = []
    _local.last_reject_reason = None

    alive_map = _snapshot_liveness()
    now = _monotonic()
    with _state_lock:
        blocking, expired_warnings = _prune_abandoned_locked(now, alive_map)
        if _held:
            reject_holder = _holder
            reject_reason = "heavy_job_busy"
        elif blocking is not None:
            reject_holder = blocking.name
            reject_reason = "abandoned_work_running"
        else:
            _held = True
            _holder = name
            acquired = True

    _log_expired_warnings(expired_warnings)

    if not acquired:
        _local.last_reject_reason = reject_reason or "heavy_job_busy"
        try:
            logger.info(
                "heavy_job_slot reject name=%s holder=%s reason=%s",
                name,
                reject_holder,
                _local.last_reject_reason,
            )
        except Exception:
            pass
        yield False
        return

    started = time.perf_counter()
    try:
        try:
            logger.info("heavy_job_slot acquire name=%s", name)
        except Exception:
            pass
        yield True
    finally:
        held_ms = (time.perf_counter() - started) * 1000
        with _state_lock:
            _held = False
            _holder = None
        try:
            logger.info(
                "heavy_job_slot release name=%s held_ms=%.1f",
                name,
                held_ms,
            )
        except Exception:
            pass
