"""Pure council day scorer (no I/O imports)."""

from __future__ import annotations

import math
from typing import Any, Dict, List, Mapping, Optional, Sequence

from internal.subnets.tradable import is_tradable_subnet

_LIVE_FEED_SOURCES = frozenset({"blockmachine", "taomarketcap", "taostats", "live"})


def _finite(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def _is_live_feed(feed_source: Any) -> bool:
    return str(feed_source or "").strip().lower() in _LIVE_FEED_SOURCES


def evaluate_publish_blockers_pure(
    candidate: Mapping[str, Any],
    audit: Mapping[str, Any],
    *,
    feed_source_raw: Any,
    price: Any,
    publish_gate: float,
) -> List[str]:
    """Same rules as ``publish_blockers``, with an explicit gate fraction."""
    blockers: List[str] = []
    if not (isinstance(audit, dict) and audit.get("approved") is True):
        blockers.append("audit_not_approved")
    if not (isinstance(candidate, dict) and is_tradable_subnet(candidate)):
        blockers.append("not_tradable")
    if not _is_live_feed(feed_source_raw):
        blockers.append("feed_not_live")
    px = _finite(price)
    if px is None or px <= 0:
        blockers.append("price_invalid")
    impact = candidate.get("signal_impact") if isinstance(candidate, dict) else {}
    impact = impact if isinstance(impact, dict) else {}
    pct = _finite(impact.get("net_predicted_pct"))
    if str(impact.get("net_direction") or "").lower() != "bullish" or pct is None or pct < 0:
        blockers.append("direction_not_bullish")
    confidence = _finite(candidate.get("confidence") if isinstance(candidate, dict) else None)
    gate = max(0.30, min(0.60, float(publish_gate)))
    if confidence is None or confidence < gate:
        blockers.append("confidence_below_gate")
    return blockers


def score_subnet_pure(snapshot: Mapping[str, Any], subnet: Mapping[str, Any]) -> Dict[str, Any]:
    raise NotImplementedError("PR-B: wire from state_vector extraction")


def score_universe_pure(snapshot: Mapping[str, Any]) -> List[Dict[str, Any]]:
    raise NotImplementedError("PR-B: wire from state_vector extraction")


def select_daily_decision_pure(
    snapshot: Mapping[str, Any],
    *,
    publish_gate: float = 0.5,
) -> Dict[str, Any]:
    del snapshot, publish_gate
    return {"action": "HOLD", "subnet": None, "score": 0.0}