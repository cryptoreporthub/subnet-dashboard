"""
Regime-aware scenario memory for the Council engine.

Scenarios are tagged as ``bull``, ``bear`` or ``volatile`` and persisted to
``data/scenario_memory.json`` across sessions. The memory is intentionally
lightweight so it can be read/written on every Council cycle without adding
latency to the main dashboard.
"""

from __future__ import annotations

import fcntl
import functools
import json
import logging
import os
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple, TypeVar

from internal.council.weights import detect_regime

SCENARIO_MEMORY_PATH = os.path.join("data", "scenario_memory.json")

# Canonical scenario buckets.
REGIMES = {"bull", "bear", "volatile", "neutral"}

_F = TypeVar("_F", bound=Callable[..., Any])

_LOCK_TIMEOUT_SECONDS = 5.0
logger = logging.getLogger(__name__)
_REFUSED_GRADES = 0


def refused_grades() -> int:
    return _REFUSED_GRADES


def reset_refused_grades() -> None:
    global _REFUSED_GRADES
    _REFUSED_GRADES = 0


def _row_pid(row: Dict[str, Any]) -> str:
    return str((row.get("metadata") or {}).get("prediction_id") or "")


def can_grade(
    rows: List[Dict[str, Any]],
    row: Dict[str, Any],
    incoming_pid: Optional[str],
    *,
    record: bool = True,
) -> bool:
    """One ownership rule for both overwrite sites."""
    global _REFUSED_GRADES
    incoming = str(incoming_pid) if incoming_pid not in (None, "") else ""
    stored = _row_pid(row)
    graded = row.get("outcome") is not None
    reason = None
    ok = True
    if incoming and stored and incoming == stored:
        ok = True
    elif incoming and any(
        other.get("id") != row.get("id") and _row_pid(other) == incoming for other in rows
    ):
        ok, reason = False, "pid_claimed_other_row"
    elif graded:
        ok, reason = False, "graded_without_matching_pid"
    elif stored and incoming and stored != incoming:
        ok, reason = False, "pending_pid_mismatch"
    elif not incoming:
        ok = (not stored) and not graded
        if not ok:
            reason = "missing_pid"
    if not ok and record:
        _REFUSED_GRADES += 1
        logger.warning(
            "refused grade row=%s incoming_pid=%s reason=%s",
            row.get("id"),
            incoming or None,
            reason,
        )
    return ok


def _load(path: Optional[str] = None) -> Dict[str, Any]:
    path = path or SCENARIO_MEMORY_PATH
    try:
        with open(path, "r") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {"scenarios": [], "regimes": {r: [] for r in REGIMES}, "meta": {}}


def _save(data: Dict[str, Any], path: Optional[str] = None) -> None:
    path = path or SCENARIO_MEMORY_PATH
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    data.setdefault("meta", {})
    data["meta"]["last_updated"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def _exclusive_writer(fn: _F) -> _F:
    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        path = SCENARIO_MEMORY_PATH
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path + ".lock", "a+") as lock_file:
            deadline = time.monotonic() + _LOCK_TIMEOUT_SECONDS
            while True:
                try:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            f"Timed out after {_LOCK_TIMEOUT_SECONDS}s waiting for {path}.lock"
                        )
                    time.sleep(0.01)
            try:
                return fn(*args, **kwargs)
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    return wrapper  # type: ignore[return-value]


def _normalize_regime(regime: Optional[str]) -> str:
    if not regime:
        return "neutral"
    r = regime.lower().strip()
    if r in {"bull", "bullish", "risk_on"}:
        return "bull"
    if r in {"bear", "bearish", "risk_off"}:
        return "bear"
    if r in {"volatile", "high_volatility", "choppy"}:
        return "volatile"
    return "neutral"


def classify_regime(features: Optional[Dict[str, Any]]) -> str:
    """Classify a feature set into a canonical scenario regime.

    Reuses ``weights.detect_regime`` when possible, then maps its macro
    vocabulary onto the bull/bear/volatile/neutral scenario buckets.
    """
    features = features or {}

    # Try the macro regime detector first.
    try:
        macro = detect_regime(features)
        mapped = _normalize_regime(macro)
        if mapped != "neutral":
            return mapped
    except Exception:
        pass

    avg_change = float(features.get("avg_change_24h", features.get("price_change_24h", 0)) or 0)
    volatility = float(features.get("volatility", features.get("price_volatility", 0)) or 0)
    breadth = str(features.get("breadth", "neutral")).lower()

    if volatility >= 8 or abs(avg_change) >= 8 or breadth == "volatile":
        return "volatile"
    if avg_change > 3 or breadth == "bullish":
        return "bull"
    if avg_change < -3 or breadth == "bearish":
        return "bear"
    return "neutral"


def _find_scenario_by_prediction_id(
    scenarios: List[Dict[str, Any]], prediction_id: str
) -> Optional[Dict[str, Any]]:
    if not prediction_id:
        return None
    for sc in reversed(scenarios or []):
        if (sc.get("metadata") or {}).get("prediction_id") == prediction_id:
            return sc
    return None


