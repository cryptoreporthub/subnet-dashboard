"""Resolve council scoring inputs once per daily build (PR-B I/O boundary)."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, List, Mapping, Optional

from internal.council_ledger.types import ScoringSnapshot
from internal.subnets.tradable import tradable_subnets


def _digest_payload(payload: Mapping[str, Any]) -> str:
    blob = json.dumps(payload, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def _read_universe_snapshot_once(feed_meta: Dict[str, Any]) -> Dict[str, Any]:
    if feed_meta.get("_universe_snapshot_read"):
        return feed_meta
    from internal.subnets.feed import _read_snapshot_rows

    rows, degraded = _read_snapshot_rows()
    try:
        from internal.subnet_universe import get_snapshot

        snap = get_snapshot()
        status = str(getattr(snap, "status", "unknown") or "unknown")
        resolved_at = getattr(snap, "resolved_at", None)
    except Exception:
        status = "degraded" if degraded else "unknown"
        resolved_at = None
    return {
        **feed_meta,
        "_universe_snapshot_read": True,
        "snapshot_rows": rows,
        "snapshot_status": status,
        "snapshot_degraded": bool(degraded),
        "snapshot_resolved_at": resolved_at,
    }


def _weights_for_context(market_context: Dict[str, Any]) -> Dict[str, float]:
    try:
        from internal.council.weights import effective_weights

        return effective_weights(
            {
                "avg_change_24h": market_context.get("tao_change_24h", 0),
                "breadth": market_context.get("breadth", "neutral"),
                "volatility": market_context.get("volatility", 0),
                "gainers": market_context.get("gainers", 0),
                "losers": market_context.get("losers", 0),
            }
        )
    except Exception:
        return {"quant": 0.30, "hype": 0.25, "dark_horse": 0.20, "technical": 0.25}


def resolve_scoring_snapshot(
    subnets: List[Dict[str, Any]],
    feed_meta: Optional[Mapping[str, Any]] = None,
    *,
    as_of: str,
) -> ScoringSnapshot:
    """Hoist every external read needed by day scoring into one frozen bundle."""
    meta = dict(feed_meta or {})
    if "snapshot_status" not in meta:
        meta = _read_universe_snapshot_once(meta)

    base_ctx = dict(meta.get("market_context") or {})
    if "weights" in base_ctx:
        weights_raw = dict(meta.get("weights_raw") or base_ctx["weights"])
    else:
        weights_raw = dict(meta.get("weights_raw") or _weights_for_context(base_ctx))
    base_ctx.setdefault("weights", dict(meta.get("weights_applied") or weights_raw))

    from internal.council.scoring_context import enrich_scoring_market_context

    market_context = enrich_scoring_market_context(base_ctx)

    impact = meta.get("impact_strength")
    if impact is None:
        try:
            from internal.council.weights import load_impact_strength

            impact = float(load_impact_strength())
        except Exception:
            impact = 1.0
    market_context["impact_strength"] = float(impact)

    if "resolver_hit_rate" not in market_context:
        try:
            from internal.council.state_vector import _resolver_hit_rate

            market_context["resolver_hit_rate"] = _resolver_hit_rate()
        except Exception:
            market_context["resolver_hit_rate"] = None

    if "_price_cache_override" not in market_context:
        try:
            from internal.council.state_vector import _load_price_cache

            market_context["_price_cache_override"] = _load_price_cache()
        except Exception:
            market_context["_price_cache_override"] = {}

    signal_weights = dict(meta.get("signal_weights") or market_context.get("signal_weights") or {})
    market_context["signal_weights"] = signal_weights

    from internal.council.state_vector import selection_weights

    weights_applied = selection_weights(dict(market_context.get("weights") or weights_raw))

    feed_source_raw = str(
        meta.get("feed_source_raw") or meta.get("feed_source") or "taomarketcap"
    )
    publish_gate = meta.get("publish_gate")
    if publish_gate is None:
        from internal.council.publish_gate import publish_gate_fraction

        publish_gate = publish_gate_fraction()
    publish_gate = float(publish_gate)

    day_horizon = meta.get("day_horizon_hours")
    if day_horizon is None:
        from internal.learning.pick_horizon import day_horizon_hours

        day_horizon = day_horizon_hours()
    day_horizon = int(day_horizon)

    red_team_max = meta.get("red_team_max_haircut")
    if red_team_max is None:
        from internal.council.red_team import _max_haircut_fraction

        red_team_max = _max_haircut_fraction()
    red_team_max = float(red_team_max)

    tradable = tuple(tradable_subnets(list(subnets or meta.get("snapshot_rows") or [])))
    code_sha = meta.get("code_sha")
    input_hash = _digest_payload(
        {"as_of": as_of, "n": len(tradable), "feed": feed_source_raw, "gate": publish_gate}
    )

    return ScoringSnapshot(
        subnets=tradable,
        as_of=as_of,
        market_context=market_context,
        feed_source_raw=feed_source_raw,
        snapshot_status=str(meta.get("snapshot_status") or "ok"),
        snapshot_degraded=bool(meta.get("snapshot_degraded")),
        snapshot_resolved_at=meta.get("snapshot_resolved_at"),
        publish_gate=publish_gate,
        resolver_hit_rate=market_context.get("resolver_hit_rate"),
        weights_raw=weights_raw,
        weights_applied=weights_applied,
        signal_weights=signal_weights,
        impact_strength=float(impact),
        day_horizon_hours=day_horizon,
        red_team_max_haircut=red_team_max,
        code_sha=str(code_sha) if code_sha else None,
        weights_digest=_digest_payload(weights_raw),
        scorer_digest=_digest_payload(weights_applied),
        input_hash=input_hash,
    )