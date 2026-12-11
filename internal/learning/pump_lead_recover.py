"""Recover overdue pump_lead claims with correct horizon-candle grading.

Quality-first: junk samples become ungradeable (not training fuel).
Never grades with late live prices hours after resolve_at — that would
falsify the +2%/1h claim. Candle VWAP/median at resolve_at only.

Before grading, hydrate OHLCV for overdue netuids when the resolve window
is missing from price_cache — otherwise recover burns samples as
missing_horizon_candles even when a live fetch would cover them.
"""

from __future__ import annotations

import logging
import uuid
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from internal.council.grading import (
    compute_actual_pct,
    grade_prediction,
    is_price_unit_mismatch,
    is_pump_desk_claim,
    is_pump_lead,
)
from internal.council.price_reference import (
    PRICE_CACHE_PATH,
    _bust_cache_ttl,
    price_at_resolve_at,
)
from internal.file_utils import safe_read_json, safe_write_json

logger = logging.getLogger(__name__)

PREDICTIONS_PATH = "data/predictions.json"
# Root / invalid netuids never become Upgrade-6 samples.
_SKIP_NETUIDS = frozenset({0})
PUMP_OUTCOME_HORIZONS = (0.25, 1.0, 4.0, 24.0)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _parse_ts(raw: Any) -> Optional[datetime]:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def sample_quality_ok(prediction: Dict[str, Any]) -> Tuple[bool, str]:
    """Return (ok, reason). Best samples only for hit/miss grades."""
    try:
        nu = int(prediction.get("netuid"))
    except (TypeError, ValueError):
        return False, "bad_netuid"
    if nu in _SKIP_NETUIDS or nu < 1:
        return False, "skip_root_or_invalid"

    try:
        ref = float(prediction.get("reference_price") or 0)
    except (TypeError, ValueError):
        ref = 0.0
    if ref <= 0:
        return False, "bad_reference_price"

    # Experimental combined — ranker already filtered; only need price + netuid.
    if str(prediction.get("pick_source") or "").lower() == "pump_combined_exp":
        return True, "ok"

    phase = str(prediction.get("pump_phase") or "").upper()
    badge = str(prediction.get("pump_badge") or "").upper()
    claim = str(prediction.get("pump_claim") or "").upper()
    snap = prediction.get("signal_snapshot") if isinstance(prediction.get("signal_snapshot"), dict) else {}

    try:
        buy_ratio = float(snap.get("buy_ratio", 0.5))
    except (TypeError, ValueError):
        buy_ratio = 0.5
    try:
        vol = float(snap.get("volume_intensity", 0.0))
    except (TypeError, ValueError):
        vol = 0.0

    triad_strength = str(snap.get("triad_strength") or "").upper()
    lit = 0
    if isinstance(snap.get("triad"), dict):
        t = snap["triad"]
        lit = sum(
            1
            for k in ("inflow_quiet_load", "buy_pressure", "price_coil")
            if t.get(k)
        )
    elif snap.get("triad_lit_count") is not None:
        try:
            lit = int(snap.get("triad_lit_count") or 0)
        except (TypeError, ValueError):
            lit = 0

    # Placeholder flow (common when buy/sell missing) — weak sample unless strong triad.
    placeholder_flow = abs(buy_ratio - 0.5) < 1e-6 and (vol <= 0.01 or vol >= 0.99)

    is_building = (
        phase == "ACCUMULATING"
        or badge == "BUILDING"
        or claim in {"ACCUMULATING", "BUILDING"}
    )
    is_just = claim in {"JUST_STARTED", "JUST STARTED"} or badge == "JUST STARTED"
    strong_triad = lit >= 2 or triad_strength in {"BUILDING", "STRONG"}

    if is_building or is_just:
        if placeholder_flow and not strong_triad:
            return False, "placeholder_flow_on_building"
        return True, "ok"

    # STIRRING / WARMING UP — need non-placeholder flow or triad confirmation
    if phase == "STIRRING" or badge == "WARMING UP":
        if placeholder_flow and not strong_triad:
            return False, "weak_stirring_placeholder"
        if abs(buy_ratio - 0.5) < 1e-6 and vol < 0.12 and not strong_triad:
            return False, "weak_stirring_no_flow"
        return True, "ok"

    return False, "phase_not_lead_quality"


