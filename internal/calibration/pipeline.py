"""Retrain → Cert → Fire for council expert weights (Phase N)."""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from internal.council.deduplication import mark_duplicates_in_resolved
from internal.council.grading import (
    direction_correct,
    hybrid_score,
    hybrid_score_status,
)
from internal.council.resolver import PREDICTIONS_PATH, _normalize_expert
from internal.learning.freeze import learning_frozen, log_skip
from internal.council.weights import (
    ConcurrentWeightUpdate,
    DEFAULT_WEIGHTS,
    load_weights,
    save_weights,
)

MIN_RESOLVED_SAMPLE = 30
CERT_BACKTEST_N = 50
WEIGHT_FLOOR = 0.3
WEIGHT_CEILING = 2.0
MAX_EXPERT_RATIO = 2.0

logger = logging.getLogger(__name__)

_retrain_lock = threading.Lock()
_retrain_in_progress = False

_EXCLUDED_STATUSES = frozenset({"duplicate", "expired", "ungradeable"})


class FireError(Exception):
    """Weight swap failed verification or IO.

    rollback_status is one of: not_needed | ok | conflict | refused | unknown.
    """

    def __init__(self, message: str, *, rollback_status: str = "not_needed") -> None:
        super().__init__(message)
        self.rollback_status = rollback_status


def _utcnow_z() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _load_json(path: str, default: Dict[str, Any]) -> Dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else default
    except Exception:
        return default


def _load_calibration_state(soul_map_path: str) -> Dict[str, Any]:
    data = _load_json(soul_map_path, {})
    adv = data.get("adversarial_state")
    if not isinstance(adv, dict):
        return {}
    cal = adv.get("calibration")
    return dict(cal) if isinstance(cal, dict) else {}


def _save_calibration_state(
    patch: Dict[str, Any],
    *,
    soul_map_path: str,
) -> bool:
    from internal.council.weights import _mutate_raw

    def _apply(data: Dict[str, Any]) -> None:
        adv = data.setdefault("adversarial_state", {})
        if not isinstance(adv, dict):
            adv = {}
            data["adversarial_state"] = adv
        cal = adv.setdefault("calibration", {})
        if not isinstance(cal, dict):
            cal = {}
            adv["calibration"] = cal
        cal.update(patch)
        history = cal.get("history")
        if not isinstance(history, list):
            history = []
        event = patch.get("last_event")
        if isinstance(event, dict):
            history = (history + [event])[-5:]
            cal["history"] = history

    ok = _mutate_raw(_apply, soul_map_path)
    if not ok:
        logger.warning("calibration state write refused for %s", soul_map_path)
    return ok


def _gradeable_row(row: Dict[str, Any]) -> bool:
    if not isinstance(row, dict):
        return False
    status = str(row.get("status", "")).lower()
    if status in _EXCLUDED_STATUSES:
        return False
    if row.get("outcome") in {"duplicate", "expired", "ungradeable"}:
        return False
    if row.get("correct") is None:
        return False
    actual = row.get("actual_pct")
    if actual is None:
        return False
    from internal.accuracy_lift.populations import is_council_trust_row

    if not is_council_trust_row(row):
        return False
    from internal.council.grading import is_excluded_from_learning_eval

    if is_excluded_from_learning_eval(row):
        return False
    return _normalize_expert(row) is not None


def load_training_rows(
    predictions_path: str = PREDICTIONS_PATH,
) -> List[Dict[str, Any]]:
    """Load deduped gradeable resolved rows from post-J predictions store."""
    data = _load_json(
        predictions_path,
        {"predictions": [], "resolved": [], "stats": {}},
    )
    resolved = list(data.get("resolved") or [])
    resolved = mark_duplicates_in_resolved(resolved)
    return [row for row in resolved if _gradeable_row(row)]


def _compress_ratio(weights: Dict[str, float], max_ratio: float) -> Dict[str, float]:
    """Pull extremes toward mean until max/min <= max_ratio."""
    w = {k: float(v) for k, v in weights.items()}
    for _ in range(8):
        vals = list(w.values())
        if not vals:
            return w
        lo, hi = min(vals), max(vals)
        if lo <= 0 or hi / lo <= max_ratio:
            break
        mean = sum(vals) / len(vals)
        for name in w:
            w[name] = w[name] * 0.5 + mean * 0.5
    return {k: round(v, 4) for k, v in w.items()}