@_exclusive_writer
def add_scenario(
    name: str,
    features: Dict[str, Any],
    outcome: Optional[str] = None,
    regime: Optional[str] = None,
    metadata: Optional[Dict[str, Any]] = None,
    *,
    prediction_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Store a scenario in the regime-aware memory."""
    data = _load()
    if regime is None:
        regime = classify_regime(features)
    else:
        regime = _normalize_regime(regime)

    meta = dict(metadata or {})
    if prediction_id:
        meta["prediction_id"] = prediction_id
    existing = _find_scenario_by_prediction_id(data.get("scenarios", []), str(prediction_id or ""))
    if existing is not None:
        if outcome is not None:
            graded = _grade_loaded(data, existing, outcome, meta)
            return graded or existing
        return existing
    # Id-less, outcome-less pending collapse only. A passed outcome always
    # mints a new row so it cannot heuristic-grade someone else's pending.
    if name and not prediction_id and outcome is None:
        for sc in reversed(data.get("scenarios", []) or []):
            if (
                sc.get("name") == name
                and _normalize_regime(sc.get("regime")) == regime
                and sc.get("outcome") is None
                and not (sc.get("metadata") or {}).get("prediction_id")
            ):
                return sc

    scenario: Dict[str, Any] = {
        "id": f"sc_{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S%f')}",
        "name": name,
        "regime": regime,
        "features": features,
        "outcome": outcome,
        "created_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    if meta:
        scenario["metadata"] = meta

    data["scenarios"].append(scenario)
    data["regimes"].setdefault(regime, []).append(scenario["id"])
    _save(data)
    return scenario


@_exclusive_writer
def update_outcome(
    scenario_id: str,
    outcome: str,
    metadata: Optional[Dict[str, Any]] = None,
    fill_only: bool = False,
) -> Optional[Dict[str, Any]]:
    """Write an actual outcome back to an existing scenario memory record.

    The resolver creates a scenario when a prediction is made (outcome left
    ``None`` / pending); once the prediction resolves, this method stamps the
    real outcome onto that record so the learning loop grades the *same*
    scenario rather than minting a duplicate. Returns the updated scenario,
    or ``None`` if no record matched ``scenario_id``.
    """
    if not scenario_id:
        return None
    data = _load()
    for scenario in data.get("scenarios", []):
        if scenario.get("id") == scenario_id:
            return _grade_loaded(data, scenario, outcome, metadata)
    return None


def _grade_loaded(
    data: Dict[str, Any],
    scenario: Dict[str, Any],
    outcome: str,
    metadata: Optional[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    incoming = (metadata or {}).get("prediction_id")
    if not can_grade(data.get("scenarios", []) or [], scenario, incoming):
        return None
    stamp_outcome(scenario, outcome, metadata)
    _save(data)
    return scenario


def stamp_outcome(
    scenario: Dict[str, Any],
    outcome: str,
    metadata: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    scenario["outcome"] = outcome
    scenario["resolved_at"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    merge_metadata(scenario, metadata)
    return scenario


def merge_metadata(scenario: Dict[str, Any], metadata: Optional[Dict[str, Any]]) -> bool:
    existing = scenario.get("metadata") or {}
    if not metadata or all(existing.get(k) == v for k, v in metadata.items()):
        return False
    scenario["metadata"] = {**existing, **metadata}
    return True


def list_scenarios() -> List[Dict[str, Any]]:
    return _load().get("scenarios", [])


def _normalize_stamp(
    stamp: Tuple[Any, ...],
) -> Tuple[str, str, Dict[str, Any], str]:
    if len(stamp) >= 4:
        scenario_id, outcome, metadata, match = stamp[0], stamp[1], stamp[2], stamp[3]
    else:
        scenario_id, outcome, metadata = stamp[0], stamp[1], stamp[2]
        match = "exact"
    return str(scenario_id), str(outcome), dict(metadata or {}), str(match or "exact")


def _merge_stamp_metadata(scenario: Dict[str, Any], metadata: Dict[str, Any]) -> Dict[str, Any]:
    meta = dict(metadata)
    if scenario.get("outcome") is not None:
        meta.pop("backfilled", None)
    return meta


def apply_stamps(stamps: List[Tuple[Any, ...]]) -> int:
    if not stamps:
        return 0
    return _apply_stamps(stamps)


@_exclusive_writer
def _apply_stamps(stamps: List[Tuple[Any, ...]]) -> int:
    data = _load()
    by_id: Dict[Any, Dict[str, Any]] = {}
    for scenario in data.get("scenarios", []):
        by_id.setdefault(scenario.get("id"), scenario)
    changed = 0
    latest: Dict[Any, Tuple[str, Dict[str, Any], str]] = {}
    for raw in stamps:
        scenario_id, outcome, metadata, match = _normalize_stamp(raw)
        prev = latest.get(scenario_id)
        if prev is not None and prev[2] == "exact" and match != "exact":
            continue
        if prev is not None and prev[2] == "exact" and match == "exact":
            prev_pid = (prev[1] or {}).get("prediction_id")
            new_pid = metadata.get("prediction_id")
            if prev_pid and new_pid and prev_pid != new_pid:
                continue
        merged_meta = {**(prev[1] if prev else {}), **metadata}
        latest[scenario_id] = (outcome, merged_meta, match)
    for scenario_id, (outcome, metadata, match) in latest.items():
        scenario = by_id.get(scenario_id)
        if scenario is None:
            continue
        if not can_grade(
            data.get("scenarios", []) or [], scenario, metadata.get("prediction_id")
        ):
            continue
        meta = _merge_stamp_metadata(scenario, metadata)
        meta["match"] = match
        if scenario.get("outcome") != outcome:
            stamp_outcome(scenario, outcome, meta)
            changed += 1
        elif merge_metadata(scenario, meta):
            changed += 1
    if changed:
        _save(data)
    return changed


def record_outcome(
    name: str,
    outcome: str,
    features: Optional[Dict[str, Any]] = None,
    regime: Optional[str] = None,
    metadata: Optional[Dict[str, Any]] = None,
    scenario_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Record a resolved outcome, wiring it back to an existing record when possible.

    If ``scenario_id`` is supplied (or a recent pending scenario for the same
    ``name`` + ``regime`` exists), the outcome is stamped onto that record via
    :func:`update_outcome` so the learning loop grades the original scenario in
    place. Otherwise a new scenario is created carrying the outcome — preserving
    the previous behavior as a fallback.
    """
    features = features or {}
    if regime is None:
        regime = classify_regime(features)
    else:
        regime = _normalize_regime(regime)

    # Prefer the explicitly-linked scenario id (set on the prediction at
    # creation time) so the outcome lands on the exact originating record.
    exact_meta = dict(metadata or {})
    exact_meta.setdefault("match", "exact")
    data = _load()
    prediction_id = (metadata or {}).get("prediction_id")
    sid_given = bool(scenario_id)
    if scenario_id:
        updated = update_outcome(scenario_id, outcome, exact_meta)
        if updated is not None:
            return updated

    if prediction_id:
        existing = _find_scenario_by_prediction_id(data.get("scenarios", []), str(prediction_id))
        if existing is not None:
            updated = update_outcome(str(existing["id"]), outcome, exact_meta)
            if updated is not None:
                return updated

    if not sid_given:
        heuristic_meta = dict(metadata or {})
        heuristic_meta["match"] = "heuristic"
        candidates = [
            s for s in data.get("scenarios", [])
            if s.get("name") == name
            and _normalize_regime(s.get("regime")) == regime
            and s.get("outcome") is None
        ]
        if candidates:
            latest = candidates[-1]
            if not (latest.get("metadata") or {}).get("prediction_id"):
                updated = update_outcome(latest["id"], outcome, heuristic_meta)
                if updated is not None:
                    return updated

    return add_scenario(
        name=name,
        features=features,
        outcome=outcome,
        regime=regime,
        metadata=metadata,
        prediction_id=str(prediction_id) if prediction_id else None,
    )


def get_scenarios(regime: Optional[str] = None, limit: Optional[int] = None) -> List[Dict[str, Any]]:
    """Return stored scenarios, optionally filtered by regime."""
    data = _load()
    scenarios = data.get("scenarios", [])
    if regime is not None:
        regime = _normalize_regime(regime)
        scenarios = [s for s in scenarios if s.get("regime") == regime]
    if limit:
        scenarios = scenarios[-limit:]
    return scenarios


def get_regime_stats() -> Dict[str, Any]:
    """Return counts and outcome accuracy per regime bucket."""
    data = _load()
    scenarios = data.get("scenarios", [])
    stats: Dict[str, Any] = {
        "total": len(scenarios),
        "by_regime": {r: 0 for r in REGIMES},
        "accuracy": {},
    }

    outcomes_by_regime: Dict[str, List[bool]] = {r: [] for r in REGIMES}
    for s in scenarios:
        regime = _normalize_regime(s.get("regime"))
        stats["by_regime"][regime] = stats["by_regime"].get(regime, 0) + 1

        outcome = s.get("outcome")
        if outcome in {"hit", "correct", "win"}:
            outcomes_by_regime[regime].append(True)
        elif outcome in {"miss", "wrong", "loss"}:
            outcomes_by_regime[regime].append(False)

    for regime, outcomes in outcomes_by_regime.items():
        if outcomes:
            accuracy = sum(outcomes) / len(outcomes)
            stats["accuracy"][regime] = round(accuracy, 3)

    return stats


def get_memory_snapshot() -> Dict[str, Any]:
    """Return the full in-memory snapshot for API consumers."""
    data = _load()
    return {
        "scenarios": data.get("scenarios", []),
        "regimes": data.get("regimes", {r: [] for r in REGIMES}),
        "stats": get_regime_stats(),
        "meta": data.get("meta", {}),
    }
