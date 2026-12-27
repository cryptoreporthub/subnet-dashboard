"""
24h prediction resolver for the modular state-vector Council engine.

Phase J: horizon-end pricing, expire-late, direction-only grading, symmetric
weights, atomic ledger resolution, and dedupe before resolve.
"""

from __future__ import annotations

import enum
import hashlib
import json
import logging
import math
import os
from copy import deepcopy
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterator, List, Optional, Tuple

logger = logging.getLogger(__name__)

from internal.council.deduplication import dedupe_predictions
from internal.council.capture import (
    CaptureResult,
    capture_mode_enabled,
    capture_nudge_correct,
    nudge_multiplier,
    stamp_capture_fields,
)
from internal.council.grading import (
    classify_outcome_direction_only,
    compute_actual_pct,
    grade_prediction,
    is_excluded_from_learning_eval,
    is_price_unit_mismatch,
    is_pump_desk_claim,
    is_pump_lead,
)
from internal.council.price_reference import (
    CANDLE_LOOKUP_MINUTES,
    hydrate_candles_for_netuid,
    hydrate_candles_for_netuid_historical,
    price_at_resolve_at,
    resolver_hydration_budget,
)
from internal.council.watchdog import check_resolver_watchdog
from internal.council.weights import (
    SOUL_MAP_PATH,
    SoulMapWriteRefused,
    load_weights,
    nudge_impact_strength,
    nudge_signal_weight,
    save_weights,
)
from internal.indicators.price_fetcher import gecko_cache_entry_usable
from internal.learning.freeze import learning_frozen, log_skip

try:
    from internal.judges.portfolios import all_portfolios
    from internal.judges.postmortems import normalize_prediction_id
    from internal.judges.tracker import on_prediction_resolved
except Exception:  # pragma: no cover
    logger.exception("judges unavailable: resolver continues without judge close or postmortems")

    def on_prediction_resolved(*_args, **_kwargs):
        return {}

    def all_portfolios():
        return {}

    def normalize_prediction_id(raw):
        if raw is None or isinstance(raw, bool):
            return None
        if isinstance(raw, str):
            stripped = raw.strip()
            return stripped or None
        return str(raw).strip() or None

try:
    from internal.council import scenario_memory
except Exception:  # pragma: no cover
    class _FakeScenarioMemory:
        @staticmethod
        def add_scenario(*_args, **_kwargs):
            return {}

        @staticmethod
        def classify_regime(*_args, **_kwargs):
            return "neutral"

        @staticmethod
        def record_outcome(*_args, **_kwargs):
            return None

    scenario_memory = _FakeScenarioMemory()

PREDICTIONS_PATH = os.path.join("data", "predictions.json")
PRICE_CACHE_PATH = os.path.join("data", "price_cache.json")

# Cold-cache alert: warn when price_data_unavailable / total_resolved exceeds this ratio.
# Override with COLD_CACHE_ALERT_RATIO env var (float in [0, 1], e.g. "0.05" for 5%).
_COLD_CACHE_ALERT_RATIO_DEFAULT = 0.05


def _parse_cold_cache_alert_ratio(raw: Optional[str]) -> float:
    """Parse and validate COLD_CACHE_ALERT_RATIO; fall back to default on bad input."""
    default = _COLD_CACHE_ALERT_RATIO_DEFAULT
    if not raw:
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        logger.warning(
            "COLD_CACHE_ALERT_RATIO=%r is not a valid float; using default %.4f",
            raw,
            default,
        )
        return default
    if not math.isfinite(value) or value < 0 or value > 1:
        logger.warning(
            "COLD_CACHE_ALERT_RATIO=%r is out of range [0, 1] or non-finite; using default %.4f",
            raw,
            default,
        )
        return default
    return value


COLD_CACHE_ALERT_RATIO: float = _parse_cold_cache_alert_ratio(
    os.environ.get("COLD_CACHE_ALERT_RATIO")
)

_LEARNING_DELTA_CORRECT = 0.02
_LEARNING_DELTA_WRONG = -0.02
_LEARNING_MIN_WEIGHT = 0.3
_LEARNING_MAX_WEIGHT = 2.0

# Missing-price retry semantics (#885): rows with unavailable price data stay
# pending for _PRICE_RETRY_CAP lookups before expiring, then get a 4x grace.
_PRICE_RETRY_CAP_DEFAULT = 3
# An unbounded cap pends a row for that many lookups (MC A3, #1515).
_PRICE_RETRY_CAP_MAX = 100
_EXPIRY_GRACE_MULTIPLE_DEFAULT = 4.0
# Env grace is bounded to a sane band; outside it falls back to the default
# (MC B1, #1515 — astronomic values make the expiry threshold unreachable,
# denormals make it effectively zero).
_EXPIRY_GRACE_MULTIPLE_MIN = 1e-6
_EXPIRY_GRACE_MULTIPLE_MAX = 1000.0


def _parse_price_retry_cap(raw: Optional[str]) -> int:
    """Parse RESOLVER_PRICE_RETRY_CAP as an int in [1, _PRICE_RETRY_CAP_MAX]; fall back to default on bad input."""
    default = _PRICE_RETRY_CAP_DEFAULT
    if not raw:
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = 0
    if not 1 <= value <= _PRICE_RETRY_CAP_MAX:
        logger.warning(
            "RESOLVER_PRICE_RETRY_CAP=%r is outside [1, %d]; using default %d",
            raw,
            _PRICE_RETRY_CAP_MAX,
            default,
        )
        return default
    return value


def _parse_expiry_grace_multiple(raw: Optional[str]) -> float:
    """Parse RESOLVER_EXPIRY_GRACE_MULTIPLE as a finite positive float; fall back to default on bad input."""
    default = _EXPIRY_GRACE_MULTIPLE_DEFAULT
    if not raw:
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        value = math.nan
    if not math.isfinite(value) or value <= 0:
        logger.warning(
            "RESOLVER_EXPIRY_GRACE_MULTIPLE=%r is not a finite positive number; using default %.1f",
            raw,
            default,
        )
        return default
    if not (_EXPIRY_GRACE_MULTIPLE_MIN <= value <= _EXPIRY_GRACE_MULTIPLE_MAX):
        logger.warning(
            "RESOLVER_EXPIRY_GRACE_MULTIPLE=%r is outside [%g, %g]; using default %.1f",
            raw,
            _EXPIRY_GRACE_MULTIPLE_MIN,
            _EXPIRY_GRACE_MULTIPLE_MAX,
            default,
        )
        return default
    return value


def _parse_resolve_attempts(value: Any) -> int:
    """Tolerantly parse a persisted ``resolve_attempts`` count; fall back to 0.

    A malformed value on one ledger row must never abort a resolve cycle, so
    any non-numeric, non-finite or negative input yields 0 with a warning
    instead of raising or buying unlimited retries.
    """
    if value is None or value == "":
        return 0
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        try:
            number = float(value)
        except (TypeError, ValueError):
            logger.warning("resolve_attempts=%r is not a number; treating as 0", value)
            return 0
        if not math.isfinite(number):
            logger.warning("resolve_attempts=%r is not finite; treating as 0", value)
            return 0
        number = int(number)
    if number < 0:
        logger.warning("resolve_attempts=%r is negative; treating as 0", value)
        return 0
    return number


_PRICE_RETRY_CAP = _parse_price_retry_cap(os.environ.get("RESOLVER_PRICE_RETRY_CAP"))
_EXPIRY_GRACE_MULTIPLE = _parse_expiry_grace_multiple(os.environ.get("RESOLVER_EXPIRY_GRACE_MULTIPLE"))
_EXPIRY_DEFAULT_HORIZON_HOURS = 24.0
# A finite-but-astronomic horizon would still compute an unreachable expiry
# threshold; treat it like a bad horizon (MC B1, #1515).
_EXPIRY_MAX_HORIZON_HOURS = 8760.0

_replay_mode: ContextVar[bool] = ContextVar("resolver_replay_mode", default=False)


@contextmanager
def replay_mode(enabled: bool = True) -> Iterator[None]:
    token = _replay_mode.set(enabled)
    try:
        yield
    finally:
        _replay_mode.reset(token)


def _in_replay_mode() -> bool:
    return _replay_mode.get()


class EffectResult(enum.Enum):
    """What one learning effect did. Only APPLIED may be receipted as done."""

    APPLIED = "applied"
    SKIPPED = "skipped"
    FAILED = "failed"


def _effect_result(value: Any) -> EffectResult:
    # An effect that returns nothing (a stub) ran to completion.
    return value if isinstance(value, EffectResult) else EffectResult.APPLIED


_JUDGE_NUDGE_FAILED = "judge_nudge_failed:"


class _LearningDeferral:
    """Learning effects queued behind one ledger save.

    Only _resolve_due_predictions sets one. Every other caller keeps the immediate
    behavior, so nothing changes for them.
    """

    def __init__(self) -> None:
        self.items: List[Tuple[Any, str, Any, Dict[str, Any]]] = []
        # The apply_judge_nudge each row's finalize effect was queued with, by row key.
        self.judge_nudge: Dict[Any, bool] = {}
        # Side-effect warnings the finalize effect reported after the save, by row key.
        self.warnings: Dict[Any, List[str]] = {}
        # The grade-time indicator signals each row's scenario effect was queued with, by row key.
        self.scenario_signals: Dict[Any, Dict[str, Any]] = {}
        self.impact_value: Optional[float] = None


_learning_deferral: ContextVar[Optional[_LearningDeferral]] = ContextVar(
    "resolver_learning_deferral", default=None
)


def _queue_effect(
    prediction: Dict[str, Any], deferral: _LearningDeferral, effect: Any, name: str
) -> None:
    from internal.learning.predictions_store import _row_key

    deferral.items.append((_row_key(prediction), name, effect, prediction))


def _run_or_defer(prediction: Dict[str, Any], effect: Any, name: str) -> None:
    """Run a learning effect now, or queue it behind the save that owns this row."""
    deferral = _learning_deferral.get()
    if deferral is None:
        effect()
        return
    _queue_effect(prediction, deferral, effect, name)


def _note_judge_nudge(prediction: Dict[str, Any], apply_judge_nudge: bool) -> None:
    deferral = _learning_deferral.get()
    if deferral is None:
        return
    from internal.learning.predictions_store import _row_key

    deferral.judge_nudge[_row_key(prediction)] = bool(apply_judge_nudge)


def _stamp_deferred_learning_pending(deferral: Optional[_LearningDeferral], rows: List[Dict[str, Any]]) -> None:
    """Mark each row with the effects queued for it, so the save carries the marker.

    A crash between the save and the flush leaves the queue lost. The marker survives it,
    and the expired-recovery sweep re-runs exactly these effects.
    """
    if deferral is None or not deferral.items:
        return
    from internal.learning.expired_recovery import stamp_learning_effects_pending
    from internal.learning.predictions_store import _row_key

    queued: Dict[Any, List[str]] = {}
    for key, name, _effect, _prediction in deferral.items:
        if key is not None and name not in queued.setdefault(key, []):
            queued[key].append(name)
    for row in rows:
        key = _row_key(row) if isinstance(row, dict) else None
        names = queued.get(key)
        if names:
            # live and judge_nudge let the sweep replay finalize and pump as they were queued.
            # scenario_signals lets it replay the scenario effect with the signals it was graded with.
            extras: Dict[str, Any] = {"live": True, "judge_nudge": bool(deferral.judge_nudge.get(key, False))}
            if deferral.scenario_signals.get(key):
                extras["scenario_signals"] = dict(deferral.scenario_signals[key])
            stamp_learning_effects_pending(row, names, extras)


def _impact_tier(prediction: Dict[str, Any]) -> Optional[str]:
    impact = prediction.get("market_impact") or prediction.get("impact") or {}
    tier = impact.get("tier") if isinstance(impact, dict) else None
    return tier or prediction.get("impact_tier")