def _mark_ungradeable(prediction: Dict[str, Any], *, reason: str, now: datetime) -> Dict[str, Any]:
    out = dict(prediction)
    out["status"] = "ungradeable"
    out["outcome"] = "ungradeable"
    out["correct"] = None
    out["actual_pct"] = None
    out["resolved_price"] = None
    out["resolved_at"] = now.isoformat().replace("+00:00", "Z")
    out["ungradeable_reason"] = reason
    out["sample_quality"] = "reject"
    return out


def _finalize_grade(
    prediction: Dict[str, Any],
    *,
    price: float,
    meta: Dict[str, Any],
    resolve_at: datetime,
) -> Dict[str, Any]:
    ref = float(prediction.get("reference_price") or 0)
    if is_price_unit_mismatch(ref, price):
        return _mark_ungradeable(
            prediction, reason="price_unit_mismatch", now=_utcnow()
        )
    actual_pct = compute_actual_pct(ref, price)
    correct, outcome = grade_prediction(prediction, actual_pct)
    out = dict(prediction)
    out["status"] = "resolved"
    out["outcome"] = outcome
    out["correct"] = bool(correct)
    out["actual_pct"] = actual_pct
    out["resolved_price"] = price
    out["resolved_at"] = resolve_at.isoformat().replace("+00:00", "Z")
    out["price_source"] = meta.get("price_source")
    out["price_lag_seconds"] = meta.get("price_lag_seconds")
    out["candles_in_window"] = meta.get("candles_in_window")
    out["sample_quality"] = "high"
    out["graded_via"] = "pump_lead_candle_recover"
    return out


def update_pump_horizon_outcomes(
    data: Dict[str, Any],
    *,
    now: Optional[datetime] = None,
    cache_path: str = PRICE_CACHE_PATH,
) -> int:
    """Backfill immutable multi-horizon pump outcomes from candle data.

    The primary resolver outcome remains the +2%/1h claim. These additional
    observations are descriptive evaluation rows and never alter trust stats.
    """
    now = now or _utcnow()
    cache = safe_read_json(cache_path, default={})
    if not isinstance(cache, dict):
        cache = {}
    updated = 0
    for row in data.get("resolved") or []:
        if not isinstance(row, dict) or not is_pump_desk_claim(row):
            continue
        created_at = _parse_ts(row.get("created_at"))
        if created_at is None:
            continue
        outcomes = row.setdefault("horizon_outcomes", {})
        if not isinstance(outcomes, dict):
            outcomes = {}
            row["horizon_outcomes"] = outcomes
        ref = float(row.get("reference_price") or 0)
        if ref <= 0:
            continue
        for horizon in PUMP_OUTCOME_HORIZONS:
            label = f"{int(horizon * 60)}m" if horizon < 1 else f"{int(horizon)}h"
            if isinstance(outcomes.get(label), dict) and outcomes[label].get("status") == "graded":
                continue
            target = created_at + timedelta(hours=horizon)
            if now < target:
                continue
            status, price, meta = price_at_resolve_at(
                row.get("netuid"),
                target,
                cache=cache,
                cache_path=cache_path,
            )
            if status != "ok" or price <= 0:
                continue
            if is_price_unit_mismatch(ref, price):
                continue
            actual_pct = compute_actual_pct(ref, price)
            outcomes[label] = {
                "status": "graded",
                "target_at": target.isoformat().replace("+00:00", "Z"),
                "price": price,
                "actual_pct": actual_pct,
                "hit": bool(actual_pct >= float(row.get("predicted_pct") or 2.0)),
                "price_source": meta.get("price_source"),
                "graded_at": now.isoformat().replace("+00:00", "Z"),
            }
            updated += 1
    return updated


def horizon_candles_ready(
    netuid: Any,
    resolve_at: datetime,
    *,
    cache: Optional[Dict[str, Any]] = None,
) -> bool:
    """True when price_cache already has a gradeable window at resolve_at."""
    status, price, _meta = price_at_resolve_at(netuid, resolve_at, cache=cache)
    return status == "ok" and price > 0


