"""Plain-language panel summaries from live Soul-Map / learning state."""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


def _sentences(parts: List[str], *, degraded: bool = False) -> Dict[str, Any]:
    text = " ".join(p.strip() for p in parts if p and p.strip())
    payload: Dict[str, Any] = {
        "text": text,
        "sentences": [p.strip() for p in parts if p and p.strip()],
    }
    if degraded:
        payload["degraded"] = True
    return payload


def summarize_council() -> Dict[str, Any]:
    from internal.council.weights import (
        ConcurrentWeightUpdate,
        _load_raw,
        load_impact_strength,
        load_weights,
    )

    try:
        weights = load_weights()
    except ConcurrentWeightUpdate:
        logger.warning("council panel could not load expert weights", exc_info=True)
        return _sentences(
            ["Council expert weights could not load right now; expert influence is not shown."],
            degraded=True,
        )
    if not weights:
        return _sentences(["Council expert weights are not loaded yet; all experts sit at default influence."])

    leader = max(weights.items(), key=lambda kv: float(kv[1] or 0))
    leader_name, leader_w = leader[0], float(leader[1])
    sorted_experts = sorted(weights.items(), key=lambda kv: float(kv[1] or 0), reverse=True)
    impact_strength = load_impact_strength()

    data = _load_raw()
    sms = data.get("soul_map_state") or {}
    decisions = (sms.get("last_selector_output") or {}).get("decisions") or []
    accum = sum(1 for d in decisions if d.get("recommended_action") == "accumulate")
    reduce = sum(1 for d in decisions if d.get("recommended_action") == "reduce")

    parts = [
        f"The Council currently weights {leader_name.replace('_', ' ').title()} highest at {leader_w:.2f}, "
        f"so that expert lane leads scoring and disposition calls.",
        "Expert influence ranks as "
        + ", ".join(f"{name} ({float(w):.2f})" for name, w in sorted_experts[:4])
        + ".",
        f"Impact strength dial is {impact_strength:.2f} — large caps stay eligible but relative float-share "
        f"tilts day/hour picks toward movable names.",
    ]
    if decisions:
        parts.append(
            f"The latest Soul-Map rotation snapshot shows {accum} accumulate, {reduce} reduce, "
            f"and {len(decisions) - accum - reduce} hold dispositions across {len(decisions)} subnets."
        )
    else:
        parts.append("Daily selector rotation has not refreshed dispositions in this snapshot yet.")
    return _sentences(parts)


def summarize_judges() -> Dict[str, Any]:
    try:
        from internal.judges.portfolios import _load as load_portfolios
    except Exception:
        return _sentences(["Judge portfolios are unavailable; Oracle, Echo, and Pulse paper tracks cannot be read."])

    data = load_portfolios()
    parts: List[str] = []
    for name in ("oracle", "echo", "pulse"):
        block = data.get(name) or {}
        summary = block.get("summary") or {}
        win_pct = float(summary.get("win_pct", 0) or 0)
        pnl = float(summary.get("total_pnl_pct", 0) or 0)
        open_n = int(summary.get("open_positions", 0) or 0)
        parts.append(
            f"{name.title()} holds {open_n} open paper positions with {win_pct:.0f}% win rate "
            f"and {pnl:+.2f}% cumulative P&L."
        )
    if not parts:
        parts.append("Oracle, Echo, and Pulse have not recorded paper positions yet.")

    pm_failed = False
    try:
        from internal.judges.postmortems import all_postmortems_with_status

        pms, unavailable = all_postmortems_with_status()
        total_pm = sum(len(v) for v in pms.values() if isinstance(v, list))
        if total_pm:
            by_judge = ", ".join(
                f"{name} {len(pms.get(name) or [])}" for name in ("oracle", "echo", "pulse")
            )
            parts.append(
                f"{total_pm} structured post-mortems on record ({by_judge}) — "
                "wrong resolutions feed the scientific-method correction loop."
            )
        elif not unavailable:
            parts.append("No judge post-mortems recorded yet; they fire on wrong paper resolutions.")
        if unavailable:
            pm_failed = True
            parts.append(
                "Post-mortem store unavailable for: " + ", ".join(unavailable) + "."
            )
    except Exception:
        pm_failed = True
        parts.append("Post-mortem store unavailable.")

    try:
        from internal.judges.weights import normalized_judge_weights

        jw = normalized_judge_weights()
        if jw:
            ranked = ", ".join(f"{k} {float(v):.2f}" for k, v in sorted(jw.items(), key=lambda kv: -kv[1]))
            parts.append(f"Per-judge confidence weights (closed loop): {ranked}.")
    except Exception:
        pass

    return _sentences(parts[:5], degraded=pm_failed)


