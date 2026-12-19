"""Pure grading helpers for the council ledger (no I/O imports)."""

from __future__ import annotations

import math
import statistics
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from internal.council_ledger.types import ExpertIC, GradeStatus, OutcomeGrade

_DERIVED_CACHE_SOURCES = frozenset(
    {
        "taomarketcap_derived",
        "blockmachine_derived",
    }
)

_UNGRADEABLE_OUTCOMES = frozenset({"duplicate", "expired", "ungradeable"})
_ROW_KIND_EXCLUDED = frozenset({"hold_shadow", "pump_desk", "retracted_long"})
_PUMP_SOURCES = frozenset({"pump_lead", "pump_combined_exp"})
# internal/council/grading.py PRICE_UNIT_RATIO_CEILING and phantom VWAP window
_PRICE_UNIT_RATIO_CEILING = 20.0
_PHANTOM_VWAP_START = datetime(2026, 8, 7, tzinfo=timezone.utc)
_PHANTOM_VWAP_END = datetime(2026, 8, 18, tzinfo=timezone.utc)


def _parse_ts(value: str) -> datetime:
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def is_derived_cache_source(source: Any) -> bool:
    return str(source or "").lower() in _DERIVED_CACHE_SOURCES


def select_exit_candle(
    candles: Sequence[Mapping[str, Any]],
    resolve_at: str,
) -> Tuple[Optional[Mapping[str, Any]], Optional[str]]:
    """First candle in [resolve_at, resolve_at + 60m]; none earlier counts."""
    target = _parse_ts(resolve_at)
    window_end = target + timedelta(minutes=60)
    best: Optional[Mapping[str, Any]] = None
    best_ts: Optional[datetime] = None
    for candle in candles:
        ts_raw = candle.get("ts") or candle.get("price_at")
        if not ts_raw:
            continue
        ts = _parse_ts(str(ts_raw))
        if ts < target:
            continue
        if ts > window_end:
            continue
        if best_ts is None or ts < best_ts:
            best = candle
            best_ts = ts
    if best is None:
        return None, "no_exit_in_window"
    source = best.get("source") or best.get("cache_source")
    if is_derived_cache_source(source):
        return None, "derived_candle_source"
    return best, None


def validate_entry_price(
    price_at: str,
    as_of: str,
) -> Tuple[bool, Optional[float], Optional[str]]:
    """Entry must be stamped at or before the build as_of."""
    at = _parse_ts(price_at)
    build = _parse_ts(as_of)
    if at > build:
        lag = (at - build).total_seconds()
        return False, lag, "entry_after_as_of"
    lag = (build - at).total_seconds()
    return True, lag, None


def _median(values: List[float]) -> Optional[float]:
    if not values:
        return None
    return float(statistics.median(values))


def _finite_or_none(raw: Any) -> Optional[float]:
    if raw is None:
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val):
        return None
    return val


def universe_median_bounds_pure(
    build_rows: Sequence[Mapping[str, Any]],
    returns_by_netuid: Mapping[int, Optional[float]],
) -> Tuple[Optional[float], Optional[float]]:
    """Tradable rows only; missing exits at -100% and max observed (D4)."""
    tradable = [int(r["netuid"]) for r in build_rows if r.get("is_tradable")]
    if not tradable:
        return None, None
    observed_vals: List[float] = []
    for netuid in tradable:
        fin = _finite_or_none(returns_by_netuid.get(netuid))
        if fin is not None:
            observed_vals.append(fin)
    max_obs = max(observed_vals) if observed_vals else 0.0
    low_vals: List[float] = []
    high_vals: List[float] = []
    for netuid in tradable:
        fin = _finite_or_none(returns_by_netuid.get(netuid))
        if fin is None:
            low_vals.append(-100.0)
            high_vals.append(max_obs)
        else:
            low_vals.append(fin)
            high_vals.append(fin)
    return _median(low_vals), _median(high_vals)


