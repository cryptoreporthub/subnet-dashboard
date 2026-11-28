"""Offline verification of committed snapshot ``input_digest`` (#1639 Design A)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

from internal.council.scorer_identity import compute_input_digest, current_scorer_digest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_SOUL = "data_seeds/soul_map.json"


def _resolve_soul_path(soul_path: str) -> str:
    p = Path(soul_path)
    if not p.is_absolute():
        p = _REPO_ROOT / soul_path
    return str(p)


def canonical_tradable_rows(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Rows exactly as hashed into ``input_digest`` (sorted by netuid)."""
    ordered = sorted(rows, key=lambda row: int(row["netuid"]))
    return [dict(row) for row in ordered]


def market_data_from_tradable_rows(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    changes: List[float] = []
    gainers = 0
    losers = 0
    for row in rows:
        raw = row.get("price_change_24h", 0)
        try:
            chg = float(raw if raw is not None else 0)
        except (TypeError, ValueError):
            continue
        changes.append(chg)
        if chg > 0:
            gainers += 1
        elif chg < 0:
            losers += 1
    avg = sum(changes) / len(changes) if changes else 0.0
    return {"avg_change_24h": avg, "gainers": gainers, "losers": losers}


def scoring_weights_for_rows(
    rows: List[Dict[str, Any]],
    *,
    soul_path: str = _DEFAULT_SOUL,
) -> Dict[str, Any]:
    from internal.council.weights import effective_weights

    return effective_weights(market_data_from_tradable_rows(rows), path=_resolve_soul_path(soul_path))


def expected_input_digest(
    snap: Dict[str, Any],
    *,
    soul_path: str = _DEFAULT_SOUL,
) -> Optional[str]:
    provenance = snap.get("provenance")
    if not isinstance(provenance, dict):
        return None
    rows = provenance.get("tradable_rows_canon")
    if not isinstance(rows, list) or not rows:
        return None
    generation = provenance.get("membership_generation")
    if not isinstance(generation, str) or not generation:
        return None
    scorer_digest = snap.get("scorer_digest")
    if not isinstance(scorer_digest, str):
        return None
    stamped_weights = provenance.get("scoring_weights_canon")
    if isinstance(stamped_weights, dict):
        weights = stamped_weights
    else:
        weights = scoring_weights_for_rows(rows, soul_path=soul_path)
    return compute_input_digest(generation, scorer_digest, rows, weights)


def provenance_values_match(snap: Dict[str, Any], *, soul_path: str = _DEFAULT_SOUL) -> bool:
    """When ``tradable_rows_canon`` is present, ``input_digest`` must match recomputation."""
    provenance = snap.get("provenance")
    if not isinstance(provenance, dict):
        return True
    if not provenance.get("tradable_rows_canon"):
        return True
    try:
        expected = expected_input_digest(snap, soul_path=soul_path)
    except Exception:
        return False
    if expected is None:
        return False
    stamped = provenance.get("input_digest")
    return isinstance(stamped, str) and stamped == expected


def scorer_identity_values_match(snap: Dict[str, Any], *, soul_path: str = _DEFAULT_SOUL) -> bool:
    """Label + value binding: current scorer digest and honest ``input_digest`` when canon present."""
    if snap.get("scorer_digest") != current_scorer_digest():
        return False
    return provenance_values_match(snap, soul_path=soul_path)