def summarize_learning() -> Dict[str, Any]:
    from internal.council import resolver
    from internal.council.weights import ConcurrentWeightUpdate, load_impact_strength, load_weights
    from internal.learning.predictions_store import load_predictions, update_stats

    weights: Optional[Dict[str, Any]] = None
    weights_failed = False
    try:
        weights = load_weights()
    except ConcurrentWeightUpdate:
        weights_failed = True
        logger.warning("learning panel could not load expert weights", exc_info=True)
    impact_strength = load_impact_strength()
    resolved = resolver.get_resolved_predictions()
    stats = resolved.get("stats") or {}
    correct = int(stats.get("correct", 0) or 0)
    wrong = int(stats.get("wrong", 0) or 0)
    pending = int(stats.get("pending", 0) or 0)
    accuracy = float(stats.get("accuracy", 0) or 0)

    pred_data = load_predictions()
    update_stats(pred_data)
    pending = int(pred_data.get("stats", {}).get("pending", pending))

    parts = [
        f"The learning loop shows {correct} correct and {wrong} wrong resolved predictions "
        f"({accuracy * 100:.1f}% accuracy) with {pending} still pending.",
    ]
    if weights_failed:
        parts.append(
            "Council expert weights could not load; learned-weight details are omitted from "
            "this learning summary."
        )
    elif weights:
        top_expert = max(weights.items(), key=lambda kv: float(kv[1] or 0))[0]
        parts.append(
            f"Correct calls nudge expert weights +0.02 and misses nudge −0.03; "
            f"{top_expert.replace('_', ' ').title()} "
            f"currently carries the strongest learned weight at {float(weights.get(top_expert, 1.0)):.2f}."
        )
    else:
        parts.append(
            "Council expert weights are not loaded yet; all experts sit at default influence."
        )
    parts.extend(
        [
            f"Market-impact dial (impact_strength) sits at {impact_strength:.2f} "
            f"(0=flat, 1=default, 2=aggressive small-cap tilt) and nudges ±0.02 when picks resolve.",
            "The resolver scheduler grades due picks against live prices so outcomes feed back into the next Council score.",
        ]
    )
    if pending == 0:
        parts.append("No pending predictions are queued — hour/day pick endpoints will enqueue new rows on the next call.")
    return _sentences(parts, degraded=weights_failed)


def summarize_picks() -> Dict[str, Any]:
    parts: List[str] = []
    try:
        from internal.subnets.feed import get_council_subnet_feed
        from internal.council.daily_pick_engine import get_today_pick_readonly
        from internal.council.hourly_pick import select_hourly_pick
        from internal.council.publish_gate import is_live_feed
        from internal.council.weights import load_weights

        subnets, feed_source = get_council_subnet_feed()
        ctx = {"tao_change_24h": 0.0, "weights": load_weights()}
        hour_pick = select_hourly_pick(subnets, ctx, feed_source=feed_source) if subnets else {}
        daily = get_today_pick_readonly()
    except Exception:
        logger.exception("summarize_picks: pick engine load failed")
        return _sentences(
            [
                "Pick engine could not load live state — council hour and daily "
                "picks are temporarily unavailable.",
            ],
            degraded=True,
        )

    if hour_pick and str(hour_pick.get("action") or "").lower() != "long":
        reason = hour_pick.get("hold_reason") or "no long call passed the publish gate"
        parts.append(f"Hour pick is on hold: {reason}.".replace("..", "."))
    elif hour_pick and hour_pick.get("subnet"):
        sn = (hour_pick.get("subnet") or {}).get("name") or "unknown"
        conf = float(hour_pick.get("confidence", hour_pick.get("final_confidence", 0)) or 0)
        parts.append(
            f"Hour pick leads with {sn} at {conf * 100:.0f}% confidence using short-horizon state-vector scoring."
        )
    else:
        parts.append("No hour pick is available from the current subnet snapshot.")

    pick = daily.get("pick") if isinstance(daily, dict) else None
    action = daily.get("action", "HOLD") if isinstance(daily, dict) else "HOLD"
    if pick and isinstance(pick, dict):
        subnet = pick.get("subnet") or {}
        name = subnet.get("name") or f"SN{subnet.get('netuid')}"
        fc = float(pick.get("final_confidence", pick.get("confidence", 0)) or 0)
        audit = pick.get("audit") or {}
        approved = audit.get("approved", True)
        badge = "RedTeam APPROVED" if approved else "RedTeam HOLD — concerns flagged"
        parts.append(
            f"Daily pick is {name} ({action.upper()}) with {fc * 100:.0f}% final confidence; audit badge: {badge}."
        )
        concerns = audit.get("concerns") or []
        if concerns:
            parts.append(f"RedTeam notes: {concerns[0]}.")
    else:
        parts.append(f"Daily pick is on {action} today — confidence gate or audit blocked a live rotation pick.")

    if is_live_feed(feed_source):
        parts.append(
            f"Top/day pick lists refresh from the {feed_source} subnet feed with learned expert weights applied."
        )
    else:
        parts.append("Top/day pick lists are on the registry fallback, not a live feed.")
    return _sentences(parts)


