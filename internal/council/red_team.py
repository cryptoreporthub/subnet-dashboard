"""
RedTeam audit layer for the Council daily pick.

Flags low liquidity, extreme volatility, unstable rank vs raw score, and
missing critical fields before a daily pick is promoted to the API.

Multipliers are calibrated against graded predictions (2026-07-26): volume and
emission-rank flags did not predict worse hit rates in the n≈60 sample, so they
are notes with tiny haircuts. Stacked cuts are capped (RED_TEAM_MAX_HAIRCUT).
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional

from internal.subnets.tradable import is_tradable_subnet, subnet_netuid, subnet_volume


def _max_haircut_fraction(frozen: Optional[float] = None) -> float:
    """Max confidence reduction from stacked audit multipliers (default 12%)."""
    if frozen is not None:
        return float(frozen)
    raw = os.environ.get("RED_TEAM_MAX_HAIRCUT", "0.12").strip()
    try:
        val = float(raw)
    except ValueError:
        val = 0.12
    return max(0.05, min(0.35, val))


def _apply_multiplier(
    multiplier: float, factor: float, *, max_haircut: Optional[float] = None
) -> float:
    """Soft haircut limited by the floor; never lifts a multiplier already below it."""
    floor = 1.0 - _max_haircut_fraction(max_haircut)
    return min(multiplier, max(floor, multiplier * factor))


def audit_daily_pick(
    candidate: Dict[str, Any],
    all_subnets: Optional[List[Dict[str, Any]]] = None,
    *,
    max_haircut_fraction: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Audit a candidate daily pick and return an approval verdict.

    Args:
        candidate: The selected subnet dict (or enriched pick payload).
        all_subnets: Full universe for rank-stability cross-checks.

    Returns:
        dict with approved (bool), concerns (list), adjusted_confidence (float).
    """
    candidate = candidate or {}
    all_subnets = all_subnets or []
    concerns: List[str] = []
    confidence_multiplier = 1.0

    # Root (netuid 0) is TAO staking infrastructure — never a tradable pick.
    if not is_tradable_subnet(candidate):
        n = subnet_netuid(candidate)
        label = "Root" if n == 0 else "missing/invalid netuid"
        concerns.append(f"Not a tradable subnet: {label}")
        confidence_multiplier = 0.0

    # Missing critical fields
    critical_fields = ("netuid", "name", "price", "volume")
    for field in critical_fields:
        value = candidate.get(field)
        if field == "volume" and (value is None or value == ""):
            # Chain merges expose buy/sell volume instead of unified volume.
            if subnet_volume(candidate) > 0:
                continue
        if value is None or value == "":
            concerns.append(f"Missing critical field: {field}")
            confidence_multiplier *= 0.5

    # Liquidity — alpha turnover is typically $0.5k–$50k/day.
    # Graded sample: volume<$500 hit ≈ base rate; do not crush thin names.
    volume = subnet_volume(candidate)
    if volume < 100:
        concerns.append(f"Very thin volume: ${volume:,.0f} < $100")
        confidence_multiplier = _apply_multiplier(
            confidence_multiplier, 0.97, max_haircut=max_haircut_fraction)
    elif volume < 500:
        concerns.append(f"Low liquidity: volume ${volume:,.0f} < $500")
        confidence_multiplier = _apply_multiplier(
            confidence_multiplier, 0.98, max_haircut=max_haircut_fraction)
    elif volume < 5_000:
        concerns.append(f"Thin volume: ${volume:,.0f} < $5k")
        confidence_multiplier = _apply_multiplier(
            confidence_multiplier, 0.99, max_haircut=max_haircut_fraction)

    # Volatility — momentum can be the edge; haircuts are mild notes.
    chg24 = float(candidate.get("price_change_24h", 0) or 0)
    chg7 = float(candidate.get("price_change_7d", 0) or 0)
    if abs(chg24) > 20:
        concerns.append(f"Extreme 24h volatility: {chg24:+.1f}%")
        confidence_multiplier = _apply_multiplier(
            confidence_multiplier, 0.92, max_haircut=max_haircut_fraction)
    elif abs(chg24) > 12:
        concerns.append(f"Elevated 24h volatility: {chg24:+.1f}%")
        confidence_multiplier = _apply_multiplier(
            confidence_multiplier, 0.98, max_haircut=max_haircut_fraction)

    if abs(chg7) > 50:
        concerns.append(f"Extreme 7d volatility: {chg7:+.1f}%")
        confidence_multiplier = _apply_multiplier(
            confidence_multiplier, 0.95, max_haircut=max_haircut_fraction)

    # Real risk — keep meaningful, but never stack to a second HOLD via audit alone.
    risk_flags = candidate.get("risk_flags") or []
    if risk_flags:
        concerns.append(f"Risk flags present: {risk_flags}")
        confidence_multiplier = _apply_multiplier(
            confidence_multiplier, 0.95, max_haircut=max_haircut_fraction)

    if candidate.get("is_overvalued"):
        concerns.append("Subnet flagged as overvalued")
        confidence_multiplier = _apply_multiplier(
            confidence_multiplier, 0.92, max_haircut=max_haircut_fraction)

    if str(candidate.get("status", "active")).lower() in ("deprecated", "at-risk", "inactive"):
        concerns.append(f"Non-active status: {candidate.get('status')}")
        confidence_multiplier = _apply_multiplier(
            confidence_multiplier, 0.90, max_haircut=max_haircut_fraction)

    # Emission-rank mismatch: note only — did not predict misses in graded sample.
    if all_subnets and len(all_subnets) > 1:
        netuid = candidate.get("netuid")
        try:
            sorted_by_emission = sorted(
                [s for s in all_subnets if s.get("emission") is not None],
                key=lambda s: float(s.get("emission", 0) or 0),
                reverse=True,
            )
            emission_rank = next(
                (i + 1 for i, s in enumerate(sorted_by_emission) if s.get("netuid") == netuid),
                None,
            )
            if emission_rank and emission_rank > max(3, len(sorted_by_emission) // 3):
                concerns.append(
                    f"Unstable rank: score pick but emission rank #{emission_rank}"
                )
                confidence_multiplier = _apply_multiplier(
                    confidence_multiplier, 0.98, max_haircut=max_haircut_fraction
                )
        except Exception:
            pass

    base_confidence = float(candidate.get("confidence", 0.5) or 0.5)
    missing_critical = any(c.startswith("Missing critical") for c in concerns)
    not_tradable = any(c.startswith("Not a tradable") for c in concerns)
    approved = not missing_critical and not not_tradable
    adjusted = (
        round(min(1.0, max(0.0, base_confidence * confidence_multiplier)), 4)
        if approved
        else 0.0
    )

    return {
        "approved": approved,
        "concerns": concerns,
        "adjusted_confidence": adjusted,
        "confidence_multiplier": round(confidence_multiplier, 4),
        "max_haircut": _max_haircut_fraction(max_haircut_fraction),
    }