def _stage_impact_strength(prediction: Dict[str, Any], correct: bool, deferral: _LearningDeferral) -> None:
    """Stamp the impact value the nudge will produce, before the save.

    The row carries impact_strength_after into the saved ledger, so it is set now. The
    field means the value expected at save time. The trail carries the applied value.
    The weight write waits for the save. Rows in one cycle chain through
    deferral.impact_value, so a second row on the same tier sees the first row's delta.
    """
    from internal.council.weights import (
        _IMPACT_STRENGTH_DELTA,
        _IMPACT_STRENGTH_MAX,
        _IMPACT_STRENGTH_MIN,
        load_impact_strength,
    )

    if os.environ.get("IMPACT_STRENGTH", "").strip() != "":
        # The override pins the value, so the nudge changes nothing. Stamp what it will report.
        prediction["impact_strength_after"] = float(load_impact_strength())
        return
    tier_l = str(_impact_tier(prediction) or "").lower()
    if tier_l == "large":
        delta = -_IMPACT_STRENGTH_DELTA if correct else _IMPACT_STRENGTH_DELTA
    else:
        delta = _IMPACT_STRENGTH_DELTA if correct else -_IMPACT_STRENGTH_DELTA
    base = deferral.impact_value
    if base is None:
        base = float(load_impact_strength())
    after = max(_IMPACT_STRENGTH_MIN, min(_IMPACT_STRENGTH_MAX, base + delta))
    prediction["impact_strength_after"] = after
    deferral.impact_value = after


def _apply_impact_guarded(
    prediction: Dict[str, Any], correct: bool, staged: Optional[float] = None
) -> EffectResult:
    if staged is not None:
        # Clear the staged value. The nudge stamps the applied value only when it applies,
        # so a field still None afterwards means nothing was applied.
        prediction["impact_strength_after"] = None
    # The check and the write sit under the release guard, as before, so an abandon waits for both.
    with _cycle_persist_guard_safe():
        if _cycle_writes_revoked_safe():
            return EffectResult.SKIPPED
        nudged = _effect_result(_nudge_impact_strength(prediction, correct))
    # Deferred rows only: the saved copy is the staged value. Log when the applied
    # value differs, which happens when an earlier same-tier row was skipped or a
    # concurrent writer moved the soul map. The trail carries the applied value.
    if staged is not None:
        applied = prediction.get("impact_strength_after")
        if applied is None:
            logger.warning(
                "staged impact not applied row=%s staged=%s",
                prediction.get("id"),
                staged,
            )
            return EffectResult.FAILED
        elif abs(float(applied) - float(staged)) > 1e-4:
            logger.warning(
                "impact staged value differs from applied row=%s staged=%s applied=%s",
                prediction.get("id"),
                staged,
                applied,
            )
    return EffectResult.FAILED if nudged is not EffectResult.APPLIED else EffectResult.APPLIED


def _stage_or_run_impact(prediction: Dict[str, Any], correct: bool) -> None:
    if _in_replay_mode():
        return
    if learning_frozen():
        log_skip("nudge_impact_strength", _impact_tier(prediction) or "impact_strength", SOUL_MAP_PATH)
        return
    deferral = _learning_deferral.get()
    if deferral is None:
        _apply_impact_guarded(prediction, correct)
        return
    try:
        _stage_impact_strength(prediction, correct, deferral)
    except Exception:
        # The old nudge swallowed errors. Skip this row's impact rather than abort the cycle.
        logger.exception("impact staging failed, row impact not learned id=%s", prediction.get("id"))
        return
    staged = prediction["impact_strength_after"]
    _queue_effect(
        prediction, deferral, lambda: _apply_impact_guarded(prediction, correct, staged), "impact"
    )


def _queue_mark() -> Optional[Tuple[int, Optional[float]]]:
    deferral = _learning_deferral.get()
    return None if deferral is None else (len(deferral.items), deferral.impact_value)


def _drop_queued_after(mark: Optional[Tuple[int, Optional[float]]]) -> None:
    """Discard effects queued since ``mark``, so a row that failed to grade queues nothing."""
    deferral = _learning_deferral.get()
    if mark is None or deferral is None:
        return
    del deferral.items[mark[0]:]
    deferral.impact_value = mark[1]


# Finalize warning policy. Retryable: a judge close or nudge did not happen, and a later
# replay can redo it, so finalize stays pending. Best effort (every other warning):
# record_prediction_resolved, emit_prediction_resolved, pick_history_finalize. These sinks have
# nothing for a replay to repair, so they are stamped on the row and never fail finalize.
# ``postmortem_error`` is best effort too: it stays in the judge summary and never becomes a warning.
_RETRYABLE_FINALIZE_WARNINGS = frozenset({"on_prediction_resolved", "portfolios_unobservable"})


def _finalize_result(warnings: List[str]) -> EffectResult:
    """SKIPPED when a revoke may have cut the sinks short (it is one-way), FAILED on a retryable warning."""
    if _cycle_writes_revoked_safe():
        return EffectResult.SKIPPED
    if any(w in _RETRYABLE_FINALIZE_WARNINGS or w.startswith(_JUDGE_NUDGE_FAILED) for w in warnings):
        return EffectResult.FAILED
    return EffectResult.APPLIED


def _finalize_effects_deferred(prediction: Dict[str, Any], *, apply_judge_nudge: bool) -> EffectResult:
    warnings = _finalize_effects(prediction, apply_judge_nudge=apply_judge_nudge)
    result = _finalize_result(warnings)
    if not warnings:
        return result
    if _learning_deferral.get() is None:
        # Immediate caller (replay, regrade): the row is not saved yet, so stamp it as before.
        prediction["side_effect_warnings"] = warnings
    else:
        # Deferred: the row was saved before these ran. Log them, and hand them to the
        # flush, which stamps them on the saved row in its final ledger write.
        deferral = _learning_deferral.get()
        from internal.learning.predictions_store import _row_key

        key = _row_key(prediction)
        if key is not None:
            deferral.warnings[key] = list(warnings)
        logger.warning(
            "resolver side effects reported after save id=%s warnings=%s",
            prediction.get("id"),
            warnings,
        )
    return result


def _adapt_pump_calibration(prediction: Optional[Dict[str, Any]] = None) -> EffectResult:
    # ponytail: calibration I/O under guard delays abandon (same trade-off as _save_json).
    with _cycle_persist_guard_safe():
        if _cycle_writes_revoked_safe():
            return EffectResult.SKIPPED
        try:
            from internal.learning.pump_calibration import maybe_adapt_after_resolve

            if prediction is not None:
                maybe_adapt_after_resolve(prediction=prediction)
            else:
                maybe_adapt_after_resolve()
        except Exception:
            logger.warning(
                "pump calibration failed id=%s", (prediction or {}).get("id"), exc_info=True
            )
            return EffectResult.FAILED
    return EffectResult.APPLIED


class _FlushStopped(Exception):
    """The receipts journal or the apply lock cannot be used, so the flush stops here."""


def _write_receipt_for_applied_effect(key: Any, name: str, prediction: Dict[str, Any]) -> bool:
    """Record that an effect ran. False when the marker must stay for the sweep to settle."""
    from internal.learning import expired_recovery

    try:
        expired_recovery.write_effect_receipt(key, name)
        return True
    except Exception as exc:
        logger.exception("learning effect ran but its receipt was not written key=%s effect=%s", key, name)
        failure = exc
    try:
        # Marked indeterminate, the sweep settles it without running the effect again.
        # If this mark fails too and the journal is then repaired to an empty file, the
        # sweep runs the effect a second time. That is the receipt-gap residual again.
        expired_recovery._mark_effect_indeterminate(prediction, name)
    except Exception:
        logger.exception("learning effect left pending after a failed receipt key=%s effect=%s", key, name)
    if isinstance(failure, expired_recovery.LearningEffectReceiptsLockTimeout):
        raise _FlushStopped(str(failure))
    return False


def _run_keyed_effect_once(key: Any, name: str, effect: Any, prediction: Dict[str, Any]) -> bool:
    """Run one queued effect under the sweep's apply lock. True when it is receipted.

    The sweep can pick up a freshly committed row before this flush reaches it, so the
    receipt is rechecked under the same lock the sweep holds while it applies an effect.
    An unreadable journal does not stop the effect. The sweep applies nothing while the
    journal is unreadable, so running it now cannot double-apply, and the failed receipt
    write marks it indeterminate. A judge or signal nudge is the exception: it checks its own
    receipt first and fails closed, so its effect stays pending.
    """
    from internal.learning import expired_recovery

    try:
        with expired_recovery._apply_lock():
            try:
                if expired_recovery.has_effect_receipt(key, name):
                    return True
            except expired_recovery.LearningEffectReceiptsUnreadable:
                logger.warning("receipts unreadable, running learning effect live key=%s effect=%s", key, name)
            # A sweep may have settled or marked this effect since the row was loaded. The ledger
            # is never older than this row: the cycle's stamp was committed before the flush.
            fresh = expired_recovery._ledger_effects(key)
            expired_recovery.adopt_ledger_effects(prediction, fresh)
            if expired_recovery.effect_is_indeterminate(prediction, name):
                return False
            if fresh and name in (fresh.get("done") or []):
                return True
            try:
                result = _effect_result(effect())
            except expired_recovery.LearningEffectReceiptsLockTimeout:
                raise
            except Exception:
                logger.exception("deferred resolver learning effect failed")
                return False
            if result is not EffectResult.APPLIED:
                # Skipped (a revoke landed) or failed: no receipt, so the marker stays pending.
                if result is EffectResult.FAILED:
                    logger.warning("learning effect failed, left pending key=%s effect=%s", key, name)
                return False
            return _write_receipt_for_applied_effect(key, name, prediction)
    except (
        expired_recovery.LearningEffectApplyLockTimeout,
        expired_recovery.LearningEffectReceiptsLockTimeout,
    ) as exc:
        raise _FlushStopped(str(exc))


def _flush_deferred_learning(deferral: Optional[_LearningDeferral], commit_result: Any) -> None:
    """Run queued learning after the ledger save. Skip rows the save did not apply.

    Each keyed effect runs under the sweep's apply lock and writes its receipt before the
    lock is released. The markers of the effects that ran are cleared in one ledger write
    at the end. An effect that raises keeps its marker, so the expired-recovery sweep
    retries it. The first lock timeout, or any other error from the apply lock or the
    receipt recheck, stops the flush, and the remaining effects stay pending for the
    sweep. A failed receipt write is different, unless it is a lock timeout: the effect
    already ran, so it is marked indeterminate and the flush goes on. Stopping there
    would send the remaining effects through the sweep's replay, a weaker copy of the
    live effect. A crash between an effect and its
    receipt can replay that one effect, the residual the sweep already accepts.
    """
    if deferral is None:
        return
    conflicted = set(getattr(commit_result, "conflicts", None) or ())
    # A row with no key cannot be matched to a conflict, so an unidentified conflict
    # means any keyless row may be one the save did not apply. Skip those rows too.
    unidentified = any(isinstance(k, tuple) and k and k[0] == "unidentified" for k in conflicted)
    receipted: List[Tuple[Any, str]] = []
    try:
        for index, (key, name, effect, prediction) in enumerate(deferral.items):
            if (key is not None and key in conflicted) or (key is None and unidentified):
                logger.warning("learning skipped for ledger row the save did not apply key=%s", key)
                continue
            if _cycle_writes_revoked_safe():
                # The save already happened, so these rows stay resolved and will not be regraded.
                # Their markers stay pending, so the expired-recovery sweep runs what was dropped.
                dropped = [k for k, _n, _e, _p in deferral.items[index:]]
                logger.warning(
                    "learning dropped after revoke, left pending for the recovery sweep: %d effect(s) for rows %s",
                    len(dropped),
                    dropped,
                )
                return
            if key is None:
                # No key means no receipt and no marker, so there is nothing to recover from.
                try:
                    effect()
                except Exception:
                    logger.exception("deferred resolver learning effect failed")
                continue
            try:
                if _run_keyed_effect_once(key, name, effect, prediction):
                    receipted.append((key, name))
            except _FlushStopped as exc:
                remaining = len(deferral.items) - index
                logger.warning(
                    "learning flush stopped, %d effect(s) left pending for the recovery sweep: %s",
                    remaining,
                    exc,
                )
                return
            except Exception:
                # Lock-file or journal I/O failed. The row is already committed, so the cycle
                # must not abort. The remaining effects keep their markers for the sweep.
                logger.exception(
                    "learning flush aborted on an unexpected error, %d effect(s) left pending",
                    len(deferral.items) - index,
                )
                return
    finally:
        _clear_receipted_markers(receipted, deferral.warnings)


