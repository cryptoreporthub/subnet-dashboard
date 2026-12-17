"""Serialize CPU-heavy background jobs on a single Fly VM (pump / snapshot / resolver)."""

from __future__ import annotations

import logging
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Callable, Iterator, List, Optional, Tuple

logger = logging.getLogger(__name__)

_state_lock = threading.Lock()
_held: bool = False
_holder: Optional[str] = None
_local = threading.local()


@dataclass
class _AbandonedWork:
    name: str
    is_alive: Callable[[], bool]
    started_monotonic: float
    lease_seconds: float


_abandoned_entries: List[_AbandonedWork] = []


def _is_entry_alive(entry: _AbandonedWork) -> bool:
    try:
        return bool(entry.is_alive())
    except Exception:
        return False


def _prune_abandoned_locked(
    now: float,
) -> Tuple[Optional[_AbandonedWork], List[Tuple[str, float, float]]]:
    """Prune finished/expired abandoned entries under ``_state_lock``.

    Returns ``(blocking_entry, expired_warnings)`` where ``expired_warnings``
    is a list of ``(name, elapsed_s, lease_s)`` tuples to log outside the lock.
    """
    global _abandoned_entries
    kept: List[_AbandonedWork] = []
    expired_warnings: List[Tuple[str, float, float]] = []
    blocking: Optional[_AbandonedWork] = None

    for entry in _abandoned_entries:
        if not _is_entry_alive(entry):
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
    """Register an abandoned heavy-job worker so new heavy jobs skip until it finishes or its lease expires."""
    lease = max(0.0, float(lease_seconds))
    now = time.monotonic()
    with _state_lock:
        _, expired_warnings = _prune_abandoned_locked(now)
        entry = _AbandonedWork(
            name=name,
            is_alive=is_alive,
            started_monotonic=now,
            lease_seconds=lease,
        )
        if _is_entry_alive(entry) and lease > 0.0:
            _abandoned_entries.append(entry)
    _log_expired_warnings(expired_warnings)


def has_active_abandoned_work() -> bool:
    """True when at least one registered abandoned heavy job is alive within its lease."""
    now = time.monotonic()
    with _state_lock:
        blocking, expired_warnings = _prune_abandoned_locked(now)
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

    now = time.monotonic()
    with _state_lock:
        blocking, expired_warnings = _prune_abandoned_locked(now)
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
