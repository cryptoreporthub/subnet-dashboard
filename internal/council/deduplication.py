"""Collapse near-duplicate pending predictions (Phase J2)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from internal.learning.predictions_store import _day_pick_date


DEDUPE_WINDOW_SECONDS = 5 * 60


def _parse_dt(raw: Any) -> datetime:
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return datetime.min.replace(tzinfo=timezone.utc)


def _dedupe_key(pred: Dict[str, Any]) -> Tuple[Any, float, int]:
    """Bucket created_at to 5-minute window for dedupe."""
    created = _parse_dt(pred.get("created_at"))
    bucket = int(created.timestamp()) // DEDUPE_WINDOW_SECONDS
    netuid = pred.get("netuid")
    predicted_pct = round(float(pred.get("predicted_pct", 0) or 0), 4)
    return netuid, predicted_pct, bucket


def _mark_duplicate(pred: Dict[str, Any]) -> Dict[str, Any]:
    row = dict(pred)
    row["outcome"] = "duplicate"
    row["status"] = "duplicate"
    row["correct"] = None
    return row


def dedupe_predictions(
    predictions: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Keep first prediction per (netuid, predicted_pct, 5min bucket).

    Returns ``(kept, duplicates)`` so callers can move duplicates to resolved.
    """
    seen: set[Tuple[Any, float, int]] = set()
    seen_day: set[Tuple[Any, bool, Optional[str]]] = set()
    kept: List[Dict[str, Any]] = []
    duplicates: List[Dict[str, Any]] = []
    for pred in predictions:
        if not isinstance(pred, dict):
            continue
        if str(pred.get("horizon_type") or "hour") == "day":
            # Day rows are keyed by (netuid, shadow, pick date), matching the
            # write path's uniqueness (LEDGER-0 / D15). A second pending day row
            # for the same subnet + shadow + pick date is a true duplicate;
            # distinct dates or shadow-ness both survive — a same-day HOLD shadow
            # and a published LONG are different keys and must NOT collapse.
            dkey = (pred.get("netuid"), bool(pred.get("shadow") or pred.get("counterfactual")), _day_pick_date(pred))
            if dkey in seen_day:
                duplicates.append(_mark_duplicate(pred))
                continue
            seen_day.add(dkey)
            kept.append(pred)
            continue
        key = _dedupe_key(pred)
        if key in seen:
            duplicates.append(_mark_duplicate(pred))
            continue
        seen.add(key)
        kept.append(pred)
    return kept, duplicates


def mark_duplicates_in_resolved(resolved: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """When rebuilding stats, tag duplicate rows without deleting history."""
    seen: set[Tuple[Any, float, int]] = set()
    seen_day: set[Tuple[Any, bool, Optional[str]]] = set()
    out: List[Dict[str, Any]] = []
    for pred in resolved:
        if not isinstance(pred, dict):
            continue
        row = dict(pred)
        # B1 on #1748: resolver.py:2296-2297 appends T=0 duplicates (outcome/
        # status "duplicate") to resolved BEFORE the real graded day row
        # resolves 24h later. Never re-key an already-marked duplicate, or the
        # real row on the same (netuid, shadow, pick_date) gets erased to
        # duplicate/correct=None and its grade is silently dropped downstream
        # (calibration/pipeline.py:138).
        if str(row.get("outcome")) == "duplicate" or str(row.get("status")) == "duplicate":
            out.append(row)
            continue
        # A retracted row is not a call: it keeps its marks and claims no key.
        if row.get("shadow_reason") == "retracted":
            out.append(row)
            continue
        if str(pred.get("horizon_type") or "hour") == "day":
            # Day rows are keyed by (netuid, shadow, pick date); two rows on the
            # SAME pick date and SAME shadow-ness are duplicates, distinct
            # shadow-ness is not (a HOLD shadow and a published LONG coexist).
            dkey = (pred.get("netuid"), bool(pred.get("shadow") or pred.get("counterfactual")), _day_pick_date(pred))
            if dkey in seen_day:
                row = _mark_duplicate(row)
            else:
                seen_day.add(dkey)
            out.append(row)
            continue
        key = _dedupe_key(pred)
        if key in seen:
            row = _mark_duplicate(row)
        else:
            seen.add(key)
        out.append(row)
    return out