def _clear_receipted_markers(
    receipted: List[Tuple[Any, str]], warnings: Optional[Dict[Any, List[str]]] = None
) -> None:
    if not receipted and not warnings:
        return
    from internal.learning import expired_recovery

    for attempt in (1, 2):
        try:
            expired_recovery.move_effects_on_ledger(receipted, warnings=warnings)
            return
        except Exception:
            # One retry: a conflict with a concurrent writer is gone on a fresh read.
            if attempt == 2:
                # Receipts exist, so the sweep moves these markers without running the
                # effects. Warnings that were not stamped remain only in the log.
                logger.exception("learning markers not cleared after flush, the sweep will clear them")


def _skip_council_learning(prediction: Dict[str, Any]) -> bool:
    """Pump desk + HOLD counterfactual shadows must not nudge council weights."""
    if is_pump_desk_claim(prediction):
        return True
    return bool(prediction.get("shadow") or prediction.get("counterfactual"))


def _already_graded(prediction: Dict[str, Any]) -> bool:
    """True when this row already resolved — a second pass must not re-nudge."""
    from internal.council.capture import BANDS

    if prediction.get("band") in BANDS:
        return True
    if prediction.get("correct") is not None:
        return True
    return str(prediction.get("status") or "") == "resolved"


def _is_shadow(prediction: Dict[str, Any]) -> bool:
    return bool(prediction.get("shadow") or prediction.get("counterfactual"))


def _load_json(path: str, default: Any, *, fail_closed: bool = False) -> Any:
    from internal.store.soul_map_io import StateUnreadable, read_blob_checked

    checked = read_blob_checked(path)
    if checked.kind in ("unreadable", "transient"):
        ledger = os.path.normpath(path) == os.path.normpath(PREDICTIONS_PATH)
        if ledger and fail_closed:
            raise StateUnreadable(checked.kind, path, error=checked.error)
        if ledger:
            logger.warning(
                "predictions ledger read-only degraded kind=%s path=%s error=%s",
                checked.kind,
                path,
                checked.error or "",
            )
            return deepcopy(default) if isinstance(default, dict) else default
        return default

    now = datetime.now(timezone.utc)
    file_bytes = 0
    mtime_iso: Optional[str] = None
    mtime_age_seconds = 0.0
    parse_scope = path
    partial_parse = True
    result: Any = default
    try:
        stat = os.stat(path)
        mtime_iso = datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat().replace(
            "+00:00", "Z"
        )
        mtime_age_seconds = max(0.0, now.timestamp() - stat.st_mtime)
        file_bytes = stat.st_size
        if checked.kind == "missing":
            result = default
        else:
            result = checked.blob if checked.blob is not None else default
        partial_parse = False
        if isinstance(result, dict):
            parse_scope = path + ":" + "|".join(sorted(str(k) for k in result.keys()))
        else:
            parse_scope = f"{path}:non_dict"
    except Exception:
        pass
    logger.info(
        "resolver_read_path %s",
        json.dumps(
            {
                "file_bytes": file_bytes,
                "mtime": mtime_iso,
                "mtime_age_seconds": round(mtime_age_seconds, 3),
                "parse_scope": parse_scope,
                "partial_parse": partial_parse,
            },
            sort_keys=True,
        ),
    )
    return result


def _cycle_writes_revoked_safe() -> bool:
    """Return True only when this thread's resolver cycle was revoked.

    Fails open: if the check itself raises, the write proceeds as it did before
    the guard existed. A broken guard must not silently drop legitimate state.
    """
    try:
        from internal.council.resolver_scheduler import cycle_writes_revoked

        return bool(cycle_writes_revoked())
    except Exception:
        return False


def _cycle_persist_guard_safe():
    """Return the bound cycle's release guard, or a no-op context.

    Fails open to a no-op so a broken guard never blocks a legitimate write.
    """
    try:
        from internal.council.resolver_scheduler import cycle_persist_guard

        return cycle_persist_guard()
    except Exception:
        return nullcontext()


def _commit_predictions_mutation(fn, *, path, caller, trigger):
    from internal.learning.predictions_store import (
        PersistOutcome, PersistReason, PersistResult, mutate_predictions,
    )

    with _cycle_persist_guard_safe():
        if _cycle_writes_revoked_safe():
            return PersistResult(PersistOutcome.SKIPPED_ABANDONED, PersistReason.REVOKED)
        return mutate_predictions(fn, path=path, caller=caller, trigger=trigger)


class LedgerPersistFailure(Exception):
    def __init__(self, result):
        self.result = result
        super().__init__(f"ledger_persist_{result.outcome.value}:{result.reason}")


class LedgerPersistSkipped(LedgerPersistFailure):
    pass


def _commit_ledger_changes(before, after, *, path, caller, trigger):
    from internal.learning.predictions_store import PersistOutcome, merge_ledger_changes

    result = merge_ledger_changes(
        before, after, path=path, caller=caller, trigger=trigger,
        commit=_commit_predictions_mutation, stats_fn=_compute_stats,
    )
    if result.conflicts:
        logger.warning("ledger commit conflicts trigger=%s keys=%s", trigger, result.conflicts)
    if result.outcome is PersistOutcome.SKIPPED_ABANDONED:
        raise LedgerPersistSkipped(result)
    if result.outcome is not PersistOutcome.APPLIED:
        raise LedgerPersistFailure(result)
    return result


def _adopt_committed_ledger(data: Dict[str, Any], commit_result: Any) -> None:
    """Replace the in-memory ledger view with the snapshot the commit left on disk."""
    ledger = getattr(commit_result, "ledger", None)
    if ledger is None:  # a commit result without a snapshot: keep the in-memory view
        return
    for bucket in ("predictions", "resolved", "stats"):
        data[bucket] = ledger[bucket]


def _committed_only(rows: List[Dict[str, Any]], commit_result: Any) -> List[Dict[str, Any]]:
    """Keep only rows whose ledger write committed. A conflicted row stays pending on disk."""
    if not getattr(commit_result, "conflicts", None):
        return rows
    from internal.learning.predictions_store import _row_key

    committed = set(commit_result.committed_keys)
    return [row for row in rows if _row_key(row) in committed]


def _save_json(
    path: str,
    data: Any,
    *,
    caller: Optional[str] = None,
    trigger: Optional[str] = None,
) -> None:
    """Write JSON atomically with caller attribution.

    Skips the write when the calling thread is bound to a resolver cycle whose
    persist ownership was revoked. Writes from unbound threads are not guarded.
    """
    from internal.ops.mutation_log import log_mutation

    reason = trigger or "resolver_save"
    log_mutation(
        operation="start",
        path=path,
        writer_function="resolver._save_json",
        trigger=reason,
        caller=caller,
    )
    try:
        from internal.file_utils import safe_write_json
        from internal.learning.predictions_store import locked_predictions_file

        # The scheduler's release guard is held across the check and the write, so
        # an abandon cannot revoke ownership between them. Lock order is release
        # guard, then predictions lock; nothing takes the guard while holding the
        # predictions lock.
        with _cycle_persist_guard_safe(), locked_predictions_file():
            # A cycle abandoned by timeout or revive must not overwrite newer state.
            if _cycle_writes_revoked_safe():
                log_mutation(
                    operation="skipped_abandoned",
                    path=path,
                    writer_function="resolver._save_json",
                    trigger=reason,
                    caller=caller,
                )
                return
            safe_write_json(path, data)
        log_mutation(
            operation="completed",
            path=path,
            writer_function="resolver._save_json",
            trigger=reason,
            caller=caller,
        )
    except Exception as exc:
        log_mutation(
            operation="failed",
            path=path,
            writer_function="resolver._save_json",
            trigger=reason,
            caller=caller,
        )
        src = caller or "unknown"
        logger.warning(
            "Failed to persist %s (source=%s): %s",
            os.path.basename(path),
            src,
            exc,
        )


PRICE_HISTORY_STALE_HOURS = float(os.environ.get("PRICE_HISTORY_STALE_HOURS", "6"))


def _parse_numeric_netuid(raw_uid: Any) -> Optional[int]:
    if isinstance(raw_uid, bool):
        return None
    if isinstance(raw_uid, int):
        return raw_uid if raw_uid >= 0 else None
    text = str(raw_uid).strip()
    if text.isascii() and text.isdigit():
        return int(text)
    return None


def _newest_fresh_candle_close(
    candles: Any, now: datetime, max_age_hours: float
) -> Optional[float]:
    if not isinstance(candles, list):
        return None
    newest_dt: Optional[datetime] = None
    newest_close: Optional[float] = None
    for candle in candles:
        if not isinstance(candle, dict):
            continue
        ts_raw = candle.get("timestamp")
        if not ts_raw or isinstance(ts_raw, bool):
            continue
        try:
            dt = datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00"))
        except ValueError:
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        dt = dt.astimezone(timezone.utc)
        raw_close = candle.get("close")
        if raw_close is None or isinstance(raw_close, bool):
            continue
        try:
            close = float(raw_close)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(close) or close <= 0:
            continue
        if newest_dt is None or dt > newest_dt:
            newest_dt = dt
            newest_close = close
    if newest_dt is None or newest_close is None:
        return None
    age_hours = (now - newest_dt).total_seconds() / 3600.0
    if age_hours > max_age_hours:
        return None
    return newest_close


def fetch_prices(subnets: Optional[List[Dict[str, Any]]] = None) -> Dict[Any, float]:
    prices: Dict[Any, float] = {}
    live_uids: set[int] = set()

    if subnets is None:
        try:
            from fetchers.taomarketcap import get_all_subnets
            subnets = get_all_subnets()
        except Exception:
            subnets = []

    if subnets:
        for sn in subnets:
            uid = sn.get("netuid")
            price = float(sn.get("price", 0) or 0)
            if uid is not None and price > 0:
                prices[uid] = price
                parsed_uid = _parse_numeric_netuid(uid)
                if parsed_uid is not None:
                    live_uids.add(parsed_uid)

    if len(prices) < 2:
        cache = _load_json(PRICE_CACHE_PATH, {})
        now = datetime.now(timezone.utc)
        if isinstance(cache, dict):
            for raw_uid, raw in cache.items():
                uid = _parse_numeric_netuid(raw_uid)
                if uid is None or uid in live_uids:
                    continue
                if not isinstance(raw, dict):
                    continue
                if raw.get("source") in ("synthetic", "unavailable"):
                    continue
                if not gecko_cache_entry_usable(raw):
                    continue
                close = _newest_fresh_candle_close(
                    raw.get("candles"), now, PRICE_HISTORY_STALE_HOURS
                )
                if close is not None:
                    prices[uid] = close

    return prices


def classify_outcome(
    prediction: Dict[str, Any],
    current_price: float,
    tolerance: float = 0.5,
) -> str:
    """Direction-only grading (Phase J4). ``tolerance`` kept for API compatibility."""
    ref = float(prediction.get("reference_price", 0) or 0)
    if ref <= 0 or current_price <= 0:
        return "miss"
    actual_pct = compute_actual_pct(ref, current_price)
    return classify_outcome_direction_only(prediction, actual_pct)


def _normalize_expert(prediction: Dict[str, Any]) -> Optional[str]:
    from internal.council.expert_attribution import normalize_expert

    return normalize_expert(prediction)