def compute_proposed_weights(
    rows: List[Dict[str, Any]],
    *,
    floor: float = WEIGHT_FLOOR,
    ceiling: float = WEIGHT_CEILING,
    max_ratio: float = MAX_EXPERT_RATIO,
) -> Dict[str, float]:
    """Laplace-smoothed per-expert accuracy scaled to [floor, ceiling].

    Capture mode uses ``sum(min(c,1))/n``; legacy keeps direction-only counts.
    """
    from internal.council.capture import (
        BAND_HIT,
        BAND_MISS,
        BAND_NEAR_HIT,
        capture_from_row,
        capture_mode_enabled,
    )

    capture_on = capture_mode_enabled()
    stats: Dict[str, Dict[str, float]] = {
        name: {"correct": 0.0, "capture_sum": 0.0, "total": 0.0}
        for name in DEFAULT_WEIGHTS
    }
    for row in rows:
        expert = _normalize_expert(row)
        if not expert or expert not in stats:
            continue
        if capture_on:
            cap = capture_from_row(row)
            if cap.band not in {BAND_HIT, BAND_NEAR_HIT, BAND_MISS}:
                continue
            stats[expert]["total"] += 1
            if cap.capture_capped is not None:
                stats[expert]["capture_sum"] += min(float(cap.capture_capped), 1.0)
        else:
            try:
                actual_pct = float(row.get("actual_pct", 0) or 0)
            except (TypeError, ValueError):
                continue
            stats[expert]["total"] += 1
            if direction_correct(row, actual_pct):
                stats[expert]["correct"] += 1

    proposed: Dict[str, float] = {}
    span = ceiling - floor
    for name in DEFAULT_WEIGHTS:
        total = stats[name]["total"]
        if capture_on:
            accuracy = (stats[name]["capture_sum"] + 1) / (total + 2)
        else:
            accuracy = (stats[name]["correct"] + 1) / (total + 2)
        proposed[name] = round(floor + accuracy * span, 4)

    proposed = _compress_ratio(proposed, max_ratio)
    for name in proposed:
        proposed[name] = round(
            max(floor, min(ceiling, proposed[name])),
            4,
        )
    return proposed


def _holdout_rows(rows: List[Dict[str, Any]], backtest_n: int) -> List[Dict[str, Any]]:
    def _sort_key(row: Dict[str, Any]) -> str:
        return str(row.get("resolved_at") or row.get("created_at") or "")

    ordered = sorted(rows, key=_sort_key)
    if backtest_n <= 0:
        return ordered
    return ordered[-backtest_n:]


def _cert_row_score(
    row: Dict[str, Any],
    actual_pct: float,
    *,
    hybrid_sample_n: Optional[int] = None,
) -> float:
    """Capture-capped score in capture mode; else J4 hybrid / direction-only."""
    from internal.council.capture import capture_from_row, capture_mode_enabled

    if capture_mode_enabled():
        probe = dict(row)
        if probe.get("actual_pct") is None:
            probe["actual_pct"] = actual_pct
        cap = capture_from_row(probe)
        if cap.capture_capped is not None:
            return min(float(cap.capture_capped), 1.0)
        return 0.0
    try:
        actual = float(actual_pct)
    except (TypeError, ValueError):
        return 0.0
    mag_src = str(row.get("magnitude_source") or "")
    if mag_src == "signal_impact":
        status = hybrid_score_status(
            rows=None if hybrid_sample_n is None else [row] * hybrid_sample_n
        )
        if status.get("ready"):
            hs = hybrid_score(row, actual, sample_n=int(status.get("n") or 0))
            if hs is not None:
                return float(hs)
    return 1.0 if direction_correct(row, actual) else 0.0


def _weighted_accuracy(
    rows: List[Dict[str, Any]],
    weights: Dict[str, float],
    *,
    hybrid_sample_n: Optional[int] = None,
) -> Optional[float]:
    num = 0.0
    den = 0.0
    for row in rows:
        expert = _normalize_expert(row)
        if not expert:
            continue
        try:
            actual_pct = float(row.get("actual_pct", 0) or 0)
        except (TypeError, ValueError):
            continue
        w = float(weights.get(expert, 1.0) or 1.0)
        den += w
        num += w * _cert_row_score(row, actual_pct, hybrid_sample_n=hybrid_sample_n)
    if den <= 0:
        return None
    return round(num / den, 4)


