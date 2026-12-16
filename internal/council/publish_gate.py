"""Central publish gate for council daily picks (env-tunable).

Human-locked 2026-07-26: default was 40%. Acc-2 (2026-07-30) raised to 50% after
archive review — sub-45% bucket net-negative. Rollback: DAILY_PICK_PUBLISH_GATE=0.40.
"""

from __future__ import annotations

import math
import os
from typing import Any, Dict, List, Optional

from internal.subnets.tradable import is_tradable_subnet

_DEFAULT_GATE = 0.50
LIVE_FEED_SOURCES = frozenset({"blockmachine", "taomarketcap", "taostats", "live"})

# One table for blocker -> hold kind. A pick with any "data" blocker is a "data" hold
# (retried when the feed recovers, no shadow); otherwise it is a "model" hold (final).
BLOCKER_HOLD_KIND = {
    "audit_not_approved": "data",
    "not_tradable": "data",
    "feed_not_live": "data",
    "price_invalid": "data",
    "direction_not_bullish": "model",
    "confidence_below_gate": "model",
}


def is_live_feed(feed_source: Any) -> bool:
    return str(feed_source or "").strip().lower() in LIVE_FEED_SOURCES


def hold_kind_for(blockers: List[str]) -> str:
    """"data" when any blocker is a data blocker (data wins), else "model"."""
    return "data" if any(BLOCKER_HOLD_KIND[b] == "data" for b in blockers) else "model"


def hold_reason_for(pick: Dict[str, Any], blockers: List[str]) -> str:
    """Human reason naming the blockers that decide the hold kind."""
    kind = hold_kind_for(blockers)
    named = [b for b in blockers if BLOCKER_HOLD_KIND[b] == kind]
    if kind == "data":
        return "Data blocker: " + ", ".join(named) + " - no long call published"
    parts = []
    if "direction_not_bullish" in named:
        guard = directional_publish_guard(pick)
        parts.append(
            guard["reason"]
            or "Directional signal is not explicitly bullish; no LONG published."
        )
    if "confidence_below_gate" in named:
        confidence = _finite(pick.get("final_confidence")) or 0.0
        parts.append(
            f"Confidence {confidence:.0%} below {publish_gate_label()} — no long call published"
        )
    return " ".join(parts)


def publish_gate_fraction() -> float:
    """Minimum audited ``final_confidence`` required to publish a LONG call."""
    raw = os.environ.get("DAILY_PICK_PUBLISH_GATE", str(_DEFAULT_GATE)).strip()
    try:
        gate = float(raw)
    except ValueError:
        gate = _DEFAULT_GATE
    return max(0.30, min(0.60, gate))


def publish_gate_percent() -> int:
    return int(round(publish_gate_fraction() * 100))


def publish_gate_label() -> str:
    return f"{publish_gate_percent()}% audit gate"


def is_bearish_signal(pick: Any) -> bool:
    """The one definition of a bearish signal: bearish direction or a negative predicted percent."""
    impact = pick.get("signal_impact") if isinstance(pick, dict) else {}
    impact = impact if isinstance(impact, dict) else {}
    if str(impact.get("net_direction") or "").lower() == "bearish":
        return True
    try:
        predicted_pct = float(impact.get("net_predicted_pct"))
    except (TypeError, ValueError):
        return False
    return predicted_pct < 0


def directional_publish_guard(pick: Dict[str, Any]) -> Dict[str, Any]:
    """Block a published LONG when its own signal direction is bearish."""
    impact = pick.get("signal_impact") if isinstance(pick, dict) else {}
    impact = impact if isinstance(impact, dict) else {}
    direction = str(impact.get("net_direction") or "").lower()
    try:
        predicted_pct = float(impact.get("net_predicted_pct"))
    except (TypeError, ValueError):
        predicted_pct = None
    if is_bearish_signal(pick):
        return {
            "approved": False,
            "reason": "Directional conflict: council signal is bearish; no LONG published.",
            "direction": direction or None,
            "predicted_pct": predicted_pct,
        }
    return {
        "approved": True,
        "reason": None,
        "direction": direction or None,
        "predicted_pct": predicted_pct,
    }


def _finite(value: Any) -> Optional[float]:
    """``value`` as a finite float, else None. Rejects bool, NaN, inf and non-numbers."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def publish_blockers(
    pick: Dict[str, Any], *, feed_source: Any, price: Any = None
) -> List[str]:
    """Reasons ``pick`` must not publish or be served as a LONG (empty = publish).

    Names are stable: ``audit_not_approved``, ``not_tradable``, ``feed_not_live``,
    ``price_invalid`` (data blockers) and ``direction_not_bullish``,
    ``confidence_below_gate`` (model blockers).
    """
    pick = pick if isinstance(pick, dict) else {}
    blockers: List[str] = []

    audit = pick.get("audit")
    if not (isinstance(audit, dict) and audit.get("approved") is True):
        blockers.append("audit_not_approved")
    subnet = pick.get("subnet")
    if not (isinstance(subnet, dict) and is_tradable_subnet(subnet)):
        blockers.append("not_tradable")

    if not is_live_feed(feed_source):
        blockers.append("feed_not_live")

    if price is None:
        prediction = pick.get("prediction")
        price = prediction.get("reference_price") if isinstance(prediction, dict) else None
    px = _finite(price)
    if px is None or px <= 0:
        blockers.append("price_invalid")

    impact = pick.get("signal_impact")
    impact = impact if isinstance(impact, dict) else {}
    pct = _finite(impact.get("net_predicted_pct"))
    if str(impact.get("net_direction") or "").lower() != "bullish" or pct is None or pct < 0:
        blockers.append("direction_not_bullish")

    confidence = _finite(pick.get("final_confidence"))
    if confidence is None or confidence < publish_gate_fraction():
        blockers.append("confidence_below_gate")

    return blockers