def _grade_vs_bounds(
    pick_return: Optional[float],
    med_low: Optional[float],
    med_high: Optional[float],
) -> GradeStatus:
    if pick_return is None:
        return "ungradeable"
    if not math.isfinite(float(pick_return)):
        return "ungradeable"
    if med_low is None or med_high is None:
        return "ungradeable"
    if pick_return > med_high:
        return "hit"
    if pick_return <= med_low:
        return "miss"
    return "undetermined"


def grade_outcome_pure(
    *,
    pick_return: Optional[float],
    build_rows: Sequence[Mapping[str, Any]],
    returns_by_netuid: Mapping[int, Optional[float]],
    coverage_threshold: float = 0.8,
) -> OutcomeGrade:
    tradable = [int(r["netuid"]) for r in build_rows if r.get("is_tradable")]
    priced = sum(1 for n in tradable if _finite_or_none(returns_by_netuid.get(n)) is not None)
    coverage = (priced / len(tradable)) if tradable else 0.0
    med_low, med_high = universe_median_bounds_pure(build_rows, returns_by_netuid)
    if coverage < coverage_threshold:
        return OutcomeGrade(
            grade_status="ungradeable",
            return_pct=pick_return,
            universe_median_low=med_low,
            universe_median_high=med_high,
            excess_return_low=None,
            excess_return_high=None,
            ungradeable_reason="below_coverage_threshold",
        )
    status = _grade_vs_bounds(pick_return, med_low, med_high)
    ex_low = (
        (pick_return - med_low) if pick_return is not None and med_low is not None else None
    )
    ex_high = (
        (pick_return - med_high) if pick_return is not None and med_high is not None else None
    )
    return OutcomeGrade(
        grade_status=status,
        return_pct=pick_return,
        universe_median_low=med_low,
        universe_median_high=med_high,
        excess_return_low=ex_low,
        excess_return_high=ex_high,
    )


def _is_primary(row: Mapping[str, Any]) -> bool:
    return not bool(row.get("shadow") or row.get("counterfactual"))


def _parse_row_timestamp(raw: Any) -> Optional[datetime]:
    if not raw:
        return None
    try:
        text = str(raw).replace("Z", "+00:00")
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def _is_price_unit_mismatch(reference_price: Any, resolved_price: Any) -> bool:
    try:
        reference = float(reference_price)
        resolved = float(resolved_price)
    except (TypeError, ValueError):
        return False
    if reference <= 0 or resolved <= 0:
        return False
    ratio = max(reference, resolved) / min(reference, resolved)
    return ratio >= _PRICE_UNIT_RATIO_CEILING


def _is_phantom_vwap_quarantine(row: Mapping[str, Any]) -> bool:
    if str(row.get("price_source") or "").lower() != "vwap":
        return False
    created = _parse_row_timestamp(row.get("created_at") or row.get("resolved_at"))
    if created is None:
        return False
    return _PHANTOM_VWAP_START <= created < _PHANTOM_VWAP_END


def _excluded_from_learning_eval(row: Mapping[str, Any]) -> bool:
    if _is_phantom_vwap_quarantine(row):
        return True
    if row.get("retirement_reason") == "price_unit_mismatch":
        return True
    return _is_price_unit_mismatch(row.get("reference_price"), row.get("resolved_price"))


def _clean_stats_pool_row(row: Mapping[str, Any]) -> bool:
    if not _is_primary(row):
        return False
    if row.get("row_kind") in _ROW_KIND_EXCLUDED:
        return False
    if str(row.get("pick_source") or "").lower() in _PUMP_SOURCES:
        return False
    if _excluded_from_learning_eval(row):
        return False
    return True


def _legacy_grade_eligible(row: Mapping[str, Any]) -> bool:
    if not isinstance(row, dict):
        return False
    row_kind = row.get("row_kind")
    if row_kind in _ROW_KIND_EXCLUDED:
        return False
    if str(row.get("pick_source") or "").lower() in _PUMP_SOURCES:
        return False
    if row.get("outcome") in _UNGRADEABLE_OUTCOMES:
        return False
    if row.get("correct") is None:
        return False
    if row.get("shadow") or row.get("counterfactual"):
        return False
    if row.get("retirement_reason") == "price_unit_mismatch":
        return False
    if _excluded_from_learning_eval(row):
        return False
    return True