def _sanity_checks(weights: Dict[str, float]) -> List[str]:
    errors: List[str] = []
    if set(weights.keys()) != set(DEFAULT_WEIGHTS.keys()):
        errors.append("missing_canonical_experts")
    vals = [float(weights.get(k, 0) or 0) for k in DEFAULT_WEIGHTS]
    if any(v != v or v <= 0 for v in vals):  # NaN or non-positive
        errors.append("invalid_values")
    if vals and min(vals) < WEIGHT_FLOOR:
        errors.append("below_floor")
    if vals and max(vals) > WEIGHT_CEILING:
        errors.append("above_ceiling")
    if vals and min(vals) > 0 and max(vals) / min(vals) > MAX_EXPERT_RATIO + 1e-6:
        errors.append("ratio_exceeded")
    return errors


def certify_weights(
    proposed: Dict[str, float],
    rows: List[Dict[str, Any]],
    *,
    current: Optional[Dict[str, float]] = None,
    min_sample: int = MIN_RESOLVED_SAMPLE,
    backtest_n: int = CERT_BACKTEST_N,
) -> Dict[str, Any]:
    """Backtest + sanity; proposed must meet or beat current on holdout."""
    current = current or load_weights()
    holdout = _holdout_rows(rows, backtest_n)
    sanity_errors = _sanity_checks(proposed)
    hybrid_status = hybrid_score_status(rows=holdout)
    hybrid_sample_n = (
        int(hybrid_status.get("n") or 0) if hybrid_status.get("ready") else None
    )
    proposed_accuracy = _weighted_accuracy(
        holdout, proposed, hybrid_sample_n=hybrid_sample_n
    )
    current_accuracy = _weighted_accuracy(
        holdout, current, hybrid_sample_n=hybrid_sample_n
    )
    signal_impact_n = sum(
        1
        for row in holdout
        if str(row.get("magnitude_source") or "") == "signal_impact"
    )

    report: Dict[str, Any] = {
        "passed": False,
        "sample_size": len(rows),
        "holdout_size": len(holdout),
        "min_sample": min_sample,
        "proposed_accuracy": proposed_accuracy,
        "current_accuracy": current_accuracy,
        "sanity_errors": sanity_errors,
        "reason": None,
        "scoring_mode": (
            "hybrid" if hybrid_status.get("ready") and signal_impact_n else "direction"
        ),
        "hybrid_ready": bool(hybrid_status.get("ready")),
        "signal_impact_holdout": signal_impact_n,
    }

    if sanity_errors:
        report["reason"] = "sanity_failed"
        return report
    if len(rows) < min_sample:
        report["reason"] = "insufficient_data"
        return report
    if proposed_accuracy is None or current_accuracy is None:
        report["reason"] = "no_gradeable_holdout"
        return report
    if proposed_accuracy < current_accuracy:
        report["reason"] = "accuracy_regression"
        return report

    report["passed"] = True
    report["reason"] = "ok"
    return report


def fire_weights(
    proposed: Dict[str, float],
    *,
    soul_map_path: str = "data/soul_map.json",
) -> Dict[str, float]:
    """Atomic swap with verify; rollback to backup on failure."""
    try:
        backup = load_weights(soul_map_path)
    except ConcurrentWeightUpdate as exc:
        raise FireError("load_conflict", rollback_status="not_needed") from exc
    try:
        saved = save_weights(proposed, soul_map_path, expected_weights=backup)
    except ConcurrentWeightUpdate as exc:
        raise FireError("save_conflict", rollback_status="not_needed") from exc
    if not saved:
        raise FireError("save_refused", rollback_status="not_needed")
    try:
        verify = load_weights(soul_map_path)
    except ConcurrentWeightUpdate as exc:
        raise FireError("verify_read_conflict", rollback_status="unknown") from exc
    mismatch = any(
        abs(float(verify.get(k, 0) or 0) - float(proposed.get(k, 0) or 0)) > 1e-4
        for k in DEFAULT_WEIGHTS
    )
    if mismatch:
        try:
            rolled_back = save_weights(backup, soul_map_path, expected_weights=proposed)
        except ConcurrentWeightUpdate as exc:
            raise FireError("rollback_conflict", rollback_status="conflict") from exc
        if not rolled_back:
            raise FireError("rollback_refused", rollback_status="refused")
        raise FireError("verify_failed_after_save", rollback_status="ok")
    return verify


def _emit_retrain_trail(
    *,
    before: Dict[str, float],
    after: Optional[Dict[str, float]],
    cert: Dict[str, Any],
    fired: bool,
) -> None:
    try:
        from internal.learning.trail_events import emit_trail_event

        emit_trail_event(
            "weight_change",
            signal="calibration_retrain",
            evidence={
                "before": before,
                "after": after,
                "cert": cert,
                "fired": fired,
            },
            decision="retrain_fired" if fired else "cert_failed",
        )
    except Exception:
        pass