def hydrate_candles_for_resolve(
    netuid: Any,
    resolve_at: datetime,
    *,
    cache_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Ensure OHLCV covers resolve_at. Force-refetch when the window is thin.

    Busts price_cache TTL for that netuid only when coverage is missing so we
    do not skip a live fetch on a fresh-but-incomplete cache entry.
    Never synthesizes candles.
    """
    from internal.council.price_reference import _load_cache

    resolved_cache = cache_path or PRICE_CACHE_PATH
    cache = _load_cache(resolved_cache)
    if horizon_candles_ready(netuid, resolve_at, cache=cache):
        return {"netuid": netuid, "hydrated": False, "ready": True, "reason": "already_ready"}

    try:
        # Same locked read-modify-replace as fetch_ohlcv. A bare safe_write_json
        # here replaced the whole file and dropped a sibling netuid's write.
        _bust_cache_ttl(netuid, resolved_cache)
    except Exception as exc:
        logger.debug("pump_lead hydrate cache bust SN%s: %s", netuid, exc)

    candles: List[Any] = []
    try:
        from internal.indicators.price_fetcher import fetch_ohlcv

        candles = (
            fetch_ohlcv(
                str(netuid),
                use_cache=True,
                allow_synthetic=False,
                cache_path=resolved_cache,
            )
            or []
        )
    except Exception as exc:
        logger.warning("pump_lead hydrate fetch SN%s failed: %s", netuid, exc)
        return {
            "netuid": netuid,
            "hydrated": True,
            "ready": False,
            "reason": "fetch_failed",
            "error": str(exc),
            "candles": 0,
        }

    cache = _load_cache(resolved_cache)
    ready = horizon_candles_ready(netuid, resolve_at, cache=cache)
    return {
        "netuid": netuid,
        "hydrated": True,
        "ready": ready,
        "reason": "ready" if ready else "still_missing_window",
        "candles": len(candles) if isinstance(candles, list) else 0,
    }


def hydrate_overdue_pump_lead_netuids(
    predictions: List[Dict[str, Any]],
    *,
    now: Optional[datetime] = None,
    only_due: bool = True,
) -> Dict[str, Any]:
    """Hydrate unique quality-ok overdue netuids once each before grading."""
    now = now or _utcnow()
    seen: Set[str] = set()
    results: List[Dict[str, Any]] = []
    for pred in predictions:
        if not isinstance(pred, dict) or not is_pump_desk_claim(pred):
            continue
        ok, _reason = sample_quality_ok(pred)
        if not ok:
            continue
        resolve_at = _parse_ts(pred.get("resolve_at"))
        if resolve_at is None:
            continue
        if only_due and now < resolve_at:
            continue
        key = str(pred.get("netuid"))
        if key in seen:
            continue
        seen.add(key)
        results.append(hydrate_candles_for_resolve(pred.get("netuid"), resolve_at))
    return {
        "attempted": len(results),
        "ready": sum(1 for r in results if r.get("ready")),
        "fetched": sum(1 for r in results if r.get("hydrated")),
        "netuids": [r.get("netuid") for r in results],
        "details": results,
    }


def grade_pump_lead_at_resolve_candle(
    prediction: Dict[str, Any],
    *,
    now: Optional[datetime] = None,
    cache: Optional[Dict[str, Any]] = None,
    hydrate: bool = False,
) -> Dict[str, Any]:
    """Grade one pump_lead using candles at resolve_at only (no live fallback).

    When hydrate=True, attempt OHLCV fill for this netuid before lookup.
    """
    now = now or _utcnow()
    if not is_pump_desk_claim(prediction):
        return _mark_ungradeable(prediction, reason="not_pump_desk_claim", now=now)

    ok, reason = sample_quality_ok(prediction)
    if not ok:
        return _mark_ungradeable(prediction, reason=reason, now=now)

    resolve_at = _parse_ts(prediction.get("resolve_at"))
    if resolve_at is None:
        return _mark_ungradeable(prediction, reason="missing_resolve_at", now=now)
    if now < resolve_at:
        out = dict(prediction)
        out["status"] = "pending"
        return out

    if hydrate:
        hydrate_candles_for_resolve(prediction.get("netuid"), resolve_at)
        cache = None  # reload from disk after hydrate

    status, price, meta = price_at_resolve_at(
        prediction.get("netuid"),
        resolve_at,
        cache=cache,
    )
    if status != "ok" or price <= 0:
        # Honest empty — do not invent a late live price.
        return _mark_ungradeable(prediction, reason="missing_horizon_candles", now=now)

    return _finalize_grade(prediction, price=price, meta=meta, resolve_at=resolve_at)


def recover_overdue_pump_leads(
    *,
    path: Optional[str] = None,
    dry_run: bool = False,
    only_due: bool = True,
    hydrate: bool = True,
) -> Dict[str, Any]:
    """Move overdue pending pump_lead → resolved/ungradeable with candle grades."""
    resolved_path = path or PREDICTIONS_PATH
    from internal.learning.predictions_store import (
        PersistOutcome, PredictionsLedgerUnreadable, _row_key, load_predictions,
        merge_ledger_changes,
    )
    from internal.council.learning_effects import pending_pump_learning, reconcile_pump_learning

    def _learning_counts(
        before_counts: Optional[Dict[str, int]],
        after_counts: Optional[Dict[str, int]] = None,
    ) -> Dict[str, int]:
        if before_counts is None:
            return {}
        keys = (
            "applied", "recovered", "indeterminate",
            "indeterminate_historic", "failed", "busy",
        )
        # Terminal transitions sum across completed passes. Point-in-time failed/busy
        # come from the last completed pass (pass 2 when it ran, else pass 1).
        if after_counts is None:
            return {f"learning_{name}": before_counts.get(name, 0) for name in keys}
        return {
            "learning_applied": before_counts.get("applied", 0) + after_counts.get("applied", 0),
            "learning_recovered": before_counts.get("recovered", 0) + after_counts.get("recovered", 0),
            "learning_indeterminate": before_counts.get("indeterminate", 0) + after_counts.get("indeterminate", 0),
            "learning_failed": after_counts.get("failed", 0),
            "learning_busy": after_counts.get("busy", 0),
            # reconcile_pump_learning counts rows marked indeterminate in pass 1 as
            # indeterminate_historic in pass 2 (internal/council/learning_effects.py,
            # around lines 78-80); subtract pass-1 transitions so they are not
            # reported as both new and historic on the same call.
            "learning_indeterminate_historic": max(
                before_counts.get("indeterminate_historic", 0),
                after_counts.get("indeterminate_historic", 0) - before_counts.get("indeterminate", 0),
            ),
        }

    learning_before: Optional[Dict[str, int]] = None
    try:
        cycle_run_id = str(uuid.uuid4())
        learning_before = (
            reconcile_pump_learning(resolved_path, cycle_run_id=cycle_run_id)
            if not dry_run else None
        )
        data = load_predictions(path=resolved_path, fail_closed=True)
    except (PredictionsLedgerUnreadable, OSError) as exc:
        err: Dict[str, Any] = {"ok": False, "reason": "ledger_unreadable", "error": str(exc)}
        err.update(_learning_counts(learning_before))
        return err
    before = deepcopy(data)
    pending: List[Dict[str, Any]] = list(data.get("predictions") or [])
    resolved: List[Dict[str, Any]] = list(data.get("resolved") or [])
    now = _utcnow()

    still: List[Dict[str, Any]] = []
    graded: List[Dict[str, Any]] = []
    rejected: List[Dict[str, Any]] = []
    kept_pending = 0

    from internal.council.price_reference import _load_cache

    hydrate_summary: Dict[str, Any] = {
        "attempted": 0,
        "ready": 0,
        "fetched": 0,
        "netuids": [],
        "skipped": not hydrate,
    }
    if hydrate and not dry_run:
        hydrate_summary = hydrate_overdue_pump_lead_netuids(
            pending, now=now, only_due=only_due
        )
    elif hydrate and dry_run:
        # Dry-run: report which netuids would hydrate, without network I/O.
        would: List[Any] = []
        seen: Set[str] = set()
        for pred in pending:
            if not isinstance(pred, dict) or not is_pump_desk_claim(pred):
                continue
            ok, _ = sample_quality_ok(pred)
            if not ok:
                continue
            resolve_at = _parse_ts(pred.get("resolve_at"))
            if resolve_at is None:
                continue
            if only_due and now < resolve_at:
                continue
            key = str(pred.get("netuid"))
            if key in seen:
                continue
            seen.add(key)
            would.append(pred.get("netuid"))
        hydrate_summary = {
            "attempted": len(would),
            "ready": 0,
            "fetched": 0,
            "netuids": would,
            "dry_run": True,
        }

    cache = _load_cache(PRICE_CACHE_PATH)

    for pred in pending:
        if not isinstance(pred, dict) or not is_pump_desk_claim(pred):
            still.append(pred)
            continue
        resolve_at = _parse_ts(pred.get("resolve_at"))
        if only_due and resolve_at is not None and now < resolve_at:
            still.append(pred)
            kept_pending += 1
            continue

        result = grade_pump_lead_at_resolve_candle(pred, now=now, cache=cache)
        status = result.get("status")
        if status == "pending":
            still.append(result)
            kept_pending += 1
        elif status == "resolved":
            result["learning"] = pending_pump_learning(result)
            graded.append(result)
            resolved.append(result)
        else:
            rejected.append(result)
            resolved.append(result)

    horizon_updated = 0
    if not dry_run:
        data["resolved"] = resolved
        horizon_updated = update_pump_horizon_outcomes(
            data, now=now, cache_path=PRICE_CACHE_PATH
        )
    summary = {
        "ok": True,
        "dry_run": dry_run,
        "hydrate": hydrate_summary,
        "graded": len(graded),
        "rejected_ungradeable": len(rejected),
        "still_pending": sum(1 for p in still if isinstance(p, dict) and is_pump_desk_claim(p)),
        "hits": sum(1 for r in graded if r.get("correct") is True),
        "misses": sum(1 for r in graded if r.get("correct") is False),
        "horizon_outcomes_updated": horizon_updated,
        "reject_reasons": {},
        "graded_netuids": [r.get("netuid") for r in graded],
    }
    for r in rejected:
        reason = str(r.get("ungradeable_reason") or "unknown")
        summary["reject_reasons"][reason] = summary["reject_reasons"].get(reason, 0) + 1

    if dry_run:
        return summary

    data["predictions"] = still
    # Keep existing stats helper shape light — full stats recomputed by resolver.
    try:
        from internal.council.resolver import _compute_stats

        data["stats"] = _compute_stats(data)
    except Exception:
        pass
    from internal.council.resolver import _compute_stats

    persisted = merge_ledger_changes(
        before, data, path=resolved_path, caller="pump_lead_recover", trigger="recover",
        stats_fn=_compute_stats,
    )
    if persisted.outcome is not PersistOutcome.APPLIED:
        return {
            "ok": False,
            "reason": "persist_refused",
            "persist_outcome": persisted.outcome.value,
            "persist_reason": persisted.reason.value if persisted.reason is not None else None,
            **_learning_counts(learning_before),
        }
    committed = set(persisted.committed_keys)
    committed_grades = [row for row in graded if _row_key(row) in committed]
    summary["graded"] = len(committed_grades)
    summary["graded_netuids"] = [row.get("netuid") for row in committed_grades]
    summary["hits"] = sum(row.get("correct") is True for row in committed_grades)
    summary["misses"] = sum(row.get("correct") is False for row in committed_grades)
    if persisted.conflicts:
        summary["ok"] = False
        summary["reason"] = "ledger_conflicts"
        summary["conflicts"] = list(persisted.conflicts)
    try:
        learning_after = reconcile_pump_learning(
            resolved_path, cycle_run_id=cycle_run_id, recovered=False
        )
    except (PredictionsLedgerUnreadable, OSError) as exc:
        return {
            **summary,
            **_learning_counts(learning_before),
            "ok": False,
            "reason": "learning_reconcile_failed",
            "error": str(exc),
        }
    summary.update(_learning_counts(learning_before, learning_after))
    if summary["learning_indeterminate"] or summary["learning_failed"] or summary["learning_busy"]:
        summary["ok"] = False
        summary.setdefault("reason", "learning_incomplete")
    logger.info(
        "pump_lead recover graded=%s rejected=%s hits=%s misses=%s",
        summary["graded"],
        summary["rejected_ungradeable"],
        summary["hits"],
        summary["misses"],
    )
    return summary