def compute_clean_stats(data: Dict[str, Any]) -> Dict[str, Any]:
    preds: List[Dict[str, Any]] = list(data.get("predictions") or [])
    resolved: List[Dict[str, Any]] = list(data.get("resolved") or [])

    primary_resolved = [r for r in resolved if _is_primary(r)]
    primary_pending = [p for p in preds if _is_primary(p)]
    correct = sum(1 for r in primary_resolved if r.get("correct") is True)
    wrong = sum(1 for r in primary_resolved if r.get("correct") is False)
    total = len(primary_pending) + len(primary_resolved)
    accuracy = round(correct / (correct + wrong), 3) if correct + wrong > 0 else 0.0

    gradable = [r for r in resolved if _legacy_grade_eligible(r)]
    clean_correct = sum(1 for r in gradable if r.get("correct") is True)
    clean_wrong = sum(1 for r in gradable if r.get("correct") is False)
    council_pending = sum(1 for p in preds if _clean_stats_pool_row(p))
    clean_resolved_pool = sum(
        1
        for r in resolved
        if _clean_stats_pool_row(r)
        and (_legacy_grade_eligible(r) or r.get("outcome") == "expired")
    )
    clean_total = clean_resolved_pool + council_pending
    clean_pending = council_pending
    clean_accuracy = (
        round(clean_correct / (clean_correct + clean_wrong), 3)
        if clean_correct + clean_wrong > 0
        else 0.0
    )
    ungradeable_pick_days = sum(
        1
        for r in resolved
        if r.get("outcome") == "ungradeable" and _clean_stats_pool_row(r)
    )

    return {
        "correct": correct,
        "wrong": wrong,
        "pending": len(primary_pending),
        "total": total,
        "accuracy": accuracy,
        "clean_correct": clean_correct,
        "clean_wrong": clean_wrong,
        "clean_pending": clean_pending,
        "clean_total": clean_total,
        "clean_accuracy": clean_accuracy,
        "ungradeable_pick_days": ungradeable_pick_days,
    }


def _rankdata(values: Sequence[float]) -> List[float]:
    indexed = sorted(enumerate(values), key=lambda x: x[1])
    ranks = [0.0] * len(values)
    i = 0
    while i < len(indexed):
        j = i
        while j + 1 < len(indexed) and indexed[j + 1][1] == indexed[i][1]:
            j += 1
        avg_rank = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            ranks[indexed[k][0]] = avg_rank
        i = j + 1
    return ranks


def _spearman(x: Sequence[float], y: Sequence[float]) -> float:
    if len(x) < 2 or len(y) < 2 or len(x) != len(y):
        return 0.0
    rx = _rankdata(x)
    ry = _rankdata(y)
    mx = statistics.mean(rx)
    my = statistics.mean(ry)
    num = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    den_x = math.sqrt(sum((a - mx) ** 2 for a in rx))
    den_y = math.sqrt(sum((b - my) ** 2 for b in ry))
    if den_x == 0 or den_y == 0:
        return 0.0
    return num / (den_x * den_y)


def compute_expert_rank_ic(
    rows: Iterable[Mapping[str, Any]],
    *,
    expert_field: str,
    score_field: str = "expert_score",
    excess_field: str = "excess_return",
) -> ExpertIC:
    xs: List[float] = []
    ys: List[float] = []
    expert = ""
    for row in rows:
        expert = str(row.get(expert_field) or expert or "")
        if row.get(excess_field) is None or row.get(score_field) is None:
            continue
        x = float(row[score_field])
        y = float(row[excess_field])
        if not math.isfinite(x) or not math.isfinite(y):
            continue
        xs.append(x)
        ys.append(y)
    ic = round(_spearman(xs, ys), 4)
    return ExpertIC(expert=expert, ic=ic, n=len(xs))