def _stamp_expert_attribution(prediction: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    """Write persistable expert/evidence fields on the row. Does not nudge weights."""
    from internal.council.expert_attribution import resolve_expert_attribution
    from internal.learning.evidence import stamp_evidence

    stamped_expert, expert_source = resolve_expert_attribution(prediction)
    stamp_evidence(prediction)
    if stamped_expert:
        prediction["expert"] = stamped_expert
        if expert_source != "existing":
            prediction["expert_attribution_source"] = expert_source
    return stamped_expert, expert_source


def _nudge_attributed_expert(
    prediction: Dict[str, Any],
    *,
    correct: bool,
    capture: Optional[CaptureResult] = None,
    stamped_expert: Optional[str] = None,
) -> EffectResult:
    """Nudge the same expert that was stamped. Call only after a successful persist."""
    from internal.council.signal_expert import expert_for_replay_row
    from internal.learning.evidence import evidence_population

    if stamped_expert is None:
        stamped_expert = prediction.get("expert")
    replay_expert = expert_for_replay_row(prediction)
    nudge_expert = (
        stamped_expert
        if evidence_population(prediction) == "council_published"
        and replay_expert == stamped_expert
        else None
    )
    if nudge_expert and not _skip_council_learning(prediction):
        with _cycle_persist_guard_safe():
            if _cycle_writes_revoked_safe():
                return EffectResult.SKIPPED
            try:
                _nudge_weights(bool(correct), nudge_expert, capture=capture)
            except SoulMapWriteRefused:
                return EffectResult.FAILED
    return EffectResult.APPLIED


def _stamp_and_nudge_expert(
    prediction: Dict[str, Any],
    *,
    correct: bool,
    capture: Optional[CaptureResult] = None,
) -> Tuple[Optional[str], EffectResult]:
    """Stamp rich attribution on the row; nudge the SAME attributed expert so
    attribution stamping and weight nudging stay in agreement (fixes quant
    sink / dark_horse starvation where legacy string normalization diverged)."""
    stamped_expert, _expert_source = _stamp_expert_attribution(prediction)
    result = _nudge_attributed_expert(
        prediction, correct=bool(correct), capture=capture, stamped_expert=stamped_expert
    )
    return stamped_expert, result


def _nudge_weights(
    correct: bool,
    expert: Optional[str],
    *,
    capture: Optional[CaptureResult] = None,
) -> None:
    if _in_replay_mode() or not expert:
        return

    from internal.council.weights import load_weights, nudge_expert

    nudge_correct = bool(correct)
    scale = 1.0
    extra: Dict[str, Any] = {}
    if capture_mode_enabled() and capture is not None:
        flag = capture_nudge_correct(capture)
        if flag is None:
            return
        nudge_correct = bool(flag)
        mult = nudge_multiplier(capture)
        if mult is None:
            return
        scale = float(mult)
        extra = {"band": capture.band, "capture": capture.capture_capped}

    before = float(load_weights().get(expert, 1.0))
    after = nudge_expert(expert, nudge_correct, scale=scale, raise_on_refused=True)
    if after is None:
        return
    try:
        from internal.learning.trail_bus import emit_weight_change

        emit_weight_change(
            expert,
            before=before,
            after=float(after),
            reason="prediction_resolve",
            correct=nudge_correct,
            extra=extra or None,
        )
    except Exception:
        logger.exception("_nudge_weights: emit_weight_change failed")


# Metabolism map only — not UI nesting. Leading auditor at pick-time soft-nudges
# the experts that auditor role traditionally covers.
_JUDGE_AUDIT_EXPERTS = {
    "oracle": ("quant", "technical"),
    "echo": ("dark_horse",),
    "pulse": ("hype",),
}
_JUDGE_AUDIT_DELTA_OK = 0.01
_JUDGE_AUDIT_DELTA_BAD = -0.015


def _leading_judge_name(scores_at_creation: Any) -> Optional[str]:
    if not isinstance(scores_at_creation, dict):
        return None
    best_name = None
    best_val = float("-inf")
    for name in ("oracle", "echo", "pulse"):
        block = scores_at_creation.get(name)
        raw = None
        if isinstance(block, dict):
            raw = block.get("score", block.get("confidence"))
        elif isinstance(block, (int, float)):
            raw = block
        if raw is None:
            continue
        try:
            val = float(raw)
        except (TypeError, ValueError):
            continue
        if val > best_val:
            best_val = val
            best_name = name
    return best_name


def _nudge_weights_from_judge_audit(prediction: Dict[str, Any], correct: bool) -> None:
    """Half-strength weight nudge from leading Oracle/Echo/Pulse score at creation.

    Not invoked on live resolve — stacks with primary expert nudge on the same
    experts (ponytail: one credit per outcome). Kept for tests / optional replay.
    """
    if _in_replay_mode():
        return
    leading = _leading_judge_name(prediction.get("judge_scores_at_creation"))
    if not leading:
        return
    experts = _JUDGE_AUDIT_EXPERTS.get(leading) or ()
    if not experts:
        return
    from internal.council.weights import load_weights, nudge_expert

    for expert in experts:
        before = float(load_weights().get(expert, 1.0))
        after = nudge_expert(
            expert,
            bool(correct),
            delta_correct=_JUDGE_AUDIT_DELTA_OK,
            delta_wrong=_JUDGE_AUDIT_DELTA_BAD,
        )
        if after is None:
            continue
        try:
            from internal.learning.trail_bus import emit_weight_change

            emit_weight_change(
                expert,
                before=before,
                after=float(after),
                reason="judge_audit_resolve",
                correct=correct,
                extra={"leading_judge": leading},
            )
        except Exception:
            logger.exception("_nudge_weights_from_judge_audit: emit_weight_change failed")


def _parse_resolve_at(prediction: Dict[str, Any]) -> Optional[datetime]:
    try:
        # Accept both canonical ISO-8601 (``...Z``) and the malformed
        # ``...+00:00Z`` form written by older pick payloads.  Replacing every
        # ``Z`` with ``+00:00`` turns the latter into an invalid double offset.
        raw = str(prediction.get("resolve_at", "")).strip()
        if not raw:
            return None
        if raw[-1:].upper() == "Z":
            raw = raw[:-1]
        parsed = datetime.fromisoformat(raw)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except Exception:
        return None


def _restore_recently_expired_predictions(
    data: Dict[str, Any],
    *,
    now: datetime,
) -> List[Dict[str, Any]]:
    """Restore rows retired by the old ``+00:00Z`` parser bug.

    Before the parser accepted timestamps carrying both an offset and a
    trailing ``Z``, those rows were treated as corrupt and expired
    immediately.  If their real horizon is still within the normal grace
    window, they are safe to return to the pending queue; no price outcome is
    inferred here.
    """
    pending = data.setdefault("predictions", [])
    resolved = data.setdefault("resolved", [])
    if not isinstance(pending, list) or not isinstance(resolved, list):
        return []

    restored: List[Dict[str, Any]] = []
    kept: List[Any] = []
    for prediction in resolved:
        if not isinstance(prediction, dict):
            kept.append(prediction)
            continue
        if prediction.get("status") != "expired" and prediction.get("outcome") != "expired":
            kept.append(prediction)
            continue
        # Only rows carrying the specific legacy shape can be known to have
        # been expired by the parser bug.  Valid timestamps must continue
        # through the ordinary regrade path, including its grace-window rules.
        raw_resolve_at = str(prediction.get("resolve_at", "")).strip()
        if not raw_resolve_at.endswith("+00:00Z"):
            kept.append(prediction)
            continue
        resolve_at = _parse_resolve_at(prediction)
        if resolve_at is None:
            kept.append(prediction)
            continue
        # Normalize the legacy value even when it is genuinely past grace, so
        # the migration is one-time and the ledger stops carrying the bad form.
        prediction["resolve_at"] = resolve_at.isoformat().replace("+00:00", "Z")
        if _is_expired(prediction, resolve_at, now):
            kept.append(prediction)
            continue

        prediction["status"] = "pending"
        for key in (
            "outcome",
            "correct",
            "resolved_at",
            "resolved_price",
            "actual_pct",
            "retirement_reason",
        ):
            prediction.pop(key, None)
        pending.append(prediction)
        restored.append(prediction)

    if restored:
        data["resolved"] = kept
    return restored


def _is_expired(
    prediction: Dict[str, Any],
    resolve_at: datetime,
    now: datetime,
    grace_multiple: float = _EXPIRY_GRACE_MULTIPLE,
) -> bool:
    # The second expiry check in one resolve pass must not consume the final
    # retry; the next scheduler tick gets the bounded final attempt.
    if prediction.pop("_price_lookup_attempted", False):
        return False
    # Give real ledger rows a bounded chance to obtain their historical price
    # before classifying them as genuine expiry.
    attempts = _parse_resolve_attempts(prediction.get("resolve_attempts"))
    if attempts < _PRICE_RETRY_CAP and ("id" in prediction or "resolve_at" in prediction):
        return False
    if now < resolve_at:
        return False
    try:
        horizon = float(prediction.get("horizon_hours", 0) or 0)
    except (TypeError, ValueError, OverflowError):
        # A JSON integer too large for float() raises OverflowError, same
        # abort-the-cycle class as a malformed resolve_attempts (M3, #1515).
        horizon = 0.0
    if not math.isfinite(horizon) or horizon <= 0 or horizon > _EXPIRY_MAX_HORIZON_HOURS:
        horizon = _EXPIRY_DEFAULT_HORIZON_HOURS
    threshold = horizon * grace_multiple * 3600.0
    if not math.isfinite(threshold):
        # The product can overflow to inf for finite inputs (huge horizon
        # or huge grace), which would compare elapsed >= inf and pin the
        # row pending forever. Same fallback as a bad horizon: default
        # 24h horizon x grace_multiple (semantics asserted by Claude,
        # #1513 comment 6427370951).
        threshold = _EXPIRY_DEFAULT_HORIZON_HOURS * grace_multiple * 3600.0
    return (now - resolve_at).total_seconds() >= threshold


def _expire_prediction(prediction: Dict[str, Any], now: datetime) -> Dict[str, Any]:
    prediction["status"] = "expired"
    prediction["outcome"] = "expired"
    prediction["correct"] = None
    prediction["resolved_at"] = now.isoformat().replace("+00:00", "Z")
    prediction["resolved_price"] = None
    prediction["actual_pct"] = None
    if prediction.get("price_data_unavailable"):
        prediction["expired_reason"] = "price_data_unavailable"
        prediction["retirement_reason"] = "missing_price_at_horizon"
    else:
        prediction.setdefault("retirement_reason", "genuine_expiry")
    return prediction


def _mark_ungradeable(prediction: Dict[str, Any], now: datetime) -> Dict[str, Any]:
    prediction["status"] = "ungradeable"
    prediction["outcome"] = "ungradeable"
    prediction["correct"] = None
    prediction["resolved_at"] = now.isoformat().replace("+00:00", "Z")
    prediction["resolved_price"] = None
    prediction["actual_pct"] = None
    prediction.setdefault("retirement_reason", "missing_price_at_horizon")
    return prediction


def lookup_horizon_price(
    prediction: Dict[str, Any],
    *,
    resolve_at: datetime,
    now: datetime,
    live_prices: Optional[Dict[Any, float]] = None,
    cache_path: Optional[str] = None,
    cache: Optional[Dict[str, Any]] = None,
) -> Tuple[str, float, Dict[str, Any]]:
    """Return (status, price, meta). status: ok | ungradeable.

    A miss counts one resolve attempt and flags ``price_data_unavailable``.
    """
    status, price, meta = _lookup_horizon_price(
        prediction,
        resolve_at=resolve_at,
        now=now,
        live_prices=live_prices,
        cache_path=cache_path,
        cache=cache,
    )
    if status == "ok" and price > 0:
        prediction.pop("price_data_unavailable", None)
        return status, price, meta
    # Saturate at the cap: _is_expired only compares against it, so the count
    # never needs to grow past it (MC A4, #1515).
    attempts = _parse_resolve_attempts(prediction.get("resolve_attempts")) + 1
    prediction["resolve_attempts"] = min(attempts, _PRICE_RETRY_CAP)
    prediction["price_data_unavailable"] = True
    prediction["_price_lookup_attempted"] = True
    return status, price, meta


def _lookup_horizon_price(
    prediction: Dict[str, Any],
    *,
    resolve_at: datetime,
    now: datetime,
    live_prices: Optional[Dict[Any, float]] = None,
    cache_path: Optional[str] = None,
    cache: Optional[Dict[str, Any]] = None,
) -> Tuple[str, float, Dict[str, Any]]:
    cache = cache if cache is not None else _load_json(cache_path or PRICE_CACHE_PATH, {})
    status, price, meta = price_at_resolve_at(
        prediction.get("netuid"),
        resolve_at,
        cache=cache,
        cache_path=cache_path or PRICE_CACHE_PATH,
    )
    ref = float(prediction.get("reference_price", 0) or 0)
    if status == "ok" and price > 0:
        if ref <= 0 or not is_price_unit_mismatch(ref, price):
            return status, price, meta
        meta = {
            **meta,
            "rejected_price_source": meta.get("price_source"),
            "rejected_price": price,
        }

    live_prices = live_prices or {}
    uid = prediction.get("netuid")
    live = float(live_prices.get(uid, 0) or live_prices.get(str(uid), 0) or 0)
    if live <= 0:
        parsed_uid = _parse_numeric_netuid(uid)
        if parsed_uid is not None:
            live = float(live_prices.get(parsed_uid, 0) or 0)
    # ponytail: widen live fallback to 60m + 2m — hour picks miss 15m candles; +120s covers tick lag
    live_window_sec = max(CANDLE_LOOKUP_MINUTES * 60, 3600) + 120
    if live > 0 and abs((now - resolve_at).total_seconds()) <= live_window_sec:
        if ref > 0 and is_price_unit_mismatch(ref, live):
            return "ungradeable", 0.0, meta
        meta = {
            "price_source": "live_oracle",
            "price_lag_seconds": int(abs((now - resolve_at).total_seconds())),
            "candles_in_window": meta.get("candles_in_window", 0),
            "rejected_price_source": meta.get("rejected_price_source"),
            "rejected_price": meta.get("rejected_price"),
        }
        return "ok", live, meta

    return "ungradeable", 0.0, meta


def _apply_price_meta(prediction: Dict[str, Any], meta: Dict[str, Any], price: float) -> None:
    prediction["resolved_price"] = price
    prediction["price_source"] = meta.get("price_source")
    prediction["price_lag_seconds"] = meta.get("price_lag_seconds")


def _record_scenario_outcome(
    prediction: Dict[str, Any],
    actual_pct: float,
    outcome: str,
    correct: bool,
    expert: Optional[str],
    *,
    rsi_signal: Any = None,
    volume_signal: Any = None,
) -> EffectResult:
    # The grade-time signals are removed from the row right after grading, so a deferred
    # caller passes them in. Callers that pass nothing read them from the row, as before.
    if rsi_signal is None:
        rsi_signal = prediction.get("_rsi_signal")
    if volume_signal is None:
        volume_signal = prediction.get("_volume_signal")
    if prediction.get("outcome") in {"duplicate", "expired", "ungradeable"}:
        return EffectResult.APPLIED
    try:
        features = {
            "direction": prediction.get("direction"),
            "predicted_pct": float(prediction.get("predicted_pct", 0) or 0),
            "actual_pct": actual_pct,
            "outcome": outcome,
            "expert": expert or "unknown",
            "volatility": abs(actual_pct),
            "impact_tier": prediction.get("impact_tier"),
            "impact_strength_at_creation": prediction.get("impact_strength_at_creation"),
            "impact_strength_after": prediction.get("impact_strength_after"),
        }
        if rsi_signal:
            features["rsi"] = rsi_signal
        if volume_signal:
            features["volume"] = volume_signal
        regime = scenario_memory.classify_regime({
            "avg_change_24h": actual_pct,
            "volatility": abs(actual_pct),
        })
        metadata = {
            k: v
            for k, v in {
                "prediction_id": prediction.get("id"),
                "actual_pct": actual_pct,
                "predicted_pct": prediction.get("predicted_pct"),
                "netuid": prediction.get("netuid"),
                "horizon_type": prediction.get("horizon_type"),
            }.items()
            if v is not None
        }
        with _cycle_persist_guard_safe():
            if _cycle_writes_revoked_safe():
                return EffectResult.SKIPPED
            scenario = scenario_memory.record_outcome(
                name=prediction.get("name", "unknown"),
                outcome="correct" if correct else "wrong",
                features=features,
                regime=regime,
                metadata=metadata,
                scenario_id=prediction.get("scenario_id"),
            )
            # This grades a scenario every resolve, but was invisible to the
            # trail/mindmap — the loop was learning silently.
            try:
                from internal.learning import trail_bus

                if scenario is not None:
                    sid = scenario.get("id")
                    sid_part = "" if sid is None else str(sid)
                    meta_pid = (scenario.get("metadata") or {}).get("prediction_id") or ""
                    event_id: Optional[str] = None
                    if sid_part or meta_pid:
                        material = f"scenario_tagged|{sid_part}|{meta_pid}|{scenario.get('outcome') or ''}"
                        event_id = hashlib.sha256(material.encode()).hexdigest()[:16]
                    trail_bus.emit_scenario_tagged(
                        scenario,
                        netuid=prediction.get("netuid"),
                        event_id=event_id,
                    )
            except Exception:
                pass
    except Exception:
        logger.warning("scenario outcome failed id=%s", prediction.get("id"), exc_info=True)
        return EffectResult.FAILED
    # None means permanent ownership refusal only; returning SKIPPED
    # would omit the receipt and leave "scenario" pending for expired_recovery forever.
    return EffectResult.APPLIED


def _snapshot_is_thin(snap: Any) -> bool:
    if not isinstance(snap, dict) or not snap:
        return True
    if snap.get("price") in (None, ""):
        return True
    if snap.get("price_change_24h") is None and snap.get("price_change_7d") is None:
        return True
    return False


def _lookup_subnet_row(netuid: Any) -> Optional[Dict[str, Any]]:
    if netuid is None:
        return None
    try:
        from internal.subnets.feed import get_council_subnet_feed

        rows, _source = get_council_subnet_feed()
        for row in rows:
            if not isinstance(row, dict):
                continue
            if row.get("netuid") == netuid or str(row.get("netuid")) == str(netuid):
                return row
    except Exception:
        pass
    return None


def _ensure_subnet_snapshot(
    prediction: Dict[str, Any],
    *,
    subnet_row: Optional[Dict[str, Any]] = None,
) -> bool:
    """Backfill subnet_snapshot at resolve when creation-time context was missing."""
    from internal.learning.prediction_loop import _subnet_snapshot

    existing = prediction.get("subnet_snapshot")
    if not _snapshot_is_thin(existing):
        return False

    row = subnet_row if isinstance(subnet_row, dict) else _lookup_subnet_row(prediction.get("netuid"))
    if not row:
        return False

    fresh = _subnet_snapshot(row)
    if fresh.get("price") in (None, "") and prediction.get("reference_price") not in (None, ""):
        fresh["price"] = prediction.get("reference_price")

    if not isinstance(existing, dict) or not existing:
        prediction["subnet_snapshot"] = fresh
        prediction["subnet_snapshot_source"] = "resolve_backfill"
        return True

    merged = dict(existing)
    for key, value in fresh.items():
        if merged.get(key) in (None, "") and value not in (None, ""):
            merged[key] = value
    prediction["subnet_snapshot"] = merged
    prediction["subnet_snapshot_source"] = "resolve_merge"
    return True


def atomic_finalize_resolution(
    prediction: Dict[str, Any],
    *,
    actual_pct: float,
    outcome: str,
    correct: Optional[bool],
    resolved_price: float,
    resolved_at: str,
    price_meta: Optional[Dict[str, Any]] = None,
    apply_judge_nudge: bool = True,
    allow_no_stamp_fallback: bool = False,
) -> Dict[str, Any]:
    """J3: one event updates prediction, judges, and trace."""
    _finalize_row_fields(
        prediction,
        actual_pct=actual_pct,
        outcome=outcome,
        correct=correct,
        resolved_price=resolved_price,
        resolved_at=resolved_at,
        price_meta=price_meta,
    )
    # A replay is told which judges still owe a nudge by the warnings the failed run stamped.
    prior = prediction.pop("side_effect_warnings", None) or []
    retry = tuple(w[len(_JUDGE_NUDGE_FAILED):] for w in prior if str(w).startswith(_JUDGE_NUDGE_FAILED))
    try:
        warnings = _finalize_effects(
            prediction,
            apply_judge_nudge=apply_judge_nudge,
            retry_nudge=retry,
            allow_no_stamp_fallback=allow_no_stamp_fallback,
        )
    except BaseException:
        if prior:
            prediction["side_effect_warnings"] = prior
        raise
    if warnings:
        prediction["side_effect_warnings"] = warnings
    elif prior and _cycle_writes_revoked_safe():
        # A revoke cuts the sinks short, so an empty report is not evidence. Keep the earlier stamp.
        prediction["side_effect_warnings"] = prior
    return prediction


def _finalize_row_fields(
    prediction: Dict[str, Any],
    *,
    actual_pct: float,
    outcome: str,
    correct: Optional[bool],
    resolved_price: float,
    resolved_at: str,
    price_meta: Optional[Dict[str, Any]] = None,
) -> None:
    """Set the graded fields. They are part of the ledger row, so they run before the save."""
    prediction["actual_pct"] = actual_pct
    prediction["outcome"] = outcome
    prediction["correct"] = correct
    prediction["status"] = "resolved" if outcome == "hit" or outcome == "miss" else prediction.get("status", "resolved")
    if outcome in {"hit", "miss"}:
        prediction["status"] = "resolved"
    prediction["resolved_at"] = resolved_at
    prediction["resolved_price"] = resolved_price
    stamp_capture_fields(prediction, actual_pct)
    if price_meta:
        prediction["price_source"] = price_meta.get("price_source")
        prediction["price_lag_seconds"] = price_meta.get("price_lag_seconds")


def _finalize_pick_with_retry(prediction: Dict[str, Any], attempts: int = 3) -> None:
    """Finalize the hour pick, retrying a briefly busy pick-history lock."""
    from internal.council import pick_history

    for attempt in range(1, attempts + 1):
        try:
            pick_history.finalize_from_prediction(prediction)
            return
        except TimeoutError:
            if attempt == attempts:
                raise
            logger.warning(
                "pick_history lock busy, retrying finalize id=%s attempt=%s",
                prediction.get("id"),
                attempt,
            )


def _finalize_effects(
    prediction: Dict[str, Any],
    *,
    apply_judge_nudge: bool,
    retry_nudge: Tuple[str, ...] = (),
    allow_no_stamp_fallback: bool = False,
) -> List[str]:
    """Judge, trace, trail and pick-history effects of a resolved row. Returns warnings.

    A failed judge nudge is reported as ``judge_nudge_failed:<judge>``. ``retry_nudge`` names
    the judges a replay must nudge again although their position is already closed.
    """
    warnings: List[str] = []

    # Revocation is sticky for a cycle, so one revoked check ends the whole finalize.
    try:
        with _cycle_persist_guard_safe():
            if _cycle_writes_revoked_safe():
                return warnings
            if retry_nudge or allow_no_stamp_fallback:
                summary = on_prediction_resolved(
                    prediction,
                    apply_judge_nudge=apply_judge_nudge,
                    retry_nudge=retry_nudge,
                    allow_no_stamp_fallback=allow_no_stamp_fallback,
                )
            else:
                summary = on_prediction_resolved(prediction, apply_judge_nudge=apply_judge_nudge)
            if isinstance(summary, dict) and summary.get("portfolios_unobservable"):
                warnings.append("portfolios_unobservable")
            if isinstance(summary, dict):
                warnings.extend(f"{_JUDGE_NUDGE_FAILED}{n}" for n in summary.get("judge_nudge_failed") or ())
    except Exception as exc:
        from internal.judges.portfolios import PortfolioUnreadable
        from internal.learning import expired_recovery

        if isinstance(exc, expired_recovery.LearningEffectReceiptsLockTimeout):
            # A judge receipt hit the lock timeout. Stop the flush or sweep, do not retry per judge.
            raise
        if isinstance(exc, PortfolioUnreadable):
            logger.exception("atomic_finalize: portfolios unreadable")
            warnings.append("portfolios_unobservable")
        else:
            logger.exception("atomic_finalize: on_prediction_resolved failed")
            warnings.append("on_prediction_resolved")

    try:
        from internal.council.prediction_trace import record_prediction_resolved

        with _cycle_persist_guard_safe():
            if _cycle_writes_revoked_safe():
                return warnings
            record_prediction_resolved(prediction)
    except Exception:
        logger.exception("atomic_finalize: record_prediction_resolved failed")
        warnings.append("record_prediction_resolved")

    try:
        from internal.learning.trail_events import emit_prediction_resolved

        with _cycle_persist_guard_safe():
            if _cycle_writes_revoked_safe():
                return warnings
            emit_prediction_resolved(prediction, prediction.get("expert"))
    except Exception:
        logger.exception("atomic_finalize: emit_prediction_resolved failed")
        warnings.append("emit_prediction_resolved")

    try:
        from internal.council import pick_history

        with _cycle_persist_guard_safe():
            if _cycle_writes_revoked_safe():
                return warnings
            _finalize_pick_with_retry(prediction)
    except Exception:
        # After the save, a lost outcome is the at-most-once trade-off. Log the id so it is findable.
        logger.exception(
            "atomic_finalize: pick_history.finalize_from_prediction failed id=%s",
            prediction.get("id"),
        )
        warnings.append("pick_history_finalize")

    return warnings


def resolve_prediction(
    prediction: Dict[str, Any],
    current_price: Optional[float] = None,
    tolerance: float = 0.5,
) -> Dict[str, Any]:
    """Resolve using an explicit price (tests) or horizon lookup when omitted."""
    if _already_graded(prediction):
        return prediction
    now = datetime.now(timezone.utc)
    if current_price is not None and current_price > 0:
        ref = float(prediction.get("reference_price", 0) or 0)
        if is_price_unit_mismatch(ref, current_price):
            prediction["retirement_reason"] = "price_unit_mismatch"
            return _mark_ungradeable(prediction, now)
        actual_pct = compute_actual_pct(ref, current_price)
        correct, outcome = grade_prediction(prediction, actual_pct)
        capture = stamp_capture_fields(prediction, actual_pct)
        resolved_at = now.isoformat().replace("+00:00", "Z")
        # Failed or skipped effects are stamped pending, so a persisted row is retried by recovery.
        pending_inline: List[str] = []
        expert, expert_res = _stamp_and_nudge_expert(
            prediction, correct=bool(correct), capture=capture
        )
        if _effect_result(expert_res) is not EffectResult.APPLIED:
            pending_inline.append("expert")
        _ensure_subnet_snapshot(prediction)
        # Impact dial before finalize so prediction_resolved trail includes after value.
        if not _skip_council_learning(prediction):
            impact_res = _apply_impact_guarded(prediction, bool(correct))
            if _effect_result(impact_res) is not EffectResult.APPLIED:
                pending_inline.append("impact")
        atomic_finalize_resolution(
            prediction,
            actual_pct=actual_pct,
            outcome=outcome,
            correct=correct,
            resolved_price=current_price,
            resolved_at=resolved_at,
        )
        if _finalize_result(list(prediction.get("side_effect_warnings") or [])) is not EffectResult.APPLIED:
            pending_inline.append("finalize")
        if not _skip_council_learning(prediction):
            scenario_res = _record_scenario_outcome(prediction, actual_pct, outcome, bool(correct), expert)
            if _effect_result(scenario_res) is not EffectResult.APPLIED:
                pending_inline.append("scenario")
            signal_res = _nudge_signal_weights(prediction, bool(correct), capture=capture)
            if _effect_result(signal_res) is not EffectResult.APPLIED:
                pending_inline.append("signal")
        elif is_pump_desk_claim(prediction):
            if _effect_result(_adapt_pump_calibration(prediction)) is not EffectResult.APPLIED:
                pending_inline.append("pump")
        if pending_inline:
            from internal.learning.expired_recovery import stamp_learning_effects_pending

            stamp_learning_effects_pending(
                prediction,
                pending_inline,
                {
                    "live": True,
                    "judge_nudge": True,
                    # A nudge applied above whose receipt failed: keep its mark through the stamp.
                    "indeterminate": list((prediction.get("learning_effects") or {}).get("indeterminate") or []),
                },
            )
        return prediction
    return resolve_prediction_at_horizon(prediction, now=now)


def _nudge_signal_weights(
    prediction: Dict[str, Any],
    correct: bool,
    *,
    capture: Optional[CaptureResult] = None,
) -> EffectResult:
    if _in_replay_mode():
        return EffectResult.APPLIED
    if capture_mode_enabled() and capture is not None:
        if capture_nudge_correct(capture) is None:
            return EffectResult.APPLIED
    signal_contributions = prediction.get("signal_contributions")
    horizon_type = prediction.get("horizon_type", "hour")
    if not isinstance(signal_contributions, dict):
        return EffectResult.APPLIED
    active_signals = prediction.get("active_signals", [])
    if not active_signals:
        active_signals = [
            k for k, v in signal_contributions.items()
            if isinstance(v, dict) and (v.get("score", 0.5) > 0.55 or v.get("score", 0.5) < 0.45)
        ]
    nudge_correct = bool(correct)
    scale = 1.0
    extra: Dict[str, Any] = {}
    if capture_mode_enabled() and capture is not None:
        flag = capture_nudge_correct(capture)
        if flag is None:
            return EffectResult.APPLIED
        nudge_correct = bool(flag)
        mult = nudge_multiplier(capture)
        if mult is None:
            return EffectResult.APPLIED
        scale = float(mult)
        extra = {"band": capture.band, "capture": capture.capture_capped}
    from internal.learning import expired_recovery
    from internal.learning.predictions_store import _row_key

    row_key = _row_key(prediction)
    failed = False
    for signal_name in active_signals:
        sub_effect = f"signal:{signal_name}"
        try:
            # Fail closed: an unreadable journal raises, so this signal is not nudged and the
            # effect stays pending. A signal that already holds its receipt is not nudged again.
            if expired_recovery.effect_is_indeterminate(prediction, sub_effect):
                continue
            if row_key is not None and expired_recovery.has_effect_receipt(row_key, sub_effect):
                continue
            with _cycle_persist_guard_safe():
                if _cycle_writes_revoked_safe():
                    return EffectResult.SKIPPED
                nudge_signal_weight(
                    horizon_type,
                    signal_name,
                    nudge_correct,
                    scale=scale,
                    extra=extra or None,
                    raise_on_refused=True,
                )
        except expired_recovery.LearningEffectReceiptsLockTimeout:
            raise
        except Exception:
            failed = True
            logger.warning("signal nudge failed id=%s signal=%s", prediction.get("id"), signal_name, exc_info=True)
            continue
        if row_key is not None:
            try:
                expired_recovery.write_effect_receipt(row_key, sub_effect)
            except expired_recovery.LearningEffectReceiptsLockTimeout:
                # The weight moved: mark it before the caller's apply lock is released.
                expired_recovery.mark_applied_effect_indeterminate(prediction, sub_effect)
                raise
            except Exception:
                logger.exception("signal nudge receipt not written id=%s signal=%s", prediction.get("id"), signal_name)
                expired_recovery.mark_applied_effect_indeterminate(prediction, sub_effect)
    return EffectResult.FAILED if failed else EffectResult.APPLIED

def resolve_prediction_at_horizon(
    prediction: Dict[str, Any],
    *,
    now: Optional[datetime] = None,
    live_prices: Optional[Dict[Any, float]] = None,
    grace_multiple: float = _EXPIRY_GRACE_MULTIPLE,
    subnet_row: Optional[Dict[str, Any]] = None,
    apply_judge_nudge: bool = True,
    cache: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Grade at ``resolve_at`` price; expire late rows; never use stale live price."""
    # An abandoned cycle must not nudge learning state. Its predictions save is
    # skipped by _save_json, so the revived cycle would grade and nudge this row again.
    if _cycle_writes_revoked_safe():
        return prediction
    if _already_graded(prediction):
        return prediction
    now = now or datetime.now(timezone.utc)
    resolve_at = _parse_resolve_at(prediction)
    if resolve_at is None:
        return _expire_prediction(prediction, now)

    if _is_expired(prediction, resolve_at, now, grace_multiple):
        return _expire_prediction(prediction, now)

    if now < resolve_at:
        prediction["status"] = "pending"
        return prediction

    status, price, meta = lookup_horizon_price(
        prediction,
        resolve_at=resolve_at,
        now=now,
        live_prices=live_prices,
        cache=cache,
    )
    if status != "ok" or price <= 0:
        if _is_expired(prediction, resolve_at, now, grace_multiple):
            # Mark explicitly so _expire_prediction stamps missing_price_at_horizon
            # instead of genuine_expiry — the cache was cold, not the call invalid.
            prediction["price_data_unavailable"] = True
            return _expire_prediction(prediction, now)
        prediction["status"] = "pending"
        return prediction

    ref = float(prediction.get("reference_price", 0) or 0)
    if is_price_unit_mismatch(ref, price):
        prediction["retirement_reason"] = "price_unit_mismatch"
        return _mark_ungradeable(prediction, now)
    actual_pct = compute_actual_pct(ref, price)
    correct, outcome = grade_prediction(prediction, actual_pct)
    capture = stamp_capture_fields(prediction, actual_pct)
    resolved_at = resolve_at.isoformat().replace("+00:00", "Z")
    # Revocation can land after the entry check. Check once more before anything queues,
    # so an early return leaves no effect behind.
    _ensure_subnet_snapshot(prediction, subnet_row=subnet_row)
    if _cycle_writes_revoked_safe():
        return prediction
    # Stamp now (the stamp is part of the row). The weight nudge queues behind the save.
    stamped_expert, _expert_source = _stamp_expert_attribution(prediction)
    expert = stamped_expert
    _run_or_defer(
        prediction,
        lambda: _nudge_attributed_expert(
            prediction, correct=bool(correct), capture=capture, stamped_expert=stamped_expert
        ),
        "expert",
    )

    # Impact is staged before the save and written after it, so the row carries the
    # value and the trail still sees it. Effects below queue in the original order.
    if not _skip_council_learning(prediction):
        _stage_or_run_impact(prediction, bool(correct))
    _finalize_row_fields(
        prediction,
        actual_pct=actual_pct,
        outcome=outcome,
        correct=correct,
        resolved_price=price,
        resolved_at=resolved_at,
        price_meta=meta,
    )
    _note_judge_nudge(prediction, apply_judge_nudge)
    _run_or_defer(
        prediction,
        lambda: _finalize_effects_deferred(prediction, apply_judge_nudge=apply_judge_nudge),
        "finalize",
    )
    if not _skip_council_learning(prediction):
        # Read the grade-time signals now: the caller removes them from the row after grading.
        rsi_at_grade = prediction.get("_rsi_signal")
        volume_at_grade = prediction.get("_volume_signal")
        deferral = _learning_deferral.get()
        if deferral is not None and (rsi_at_grade or volume_at_grade):
            from internal.learning.predictions_store import _row_key

            deferral.scenario_signals[_row_key(prediction)] = {
                k: v for k, v in (("rsi", rsi_at_grade), ("volume", volume_at_grade)) if v
            }
        _run_or_defer(
            prediction,
            lambda: _record_scenario_outcome(
                prediction,
                actual_pct,
                outcome,
                bool(correct),
                expert,
                rsi_signal=rsi_at_grade,
                volume_signal=volume_at_grade,
            ),
            "scenario",
        )
        _run_or_defer(
            prediction,
            lambda: _nudge_signal_weights(prediction, bool(correct), capture=capture),
            "signal",
        )
    elif is_pump_desk_claim(prediction):
        _run_or_defer(prediction, lambda: _adapt_pump_calibration(prediction), "pump")
    return prediction


def _nudge_impact_strength(prediction: Dict[str, Any], correct: bool) -> EffectResult:
    """Let SimiVision dial impact_strength when size tilt over/under-corrects.

    Returns FAILED when the nudge raised or the soul-map write was refused."""
    if _in_replay_mode():
        return EffectResult.APPLIED
    if learning_frozen():
        log_skip("nudge_impact_strength", _impact_tier(prediction) or "impact_strength", SOUL_MAP_PATH)
        return EffectResult.APPLIED
    try:
        from internal.council.weights import load_impact_strength

        impact = prediction.get("market_impact") or prediction.get("impact") or {}
        tier = None
        if isinstance(impact, dict):
            tier = impact.get("tier")
        if not tier:
            tier = prediction.get("impact_tier")
        before = float(load_impact_strength())
        after = float(nudge_impact_strength(bool(correct), tier=tier, raise_on_refused=True))
        prediction["impact_strength_after"] = after
    except Exception:
        logger.warning("impact strength nudge failed id=%s", prediction.get("id"), exc_info=True)
        return EffectResult.FAILED
    # The weight is saved once the nudge returns. A trail failure must not leave the effect pending.
    if abs(after - before) >= 1e-9:
        try:
            from internal.learning.trail_bus import emit_impact_strength_change

            emit_impact_strength_change(
                before=before,
                after=after,
                correct=bool(correct),
                tier=str(tier) if tier else None,
                prediction_id=str(prediction.get("id") or "") or None,
            )
        except Exception:
            logger.exception("impact strength trail emit failed id=%s", prediction.get("id"))
    return EffectResult.APPLIED


def is_grade_eligible(row: Dict[str, Any]) -> bool:
    """True when a resolved row counts in council hit/miss stats.

    Excludes duplicate/expired/ungradeable outcomes, shadow and counterfactual
    rows, pump-desk claims, price-unit-mismatch retirements, and rows the
    learning-eval contract excludes. Shared by ``_compute_stats`` and the
    resolver hit rate (LEDGER-0 A6).
    """
    return bool(
        isinstance(row, dict)
        and row.get("outcome") not in {"duplicate", "expired", "ungradeable"}
        and row.get("correct") is not None
        and not is_pump_desk_claim(row)
        and not _is_shadow(row)
        and row.get("retirement_reason") != "price_unit_mismatch"
        and not is_excluded_from_learning_eval(row)
    )


def _compute_stats(data: Dict[str, Any]) -> Dict[str, Any]:
    resolved = data.get("resolved", [])
    pending = data.get("predictions", [])
    # Council trust banner must not absorb pump_lead or shadow/counterfactual grades.
    gradable = [r for r in resolved if is_grade_eligible(r)]
    correct = sum(1 for r in gradable if r.get("correct") is True)
    wrong = sum(1 for r in gradable if r.get("correct") is False)
    shadow_gradable = [
        r
        for r in resolved
        if r.get("outcome") not in {"duplicate", "expired", "ungradeable"}
        and r.get("correct") is not None
        and _is_shadow(r)
        and not is_pump_desk_claim(r)
        and r.get("retirement_reason") != "price_unit_mismatch"
        and not is_excluded_from_learning_eval(r)
    ]
    expired = sum(
        1
        for r in resolved
        if r.get("outcome") == "expired" and not is_pump_desk_claim(r) and not _is_shadow(r)
    )
    ungradeable = sum(
        1
        for r in resolved
        if r.get("outcome") == "ungradeable" and not is_pump_desk_claim(r) and not _is_shadow(r)
    )
    price_data_unavailable = sum(
        1
        for r in resolved
        if r.get("retirement_reason") == "missing_price_at_horizon"
        and not is_pump_desk_claim(r)
        and not _is_shadow(r)
    )
    historical_hydration_ungradeable = sum(
        1
        for r in resolved
        if r.get("historical_hydration_attempted")
        and r.get("outcome") in {"expired", "ungradeable"}
        and not is_pump_desk_claim(r)
        and not _is_shadow(r)
    )
    genuine_expired = sum(
        1
        for r in resolved
        if r.get("outcome") == "expired"
        and r.get("retirement_reason") == "genuine_expiry"
        and not is_pump_desk_claim(r)
        and not _is_shadow(r)
    )
    duplicates = sum(1 for r in resolved if r.get("outcome") == "duplicate")
    council_pending = sum(
        1 for r in pending if not is_pump_desk_claim(r) and not _is_shadow(r)
    )
    pump_pending = sum(1 for r in pending if is_pump_desk_claim(r))
    total = (
        len([r for r in resolved if not is_pump_desk_claim(r) and not _is_shadow(r)])
        + council_pending
    )
    stats: Dict[str, Any] = {
        "correct": correct,
        "wrong": wrong,
        "expired": expired,
        "expired_genuine": genuine_expired,
        "ungradeable": ungradeable,
        "price_data_unavailable": price_data_unavailable,
        "historical_hydration_ungradeable": historical_hydration_ungradeable,
        "duplicate": duplicates,
        "pending": council_pending,
        "council_pending": council_pending,
        "pump_pending": pump_pending,
        "total_pending": council_pending + pump_pending,
        "total": total,
        "shadow_graded": len(shadow_gradable),
    }
    if correct + wrong > 0:
        stats["accuracy"] = round(correct / (correct + wrong), 3)
    else:
        stats["accuracy"] = 0.0

    # Cold-cache alert: ratio of price_data_unavailable retirements to all
    # non-pump, non-shadow resolved rows.  Includes expired + ungradeable so
    # the denominator reflects every row that passed through the resolver.
    total_resolved = len(
        [r for r in resolved if not is_pump_desk_claim(r) and not _is_shadow(r)]
    )
    # Use the raw ratio for threshold comparison to avoid rounding artefacts
    # (e.g. 5.003% rounds to 5.00% and would silently bypass a 5.002% threshold).
    # Round only the externally-reported value that operators/UIs display.
    _raw_ratio: Optional[float] = (
        price_data_unavailable / total_resolved if total_resolved > 0 else None
    )
    cold_cache_ratio: Optional[float] = (
        round(_raw_ratio, 4) if _raw_ratio is not None else None
    )
    cold_cache_alert: bool = (
        _raw_ratio is not None and _raw_ratio > COLD_CACHE_ALERT_RATIO
    )
    stats["cold_cache_ratio"] = cold_cache_ratio
    stats["cold_cache_alert"] = cold_cache_alert

    return stats


def _scenario_signals_for_subnet(subnet: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not isinstance(subnet, dict):
        return {}
    out: Dict[str, Any] = {}
    try:
        from internal.council.state_vector import _compute_technical_indicators
        indicators = _compute_technical_indicators(subnet, allow_hydration=False)
        rsi = indicators.get("rsi")
        if isinstance(rsi, dict) and rsi.get("signal"):
            out["rsi"] = rsi.get("signal")
    except Exception:
        pass
    try:
        vol = float(subnet.get("volume", 0) or 0)
        if vol >= 1_000_000:
            out["volume"] = "high"
        elif vol >= 100_000:
            out["volume"] = "medium"
        elif vol > 0:
            out["volume"] = "low"
    except Exception:
        pass
    return out


def expire_stale_predictions(
    *,
    grace_multiple: float = _EXPIRY_GRACE_MULTIPLE,
) -> Dict[str, Any]:
    data = _load_json(
        PREDICTIONS_PATH,
        {"predictions": [], "resolved": [], "stats": {"correct": 0, "wrong": 0, "pending": 0}},
        fail_closed=True,
    )
    before = deepcopy(data)
    predictions: List[Dict[str, Any]] = list(data.get("predictions", []))
    resolved: List[Dict[str, Any]] = list(data.get("resolved", []))
    now = datetime.now(timezone.utc)

    still_pending: List[Dict[str, Any]] = []
    expired_now: List[Dict[str, Any]] = []

    for pred in predictions:
        if not isinstance(pred, dict):
            continue
        resolve_at = _parse_resolve_at(pred)
        if resolve_at is None or _is_expired(pred, resolve_at, now, grace_multiple):
            _expire_prediction(pred, now)
            resolved.append(pred)
            expired_now.append(pred)
        else:
            still_pending.append(pred)

    data["predictions"] = still_pending
    data["resolved"] = resolved
    data["stats"] = _compute_stats(data)
    data["watchdog"] = check_resolver_watchdog(still_pending, now=now)
    commit_result = _commit_ledger_changes(
        before, data, path=PREDICTIONS_PATH, caller="resolver", trigger="expire"
    )
    if commit_result.conflicts:
        # Conflicted rows were not written, so they did not expire now.
        expired_now = _committed_only(expired_now, commit_result)
        _adopt_committed_ledger(data, commit_result)
        still_pending, resolved = data["predictions"], data["resolved"]
        data["watchdog"] = check_resolver_watchdog(still_pending, now=now)

    return {
        "expired_now": expired_now,
        "resolved": resolved,
        "pending": still_pending,
        "stats": data["stats"],
        "watchdog": data["watchdog"],
    }


def _row_prediction_id(row: Any) -> Optional[str]:
    if not isinstance(row, dict):
        return None
    return normalize_prediction_id(row.get("id"))


def _warn_idless_open_positions() -> None:
    count = 0
    try:
        for judge in all_portfolios().values():
            if not isinstance(judge, dict):
                continue
            for pos in judge.get("open_positions") or []:
                if not isinstance(pos, dict):
                    continue
                if normalize_prediction_id(pos.get("id")) is None:
                    count += 1
    except Exception:
        logger.exception("failed counting open positions with no prediction id")
    if count:
        logger.warning("open positions with no prediction id: %s", count)


def _merge_regraded_resolved(
    resolved: List[Dict[str, Any]], fresh: Optional[List[Dict[str, Any]]] = None
) -> List[Dict[str, Any]]:
    """Re-sync rows regrade_expired_predictions updated on disk (RF-3 follow-up)."""
    if fresh is None:
        fresh = _load_json(PREDICTIONS_PATH, {}).get("resolved") or []
    by_id = {
        nid: row
        for row in fresh
        if (nid := _row_prediction_id(row)) is not None
    }
    if not by_id:
        return resolved
    return [
        (
            by_id[nid]
            if (nid := _row_prediction_id(row)) is not None and nid in by_id
            else row
        )
        for row in resolved
    ]


def resolve_due_predictions(
    subnets: Optional[List[Dict[str, Any]]] = None,
    *,
    horizon_hours: float = 24.0,
    tolerance: float = 0.5,
) -> Dict[str, Any]:
    """Resolve due predictions without network hydration on cache misses."""
    # The critical cycle must remain bounded by local cache work. Missing
    # candles stay pending for the separately bounded recovery sweep.
    with resolver_hydration_budget(0):
        return _resolve_due_predictions(
            subnets,
            horizon_hours=horizon_hours,
            tolerance=tolerance,
        )


def _resolve_due_predictions(
    subnets: Optional[List[Dict[str, Any]]] = None,
    *,
    horizon_hours: float = 24.0,
    tolerance: float = 0.5,
) -> Dict[str, Any]:
    """Resolve due predictions. Learning for each row runs only after its save succeeds."""
    token = _learning_deferral.set(_LearningDeferral())
    try:
        return _resolve_due_predictions_body(
            subnets, horizon_hours=horizon_hours, tolerance=tolerance
        )
    finally:
        # Reset even when the cycle raises, so a later caller never inherits a queue.
        _learning_deferral.reset(token)


def _resolve_due_predictions_body(
    subnets: Optional[List[Dict[str, Any]]] = None,
    *,
    horizon_hours: float = 24.0,
    tolerance: float = 0.5,
) -> Dict[str, Any]:
    """Resolve predictions whose horizon has elapsed and persist the result."""
    _warn_idless_open_positions()
    data = _load_json(
        PREDICTIONS_PATH,
        {"predictions": [], "resolved": [], "stats": {"correct": 0, "wrong": 0, "pending": 0}},
        fail_closed=True,
    )
    before = deepcopy(data)
    now = datetime.now(timezone.utc)
    restored_now = _restore_recently_expired_predictions(data, now=now)
    if restored_now:
        # ``regrade_expired_predictions`` reads the ledger independently, so
        # make the repair visible to that pass before it runs.
        _commit_ledger_changes(
            before, data, path=PREDICTIONS_PATH, caller="resolver", trigger="restore"
        )
        before = deepcopy(data)
    raw_pending: List[Dict[str, Any]] = list(data.get("predictions", []))
    resolved: List[Dict[str, Any]] = list(data.get("resolved", []))
    pending, duplicate_rows = dedupe_predictions(raw_pending)
    resolved.extend(duplicate_rows)

    prices = fetch_prices(subnets)
    # Regrade owns its own learning queue and flushes it after its save.
    regraded_expired = regrade_expired_predictions(live_prices=prices)
    # Re-sync the in-memory resolved list whenever regrade_expired_predictions wrote
    # anything to disk — not only on successful regrades.  Without this, stamp-only
    # mutations (historical_hydration_attempted, horizon_too_old_for_history) are
    # silently overwritten when resolve_due_predictions saves its stale in-memory list.
    if regraded_expired.get("ledger_mutated") or int(regraded_expired.get("regraded") or 0) > 0:
        fresh = _load_json(PREDICTIONS_PATH, {}, fail_closed=True).get("resolved") or []
        resolved = _merge_regraded_resolved(resolved, fresh)
        before["resolved"] = _merge_regraded_resolved(before["resolved"], fresh)
    cache = _load_json(PRICE_CACHE_PATH, {})
    subnet_by_uid: Dict[Any, Dict[str, Any]] = {}
    if subnets:
        for sn in subnets:
            if isinstance(sn, dict) and sn.get("netuid") is not None:
                subnet_by_uid[sn.get("netuid")] = sn
    still_pending: List[Dict[str, Any]] = []
    resolved_now: List[Dict[str, Any]] = []
    expired_now: List[Dict[str, Any]] = []

    for pred in pending:
        if _already_graded(pred):
            resolved.append(pred)
            continue
        uid = pred.get("netuid")
        resolve_at = _parse_resolve_at(pred)
        if resolve_at is None:
            _expire_prediction(pred, now)
            resolved.append(pred)
            expired_now.append(pred)
            continue

        if _is_expired(pred, resolve_at, now):
            # HOLD counterfactual shadows are research rows — retire past grace without
            # the council late-grade hydrate path so they cannot rot in pending.
            if _is_shadow(pred):
                if pred.get("price_data_unavailable"):
                    pred["price_data_unavailable"] = True
                _expire_prediction(pred, now)
                resolved.append(pred)
                expired_now.append(pred)
                continue
            # Pump leads past grace: candle-grade if quality sample, else ungradeable.
            # Never expire with a late live price (would falsify +2%/1h).
            if is_pump_desk_claim(pred):
                try:
                    from internal.learning.pump_lead_recover import (
                        grade_pump_lead_at_resolve_candle,
                    )

                    # Critical cycles do not hydrate; recovery handles cold
                    # price-cache windows separately.
                    recovered = grade_pump_lead_at_resolve_candle(
                        pred, now=now, hydrate=False
                    )
                    if recovered.get("status") == "resolved":
                        resolved.append(recovered)
                        resolved_now.append(recovered)
                        continue
                    if recovered.get("status") == "ungradeable":
                        resolved.append(recovered)
                        resolved_now.append(recovered)
                        continue
                except Exception:
                    pass
            else:
                # Non-pump predictions past grace: attempt a candle-based late
                # grade before retiring so a cold price_cache at the original
                # deadline does not permanently lose a valid call.
                # Reload only after a dispatched fetch. A rate-limit or a zero
                # hydration budget writes nothing, and parsing the whole cache
                # again keeps the previous copy resident.
                _late_mark = _queue_mark()
                try:
                    if hydrate_candles_for_netuid(uid):
                        cache = _load_json(PRICE_CACHE_PATH, {})
                    late_result = resolve_prediction_at_horizon(
                        pred,
                        now=now,
                        live_prices=prices,
                        subnet_row=subnet_by_uid.get(uid),
                        # This branch is explicitly the past-grace recovery
                        # path; preserve its prior candle-grade opportunity
                        # while routing the lookup through the shim.
                        # Keep the date arithmetic finite; this is only a
                        # bypass for the already-selected late-recovery path.
                        grace_multiple=1_000_000.0,
                        cache=cache,
                    )
                    if late_result.get("status") in {"resolved", "ungradeable"}:
                        resolved.append(late_result)
                        if late_result.get("status") in {"resolved", "ungradeable"}:
                            resolved_now.append(late_result)
                        continue
                    # Cache was cold or the row remained pending — signal that,
                    # not genuine expiry, before the existing expiry handling.
                    # Nothing graded, so nothing it queued may run.
                    _drop_queued_after(_late_mark)
                    pred["price_data_unavailable"] = True
                except Exception:
                    # The row is expired below, so no learning from this grade may run.
                    _drop_queued_after(_late_mark)
            _expire_prediction(pred, now)
            resolved.append(pred)
            expired_now.append(pred)
            continue

        if now >= resolve_at:
            signals = _scenario_signals_for_subnet(subnet_by_uid.get(uid))
            if signals.get("rsi"):
                pred["_rsi_signal"] = signals["rsi"]
            if signals.get("volume"):
                pred["_volume_signal"] = signals["volume"]
            before_status = pred.get("status")
            _grade_mark = _queue_mark()
            resolve_prediction_at_horizon(
                pred,
                now=now,
                live_prices=prices,
                subnet_row=subnet_by_uid.get(uid),
                cache=cache,
            )
            if pred.get("status") not in {"resolved", "ungradeable"}:
                _drop_queued_after(_grade_mark)
            pred.pop("_rsi_signal", None)
            pred.pop("_volume_signal", None)
            if pred.get("status") == "pending" and before_status == "pending":
                still_pending.append(pred)
            elif pred.get("status") == "expired":
                resolved.append(pred)
                expired_now.append(pred)
            elif pred.get("status") in {"resolved", "ungradeable"}:
                resolved.append(pred)
                resolved_now.append(pred)
            else:
                still_pending.append(pred)
        else:
            still_pending.append(pred)

    data["predictions"] = still_pending
    data["resolved"] = resolved
    data["stats"] = _compute_stats(data)
    data["watchdog"] = check_resolver_watchdog(still_pending, now=now)
    _stamp_deferred_learning_pending(_learning_deferral.get(), resolved)
    commit_result = _commit_ledger_changes(
        before, data, path=PREDICTIONS_PATH, caller="resolver", trigger="resolve"
    )
    # Learning runs only now. A refused save raised above, so none of it ran.
    _flush_deferred_learning(_learning_deferral.get(), commit_result)
    if commit_result.conflicts:
        # Conflicted rows were not written, so they are not resolved or expired now.
        resolved_now = _committed_only(resolved_now, commit_result)
        expired_now = _committed_only(expired_now, commit_result)
        _adopt_committed_ledger(data, commit_result)
        still_pending, resolved = data["predictions"], data["resolved"]
        data["watchdog"] = check_resolver_watchdog(still_pending, now=now)

    # Cold-cache spike alert — log at WARNING level so operators see it without
    # log diving.  Emitted once per resolver run when the ratio exceeds threshold.
    _stats = data["stats"]
    if _stats.get("cold_cache_alert"):
        _ratio = _stats.get("cold_cache_ratio")
        _unavail = _stats.get("price_data_unavailable", 0)
        logger.warning(
            "Cold-cache alert: price_data_unavailable ratio %.1f%% (count=%d) exceeds "
            "threshold %.1f%% (COLD_CACHE_ALERT_RATIO=%.4f). "
            "Check price_cache.json coverage and subnet candle hydration.",
            (_ratio or 0) * 100,
            _unavail,
            COLD_CACHE_ALERT_RATIO * 100,
            COLD_CACHE_ALERT_RATIO,
        )

    try:
        from internal.learning.trail_bus import emit_accuracy_update

        stats = data["stats"]
        emit_accuracy_update(
            accuracy=float(stats.get("accuracy", 0) or 0),
            correct=int(stats.get("correct", 0) or 0),
            wrong=int(stats.get("wrong", 0) or 0),
            pending=int(stats.get("pending", 0) or 0),
            resolved_now=len(resolved_now),
        )
    except Exception:
        pass
    return {
        "resolved_now": resolved_now,
        "expired_now": expired_now,
        "restored_now": restored_now,
        "duplicates_now": duplicate_rows,
        "regraded_expired": regraded_expired,
        "resolved": resolved,
        "pending": still_pending,
        "stats": data["stats"],
        "watchdog": data["watchdog"],
    }


def regrade_expired_predictions(
    *,
    live_prices: Optional[Dict[Any, float]] = None,
    limit: int = 50,
) -> Dict[str, Any]:
    """Retry grading expired rows when price cache now has horizon candles (RF-3).

    Learning for each regraded row runs only after the regrade save succeeds.
    """
    token = _learning_deferral.set(_LearningDeferral())
    try:
        return _regrade_expired_predictions_body(live_prices=live_prices, limit=limit)
    finally:
        # Anything still queued belongs to a save that never ran, so it is dropped, not run.
        _learning_deferral.reset(token)


def _regrade_expired_predictions_body(
    *,
    live_prices: Optional[Dict[Any, float]] = None,
    limit: int = 50,
) -> Dict[str, Any]:
    """Body of regrade_expired_predictions. Runs inside its own learning deferral."""
    data = _load_json(
        PREDICTIONS_PATH,
        {"predictions": [], "resolved": [], "stats": {}},
        fail_closed=True,
    )
    before = deepcopy(data)
    resolved: List[Dict[str, Any]] = list(data.get("resolved", []))
    regraded: List[Dict[str, Any]] = []
    attempted = 0
    cache: Optional[Dict[str, Any]] = None

    too_old_updated: List[int] = []  # indices updated to horizon_too_old_for_history
    hist_stamp_updated: List[int] = []  # indices stamped historical_hydration_attempted but still ungradeable
    hist_hydration_attempted = 0  # rows where historical hydration was dispatched (True or False, not None)
    hist_hydration_ungradeable = 0  # subset that still could not be graded after hydration

    for idx, pred in enumerate(resolved):
        if attempted >= limit:
            break
        if not isinstance(pred, dict) or pred.get("outcome") != "expired":
            continue
        resolve_at = _parse_resolve_at(pred)
        if resolve_at is None:
            continue
        attempted += 1
        copy = dict(pred)
        copy["status"] = "pending"
        copy.pop("outcome", None)
        copy.pop("resolved_at", None)
        # Hydrate cold-cache rows before retrying so a missing candle window
        # that caused the original missing_price_at_horizon retirement can now
        # be resolved from a freshly-fetched OHLCV feed.
        # For old horizons (>24 h) the standard 7-day rolling window does not
        # reach back far enough; use historical hydration which computes the
        # required number of days and fetches a wider OHLCV slice.
        # When historical hydration returns None the prediction is older than
        # CALIBRATION_HIST_MAX_DAYS; retire it with a distinct reason so the
        # regrade loop does not repeatedly attempt an unboundedly large fetch.
        hydration_dispatched = False
        if pred.get("retirement_reason") == "missing_price_at_horizon":
            try:
                now_for_age = datetime.now(timezone.utc)
                age_hours = (now_for_age - resolve_at).total_seconds() / 3600.0
                if age_hours > 24.0:
                    hydrate_result = hydrate_candles_for_netuid_historical(
                        copy.get("netuid"), resolve_at
                    )
                    if hydrate_result is None:
                        # Cap fired — prediction is too old to hydrate safely.
                        updated = dict(pred)
                        updated["retirement_reason"] = "horizon_too_old_for_history"
                        resolved[idx] = updated
                        too_old_updated.append(idx)
                        continue
                    # hydrate_result is True (fetched) or False (rate-limited) — either
                    # way the historical hydration path was attempted for this row.
                    copy["historical_hydration_attempted"] = True
                    hydration_dispatched = True
                    hist_hydration_attempted += 1
                else:
                    hydrate_candles_for_netuid(copy.get("netuid"))
                    hydration_dispatched = True
            except Exception:
                pass
        if hydration_dispatched:
            # Unconditionally refresh after every hydration dispatch so the
            # grade sees any candles written by the dispatch.
            cache = _load_json(PRICE_CACHE_PATH, {})
        elif cache is None:
            # The first row that reaches grading gets the batch snapshot.
            cache = _load_json(PRICE_CACHE_PATH, {})
        attempt_now = resolve_at + timedelta(minutes=5)
        _regrade_mark = _queue_mark()
        result = resolve_prediction_at_horizon(
            copy,
            now=attempt_now,
            live_prices=live_prices,
            apply_judge_nudge=False,
            cache=cache,
        )
        grading_succeeded = (
            result.get("outcome") not in {"duplicate", "expired", "ungradeable"}
            and result.get("actual_pct") is not None
        )
        if not grading_succeeded:
            _drop_queued_after(_regrade_mark)
        if grading_succeeded:
            resolved[idx] = result
            regraded.append(result)
        else:
            # Persist the historical_hydration_attempted stamp to the on-disk row
            # so operators can distinguish "hydration was tried, still no price"
            # from "hydration was never triggered at all".
            if hydration_dispatched:
                if not pred.get("historical_hydration_attempted"):
                    updated = dict(pred)
                    updated["historical_hydration_attempted"] = True
                    resolved[idx] = updated
                    hist_stamp_updated.append(idx)
                hist_hydration_ungradeable += 1

    needs_save = bool(regraded or too_old_updated or hist_stamp_updated)
    if needs_save:
        data["resolved"] = resolved
        data["stats"] = _compute_stats(data)
        _stamp_deferred_learning_pending(_learning_deferral.get(), resolved)
        commit_result = _commit_ledger_changes(
            before, data, path=PREDICTIONS_PATH, caller="resolver", trigger="regrade"
        )
        # Learning for these rows runs only now. A refused save raised above, so none ran.
        _flush_deferred_learning(_learning_deferral.get(), commit_result)
        regraded = _committed_only(regraded, commit_result)
        if commit_result.conflicts:
            _adopt_committed_ledger(data, commit_result)

    return {
        "attempted": attempted,
        "regraded": len(regraded),
        "historical_hydration_attempted": hist_hydration_attempted,
        "historical_hydration_ungradeable": hist_hydration_ungradeable,
        # True whenever any on-disk mutation happened (not only successful regrades).
        # resolve_due_predictions must re-sync its in-memory resolved list whenever
        # this flag is set, or any stamp/retirement updates are silently overwritten.
        "ledger_mutated": needs_save,
        "stats": data.get("stats", _compute_stats(data)),
    }


def get_resolved_predictions() -> Dict[str, Any]:
    """Return the current resolved prediction ledger without mutating it."""
    data = _load_json(
        PREDICTIONS_PATH,
        {"predictions": [], "resolved": [], "stats": {"correct": 0, "wrong": 0, "pending": 0}},
    )
    data["stats"] = _compute_stats(data)
    return {
        "resolved": data.get("resolved", []),
        "stats": data["stats"],
    }