def _record_fire_failed(
    *,
    started_at: str,
    last_error: str,
    rollback_status: str,
    proposed: Optional[Dict[str, float]],
    soul_map_path: str,
    weights_after_failure: Optional[Dict[str, float]] = None,
    weights_after_failure_error: Optional[str] = None,
) -> bool:
    payload: Dict[str, Any] = {
        "last_retrain_at": started_at,
        "last_cert_status": "fire_failed",
        "last_error": last_error,
        "rollback_status": rollback_status,
        "proposed_weights": proposed,
        "retrain_in_progress": False,
    }
    if weights_after_failure_error is not None:
        payload["weights_after_failure_error"] = weights_after_failure_error
        payload["weights_after_failure"] = None
    else:
        payload["weights_after_failure"] = weights_after_failure
    return _save_calibration_state(payload, soul_map_path=soul_map_path)


def run_calibration_pipeline(
    *,
    dry_run: bool = False,
    force: bool = False,
    soul_map_path: str = "data/soul_map.json",
    predictions_path: str = PREDICTIONS_PATH,
) -> Dict[str, Any]:
    """Run Retrain → Cert → Fire synchronously."""
    global _retrain_in_progress
    if not dry_run and learning_frozen():
        log_skip("run_calibration_pipeline", "retrain", soul_map_path)
        return {"status": "learning_frozen"}
    if not _retrain_lock.acquire(blocking=False):
        return {"status": "in_progress", "message": "retrain already running"}

    _retrain_in_progress = True
    started_at = _utcnow_z()
    proposed: Optional[Dict[str, float]] = None
    backup: Optional[Dict[str, float]] = None

    try:
        backup = load_weights(soul_map_path)
        rows = load_training_rows(predictions_path)
        ordered_rows = sorted(
            rows,
            key=lambda row: str(row.get("resolved_at") or row.get("created_at") or ""),
        )
        holdout_n = min(max(0, int(CERT_BACKTEST_N)), len(ordered_rows))
        training_rows = ordered_rows[:-holdout_n] if holdout_n else ordered_rows
        proposed = compute_proposed_weights(training_rows)
        cert = certify_weights(proposed, rows, current=backup)
        cert["training_size"] = len(training_rows)
        cert["holdout_is_future"] = bool(holdout_n)
        allow_force = bool(force)

        if dry_run:
            return {
                "status": "dry_run",
                "started_at": started_at,
                "proposed_weights": proposed,
                "cert": cert,
                "weights": backup,
                "would_fire": bool(cert.get("passed") or allow_force),
            }

        if not cert.get("passed") and not allow_force:
            event = {
                "at": started_at,
                "status": "cert_failed",
                "cert": cert,
                "proposed_weights": proposed,
            }
            state_persisted = _save_calibration_state(
                {
                    "last_retrain_at": started_at,
                    "last_cert_status": "failed",
                    "last_cert": cert,
                    "last_event": event,
                    "retrain_in_progress": False,
                },
                soul_map_path=soul_map_path,
            )
            _emit_retrain_trail(before=backup, after=None, cert=cert, fired=False)
            return {
                "status": "cert_failed",
                "started_at": started_at,
                "proposed_weights": proposed,
                "cert": cert,
                "weights": backup,
                "state_persisted": state_persisted,
            }

        fired = fire_weights(proposed, soul_map_path=soul_map_path)
        version_entry = None
        try:
            from internal.council.formula_versions import record_calibration_version

            version_entry = record_calibration_version(
                cert=cert,
                weights_before=backup,
                weights_after=fired,
                soul_map_path=soul_map_path,
                forced=allow_force,
            )
        except Exception:
            pass
        event = {
            "at": started_at,
            "status": "fired",
            "cert": cert,
            "proposed_weights": proposed,
            "forced": allow_force,
        }
        state_persisted = _save_calibration_state(
            {
                "last_retrain_at": started_at,
                "last_cert_status": "passed" if cert.get("passed") else "forced",
                "last_cert": cert,
                "last_fired_weights": fired,
                "weights_backup": backup,
                "last_event": event,
                "retrain_in_progress": False,
            },
            soul_map_path=soul_map_path,
        )
        _emit_retrain_trail(before=backup, after=fired, cert=cert, fired=True)
        result = {
            "status": "fired",
            "started_at": started_at,
            "fired_at": _utcnow_z(),
            "proposed_weights": proposed,
            "weights": fired,
            "cert": cert,
            "forced": allow_force,
            "state_persisted": state_persisted,
        }
        if version_entry and version_entry.get("persisted") is not False:
            result["formula_version"] = version_entry
        return result
    except FireError as exc:
        weights_after_failure = None
        weights_after_failure_error = None
        try:
            weights_after_failure = load_weights(soul_map_path)
        except ConcurrentWeightUpdate:
            logger.warning(
                "post-fire weight read conflict path=%s", soul_map_path, exc_info=True
            )
            weights_after_failure_error = "concurrent_update"
        state_persisted = _record_fire_failed(
            started_at=started_at,
            last_error=str(exc),
            rollback_status=exc.rollback_status,
            proposed=proposed,
            soul_map_path=soul_map_path,
            weights_after_failure=weights_after_failure,
            weights_after_failure_error=weights_after_failure_error,
        )
        return {
            "status": "fire_failed",
            "error": str(exc),
            "rollback_status": exc.rollback_status,
            "weights_after_failure": weights_after_failure,
            "weights": weights_after_failure,
            "state_persisted": state_persisted,
        }
    except ConcurrentWeightUpdate:
        logger.warning(
            "retrain backup weight read conflict path=%s", soul_map_path, exc_info=True
        )
        state_persisted = _record_fire_failed(
            started_at=started_at,
            last_error="load_conflict",
            rollback_status="not_needed",
            proposed=proposed,
            soul_map_path=soul_map_path,
        )
        return {
            "status": "fire_failed",
            "error": "load_conflict",
            "rollback_status": "not_needed",
            "weights_after_failure": None,
            "state_persisted": state_persisted,
        }
    finally:
        _retrain_in_progress = False
        _retrain_lock.release()