def summarize_picks_lite() -> Dict[str, Any]:
    """File-backed pick narrative for mindmap state — no hour/day scoring."""
    try:
        from internal.council.daily_pick_engine import get_today_pick_readonly

        daily = get_today_pick_readonly()
    except Exception:
        logger.exception("summarize_picks_lite: pick snapshot load failed")
        return _sentences(
            [
                "Pick snapshot is temporarily unavailable — council hour and daily "
                "picks cannot load from the current on-disk snapshot.",
            ],
            degraded=True,
        )

    parts: List[str] = []
    pick = daily.get("pick") if isinstance(daily, dict) else None
    action = str(daily.get("action") or "HOLD").upper() if isinstance(daily, dict) else "HOLD"
    if pick and isinstance(pick, dict):
        subnet = pick.get("subnet") or {}
        name = subnet.get("name") or f"SN{subnet.get('netuid')}"
        fc = float(pick.get("final_confidence", pick.get("confidence", 0)) or 0)
        audit = pick.get("audit") or {}
        approved = audit.get("approved", True)
        badge = "RedTeam APPROVED" if approved else "RedTeam HOLD — concerns flagged"
        parts.append(
            f"Daily pick is {name} ({action}) with {fc * 100:.0f}% final confidence; audit badge: {badge}."
        )
        concerns = audit.get("concerns") or []
        if concerns:
            parts.append(f"RedTeam notes: {concerns[0]}.")
    else:
        parts.append(
            f"Daily pick is on {action} today — stored snapshot has no published pick row yet."
        )
    parts.append(
        "Hour pick and live scoring are omitted on this read path; use /api/daily-pick for fresh council scoring."
    )
    return _sentences(parts)


def summarize_pump_guarded() -> Optional[Dict[str, Any]]:
    try:
        from internal.analytics.pump_summary import summarize_pump

        return summarize_pump()
    except ImportError:
        return None
    except Exception:
        return None


def summarize_scenario_guarded() -> Optional[Dict[str, Any]]:
    try:
        from internal.analytics.scenario_summary import summarize_scenario

        return summarize_scenario()
    except ImportError:
        return None
    except Exception:
        return None


def summarize_message_intel_guarded() -> Optional[Dict[str, Any]]:
    try:
        from internal.message_intel.summary import summarize_message_intel

        return summarize_message_intel()
    except ImportError:
        return None
    except Exception:
        return None


def summarize_pump_tracker_guarded() -> Optional[Dict[str, Any]]:
    try:
        from internal.pump_tracker.summary import summarize_pump_tracker

        return summarize_pump_tracker()
    except ImportError:
        return None
    except Exception:
        return None


def summarize_pump_ladder_guarded() -> Optional[Dict[str, Any]]:
    try:
        from internal.pump.summary import summarize_pump

        return summarize_pump()
    except ImportError:
        return None
    except Exception:
        return None


def summarize_dev_signals_guarded() -> Optional[Dict[str, Any]]:
    try:
        from internal.dev_radar.summary import summarize_dev_signals

        return summarize_dev_signals()
    except ImportError:
        return None
    except Exception:
        return None


def summarize_pump_desk_snapshots_guarded() -> Optional[Dict[str, Any]]:
    try:
        from internal.pump.desk_snapshot import summarize_pump_desk_snapshot

        return summarize_pump_desk_snapshot()
    except ImportError:
        return None
    except Exception:
        return None
