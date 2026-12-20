"""Pure daily scoring + decision path (no direct I/O imports, PR-B)."""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Mapping, Optional

from internal.council_ledger.types import ScoringSnapshot
from internal.council.publish_gate import is_live_feed
from internal.subnets.tradable import is_tradable_subnet
from internal.council.state_vector import (
    attach_council_prediction,
    pick_reasons,
    score_subnet_for_day,
    unpack_score_learning_fields,
)
from internal.council.red_team import audit_daily_pick


class ScoringCancelled(Exception):
    """Raised when scoring aborts mid-universe so partial rows are never ranked."""


def apply_tie_break_pure(
    leader: Dict[str, Any], runner_up: Dict[str, Any]
) -> Dict[str, Any]:
    l_score = leader["score"]
    r_score = runner_up["score"]
    l_sn = leader["subnet"]
    r_sn = runner_up["subnet"]

    reasons: List[str] = []
    winner_changed = False

    l_conf = float(l_score.get("confidence", 0) or 0)
    r_conf = float(r_score.get("confidence", 0) or 0)
    if r_conf > l_conf + 0.02:
        reasons.append(
            "Runner-up has higher confidence ("
            + str(round(r_conf, 3))
            + " vs "
            + str(round(l_conf, 3))
            + ")"
        )
        winner_changed = True
    elif l_conf > r_conf + 0.02:
        reasons.append(
            "Leader has higher confidence ("
            + str(round(l_conf, 3))
            + " vs "
            + str(round(r_conf, 3))
            + ")"
        )

    l_contrib = l_score.get("expert_contributions", {})
    r_contrib = r_score.get("expert_contributions", {})
    l_qt = float(l_contrib.get("quant", 0)) + float(l_contrib.get("technical", 0))
    r_qt = float(r_contrib.get("quant", 0)) + float(r_contrib.get("technical", 0))
    if not winner_changed and r_qt > l_qt + 0.02:
        reasons.append(
            "Runner-up has higher quant+technical ("
            + str(round(r_qt, 3))
            + " vs "
            + str(round(l_qt, 3))
            + ")"
        )
        winner_changed = True
    elif not winner_changed and l_qt > r_qt + 0.02:
        reasons.append(
            "Leader has higher quant+technical ("
            + str(round(l_qt, 3))
            + " vs "
            + str(round(r_qt, 3))
            + ")"
        )

    if not winner_changed:
        l_vol = abs(float(l_sn.get("price_change_24h", 0) or 0))
        r_vol = abs(float(r_sn.get("price_change_24h", 0) or 0))
        if r_vol < l_vol - 0.5:
            reasons.append(
                "Runner-up has lower 24h volatility ("
                + str(round(r_vol, 2))
                + "% vs "
                + str(round(l_vol, 2))
                + "%)"
            )
            winner_changed = True
        elif l_vol < r_vol - 0.5:
            reasons.append(
                "Leader has lower 24h volatility ("
                + str(round(l_vol, 2))
                + "% vs "
                + str(round(r_vol, 2))
                + "%)"
            )

    if not winner_changed:
        from internal.subnets.impact import relative_flow

        l_flow = relative_flow(l_sn)
        r_flow = relative_flow(r_sn)
        if r_flow > l_flow * 1.15 and r_flow > 0:
            reasons.append(
                "Runner-up has higher relative flow (vol/mcap "
                + str(round(r_flow, 3))
                + " vs "
                + str(round(l_flow, 3))
                + ")"
            )
            winner_changed = True
        elif l_flow > r_flow * 1.15 and l_flow > 0:
            reasons.append(
                "Leader has higher relative flow (vol/mcap "
                + str(round(l_flow, 3))
                + " vs "
                + str(round(r_flow, 3))
                + ")"
            )

    if not reasons:
        reasons.append("Scores within 2.0 but no tie-break rule triggered; leader retained.")

    return {
        "winner_changed": winner_changed,
        "reasons": reasons,
        "leader": {"netuid": l_sn.get("netuid"), "name": l_sn.get("name")},
        "runner_up": {"netuid": r_sn.get("netuid"), "name": r_sn.get("name")},
    }