def get_calibration_status(
    soul_map_path: str = "data/soul_map.json",
    predictions_path: str = PREDICTIONS_PATH,
) -> Dict[str, Any]:
    from internal.council.conviction_bands import conviction_bands_status
    from internal.council.grading import hybrid_score_status
    from internal.council.weights import load_impact_strength, load_weights

    cal = _load_calibration_state(soul_map_path)
    rows = load_training_rows(predictions_path)
    try:
        weights = load_weights(soul_map_path)
    except ConcurrentWeightUpdate:
        weights = None
    return {
        "status": "ok",
        "weights": weights,
        "impact_strength": load_impact_strength(soul_map_path),
        "hybrid_score": hybrid_score_status(),
        "conviction_band": conviction_bands_status(),
        "calibration": {
            "last_retrain_at": cal.get("last_retrain_at"),
            "last_cert_status": cal.get("last_cert_status"),
            "last_cert": cal.get("last_cert"),
            "last_error": cal.get("last_error"),
            "rollback_status": cal.get("rollback_status"),
            "resolved_sample": len(rows),
            "retrain_in_progress": _retrain_in_progress,
            "auto_retrain_enabled": os.environ.get(
                "CALIBRATION_AUTO_RETRAIN", ""
            ).lower()
            in {"1", "true", "on", "yes"},
            "history": cal.get("history", []),
            "impact_strength": {
                "value": load_impact_strength(soul_map_path),
                "range": [0.0, 2.0],
                "default": 1.0,
                "env_override": "IMPACT_STRENGTH",
                "meaning": "0=no size tilt, 1=default, 2=aggressive small-cap bias",
            },
        },
        "thresholds": {
            "min_sample": MIN_RESOLVED_SAMPLE,
            "backtest_n": CERT_BACKTEST_N,
            "weight_floor": WEIGHT_FLOOR,
            "weight_ceiling": WEIGHT_CEILING,
            "max_expert_ratio": MAX_EXPERT_RATIO,
        },
    }


def start_retrain_async(
    *,
    dry_run: bool = False,
    force: bool = False,
    soul_map_path: str = "data/soul_map.json",
    predictions_path: str = PREDICTIONS_PATH,
) -> Dict[str, Any]:
    """Non-blocking retrain for hot-path safety."""
    if not dry_run and learning_frozen():
        log_skip("start_retrain_async", "retrain", soul_map_path)
        return {"started": False, "reason": "learning_frozen"}
    if _retrain_in_progress:
        return {"started": False, "in_progress": True, "reason": "already_running"}

    def _worker() -> None:
        run_calibration_pipeline(
            dry_run=dry_run,
            force=force,
            soul_map_path=soul_map_path,
            predictions_path=predictions_path,
        )

    threading.Thread(target=_worker, daemon=True, name="calibration-retrain").start()
    return {"started": True, "in_progress": True, "dry_run": dry_run}