def _finite(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def evaluate_publish_blockers_pure(
    pick: Mapping[str, Any],
    audit: Mapping[str, Any],
    *,
    feed_source_raw: str,
    price: Any = None,
    publish_gate: float,
) -> List[str]:
    """``publish_blockers`` with an explicit gate (replay-safe, no env read)."""
    pick = dict(pick) if isinstance(pick, dict) else {}
    blockers: List[str] = []

    if not (isinstance(audit, dict) and audit.get("approved") is True):
        blockers.append("audit_not_approved")
    subnet = pick.get("subnet")
    if not (isinstance(subnet, dict) and is_tradable_subnet(subnet)):
        blockers.append("not_tradable")

    if not is_live_feed(feed_source_raw):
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
    if confidence is None or confidence < float(publish_gate):
        blockers.append("confidence_below_gate")

    return blockers


def score_subnet_pure(
    snapshot: ScoringSnapshot, subnet: Mapping[str, Any]
) -> Dict[str, Any]:
    mc = dict(snapshot.market_context)
    mc.setdefault("pump_overlay_alpha", snapshot.pump_overlay_alpha)
    mc.setdefault("pump_ladder_state", snapshot.pump_ladder_state or {})
    mc.setdefault("telegram_calibration_config", snapshot.telegram_calibration_config or {})
    mc.setdefault("soul_map_dispositions_by_netuid", snapshot.soul_map_dispositions_by_netuid or {})
    if mc.get("skip_pump_overlay") is not True:
        mc["skip_pump_overlay"] = False
    return score_subnet_for_day(dict(subnet), mc)


def _scored_row_view(subnet: Mapping[str, Any], score: Mapping[str, Any]) -> Dict[str, Any]:
    impact = score.get("signal_impact") if isinstance(score.get("signal_impact"), dict) else {}
    contrib = score.get("expert_contributions") if isinstance(score.get("expert_contributions"), dict) else {}
    netuid = int(subnet.get("netuid") or 0)
    pump = score.get("pump_overlay") if isinstance(score.get("pump_overlay"), dict) else {}
    risk = score.get("recovery_risk_adjustment") if isinstance(score.get("recovery_risk_adjustment"), dict) else {}
    pump_delta = None
    if pump.get("before") is not None and pump.get("after") is not None:
        pump_delta = float(pump["after"]) - float(pump["before"])
    recovery_adj = None
    if risk.get("applied") and risk.get("score_before") is not None and risk.get("score_after") is not None:
        recovery_adj = float(risk["score_after"]) - float(risk["score_before"])
    return {
        "netuid": netuid,
        "is_tradable": True,
        "total_score": score.get("total_score"),
        "net_direction": impact.get("net_direction"),
        "signal_impact": impact,
        "expert_contributions": contrib,
        "active_signals": contrib.get("active_signals") if isinstance(contrib.get("active_signals"), list) else [],
        "confidence": score.get("confidence"),
        "weights_used": score.get("weights_used"),
        "pump_overlay": pump,
        "recovery_risk_adjustment": risk,
        "value_boost": score.get("value_boost"),
        "flow_boost": score.get("flow_boost"),
        "size_tilt": score.get("size_tilt"),
        "memory_adj": score.get("memory_adj"),
        "pump_overlay_delta": pump_delta,
        "recovery_adj": recovery_adj,
        "volume_24h": subnet.get("volume") or subnet.get("volume_24h"),
        "scenario_tags": score.get("scenario_tags"),
        "telegram_evidence_calibration": score.get("telegram_evidence_calibration"),
    }


def score_universe_pure(
    snapshot: ScoringSnapshot,
    is_cancelled: Optional[Any] = None,
) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for sn in snapshot.subnets:
        if callable(is_cancelled) and is_cancelled():
            raise ScoringCancelled()
        day_score = score_subnet_pure(snapshot, sn)
        rows.append(_scored_row_view(sn, day_score))
    rows.sort(key=lambda r: float(r.get("total_score") or 0), reverse=True)
    return rows


def reconstruct_staged_total_pure(score_payload: Mapping[str, Any]) -> float:
    """Rebuild ``total_score`` from staged fields (test 20b formula)."""
    contrib = score_payload.get("expert_contributions") or {}
    experts = {k: float(contrib.get(k) or 0) for k in ("quant", "hype", "dark_horse", "technical")}
    weights = score_payload.get("weights_used") or {}
    weighted = sum(experts.get(k, 0) * float(weights.get(k) or 0) for k in experts)
    value_boost = float(score_payload.get("value_boost") or 0)
    flow_boost = float(score_payload.get("flow_boost") or 0)
    size_tilt = float(score_payload.get("size_tilt") or 0)
    memory_adj = float(score_payload.get("memory_adj") or 0)
    total = (weighted + value_boost + flow_boost + size_tilt) * 100.0 + memory_adj
    total = min(100.0, max(0.0, total))
    tel = score_payload.get("telegram_evidence_calibration")
    if isinstance(tel, dict):
        total = min(100.0, max(0.0, total + float(tel.get("adjustment_points") or 0)))
    pump = score_payload.get("pump_overlay")
    if isinstance(pump, dict) and pump.get("total_after") is not None:
        total = float(pump["total_after"])
    risk = score_payload.get("recovery_risk_adjustment")
    if isinstance(risk, dict) and risk.get("applied"):
        total = float(risk.get("score_after") or total)
    return round(total, 2)


def compute_confidence_components_pure(
    subnet: Mapping[str, Any],
    indicators: Mapping[str, Any],
    expert_contributions: Mapping[str, float],
    *,
    total_score: Optional[float],
    resolver_hit_rate: Optional[float],
) -> Dict[str, float]:
    from internal.council.confidence_calibration import (
        blended_prior,
        reliability_factor,
        score_boost,
    )
    from internal.subnets.tradable import subnet_volume

    hit = resolver_hit_rate
    prior = blended_prior(hit)
    vol = subnet_volume(dict(subnet))
    required = ("netuid", "name", "price")
    missing = sum(1 for f in required if subnet.get(f) is None or subnet.get(f) == "")
    if vol <= 0 and (subnet.get("volume") is None or subnet.get("volume") == ""):
        missing += 1
    completeness = 1.0 - missing * 0.15

    hist_len = int(indicators.get("history_length", 0) or 0)
    if hist_len < 15:
        completeness -= 0.15
    elif hist_len < 30:
        completeness -= 0.05
    if vol <= 0:
        completeness -= 0.10
    completeness = min(1.0, max(0.0, completeness))

    scores = [float(v) for v in expert_contributions.values() if isinstance(v, (int, float))]
    dispersion = max(scores) - min(scores) if scores else 0.0
    agreement = max(0.0, 1.0 - dispersion) if scores else 0.5
    boost = score_boost(total_score)
    confidence = (
        prior * completeness * (0.75 + 0.25 * agreement) * reliability_factor(hit) + boost
    )
    confidence = round(min(1.0, max(0.0, confidence)), 4)
    return {
        "prior": prior,
        "completeness": completeness,
        "agreement": agreement,
        "reliability": reliability_factor(hit),
        "score_boost": boost,
        "confidence": confidence,
    }


def select_daily_decision_pure(
    snapshot: ScoringSnapshot,
    *,
    publish_gate: Optional[float] = None,
    scored_universe: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    gate = float(publish_gate if publish_gate is not None else snapshot.publish_gate)
    subnets = list(snapshot.subnets)
    if not subnets:
        return {
            "subnet": None,
            "score": 0.0,
            "confidence": 0.0,
            "action": "HOLD",
            "final_confidence": 0.0,
            "blockers": ["not_tradable"],
        }

    scored: List[Dict[str, Any]] = []
    if scored_universe is not None:
        by_netuid = {int(s.get("netuid") or 0): dict(s) for s in subnets}
        for row in scored_universe:
            nu = int(row.get("netuid") or 0)
            sn = by_netuid.get(nu) or {"netuid": nu}
            raw_total = row.get("total_score")
            total = 0.0 if raw_total is None else float(raw_total)
            scored.append(
                {
                    "subnet": sn,
                    "score": {
                        "total_score": total,
                        "confidence": row.get("confidence"),
                        "signal_impact": row.get("signal_impact"),
                        "expert_contributions": row.get("expert_contributions"),
                        "weights_used": row.get("weights_used"),
                        "pump_overlay": row.get("pump_overlay"),
                        "recovery_risk_adjustment": row.get("recovery_risk_adjustment"),
                        "telegram_evidence_calibration": row.get("telegram_evidence_calibration"),
                        "value_boost": row.get("value_boost"),
                        "flow_boost": row.get("flow_boost"),
                        "size_tilt": row.get("size_tilt"),
                        "memory_adj": row.get("memory_adj"),
                        "scenario_tags": row.get("scenario_tags"),
                    },
                }
            )
    else:
        for sn in subnets:
            day_score = score_subnet_pure(snapshot, sn)
            scored.append({"subnet": dict(sn), "score": day_score})
    if not scored:
        return {
            "subnet": None,
            "score": 0.0,
            "confidence": 0.0,
            "action": "HOLD",
            "final_confidence": 0.0,
            "blockers": ["not_tradable"],
        }
    scored.sort(key=lambda x: float(x["score"]["total_score"] or 0), reverse=True)
    top = scored[0]
    candidate = top["subnet"]
    score_payload = top["score"]

    tie_break = None
    if len(scored) >= 2:
        runner_up = scored[1]
        gap = float(top["score"]["total_score"]) - float(runner_up["score"]["total_score"])
        if gap <= 2.0:
            tie_break = apply_tie_break_pure(top, runner_up)
            if tie_break.get("winner_changed"):
                candidate = runner_up["subnet"]
                score_payload = runner_up["score"]

    audit_candidate = {**candidate, "confidence": score_payload["confidence"]}
    audit = audit_daily_pick(
        audit_candidate,
        list(subnets),
        max_haircut_fraction=snapshot.red_team_max_haircut,
    )
    final_confidence = audit["adjusted_confidence"]
    learning = unpack_score_learning_fields(score_payload)

    prediction = attach_council_prediction(
        candidate,
        score_payload,
        final_confidence,
        horizon_type="day",
        horizon_hours=snapshot.day_horizon_hours,
        day_horizon_cap=snapshot.day_horizon_hours,
        impact_strength=snapshot.impact_strength,
    )
    if isinstance(prediction, dict) and snapshot.as_of:
        try:
            stamp = datetime.fromisoformat(str(snapshot.as_of).replace("Z", "+00:00"))
            stamp = stamp.replace(tzinfo=timezone.utc) if stamp.tzinfo is None else stamp.astimezone(timezone.utc)
            hours = int(prediction.get("horizon_hours") or snapshot.day_horizon_hours or 0)
            prediction["created_at"] = stamp.isoformat().replace("+00:00", "Z")
            prediction["resolve_at"] = (stamp + timedelta(hours=hours)).isoformat().replace("+00:00", "Z")
        except (TypeError, ValueError):
            pass
    result = {
        "subnet": {
            "netuid": candidate.get("netuid"),
            "name": candidate.get("name"),
            "symbol": candidate.get("symbol"),
        },
        "score": score_payload["total_score"],
        "confidence": score_payload["confidence"],
        "expert_contributions": score_payload["expert_contributions"],
        "scenario_tags": score_payload.get("scenario_tags"),
        "telegram_evidence_calibration": score_payload.get("telegram_evidence_calibration"),
        "audit": audit,
        "final_confidence": final_confidence,
        "action": "long",
        "tie_break": tie_break,
        "prediction": prediction,
        "reasons": pick_reasons(
            candidate,
            learning["signal_impact"],
            allow_hydration=False,
            impact_strength=snapshot.impact_strength,
        ),
        "signal_impact": learning["signal_impact"],
        "signal_contributions": learning["signal_contributions"],
        "active_signals": learning["active_signals"],
    }
    blockers = evaluate_publish_blockers_pure(
        result,
        audit,
        feed_source_raw=snapshot.feed_source_raw,
        price=((prediction or {}).get("reference_price") if isinstance(prediction, dict) else None),
        publish_gate=gate,
    )
    if blockers:
        result["action"] = "HOLD"
        result["blockers"] = blockers
    return result


def parity_pick_summary(pick: Mapping[str, Any]) -> Dict[str, Any]:
    sn = pick.get("subnet") if isinstance(pick.get("subnet"), dict) else {}
    return {
        "action": pick.get("action"),
        "netuid": sn.get("netuid"),
        "score": pick.get("score"),
        "final_confidence": pick.get("final_confidence"),
    }


def first_parity_mismatch(
    legacy: Mapping[str, Any], pure: Mapping[str, Any]
) -> Optional[tuple[str, Any, Any]]:
    left = parity_pick_summary(legacy)
    right = parity_pick_summary(pure)
    for key in ("action", "netuid", "score", "final_confidence"):
        if left.get(key) != right.get(key):
            return key, left.get(key), right.get(key)
    return None