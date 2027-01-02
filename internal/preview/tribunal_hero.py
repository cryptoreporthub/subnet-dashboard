"""SSR fixtures for /preview/tribunal — Council Hero v4."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from fastapi import Request

from internal.learning.trust_stats import UNDER_REVIEW_DISPLAY

_VALID_STATES = frozenset({"sealed", "gated", "forming", "cold"})
_JUDGE_KEYS = ("oracle", "echo", "pulse")
# ponytail: single cutoff — warm orange ≥70%, icy blue below (Ditto temperature spec)
_CONVICTION_WARM_PCT = 70.0
_PICK_MAX_AGE = timedelta(hours=25)


def _pick_timestamp(payload: Dict[str, Any]) -> Optional[datetime]:
    """Return the persisted pick timestamp when it is a valid ISO-8601 value."""
    raw = synced_at_iso(payload)
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def pick_is_publishable(payload: Dict[str, Any], *, now: Optional[datetime] = None) -> bool:
    """A LONG can be sealed only with a current, explicit passing audit."""
    if not isinstance(payload, dict) or not isinstance(payload.get("pick"), dict):
        return False
    if bool((payload.get("_meta") or {}).get("stale")):
        return False
    audit = payload["pick"].get("audit")
    if not isinstance(audit, dict) or audit.get("approved") is not True:
        return False
    created_at = _pick_timestamp(payload)
    if created_at is None:
        return False
    current = now or datetime.now(timezone.utc)
    return created_at <= current and current - created_at <= _PICK_MAX_AGE


def verdict_kind(payload: Dict[str, Any]) -> str:
    act = str(payload.get("action") or "HOLD").upper()
    if act == "BUY":
        act = "LONG"
    if act == "LONG" and pick_is_publishable(payload):
        return "sealed"
    if payload.get("pick"):
        return "gated"
    if not payload.get("pick") and act == "HOLD":
        if payload.get("candidate") or payload.get("desk_candidate"):
            return "gated"
    if str(payload.get("status") or "").lower() == "pending":
        return "forming"
    return "cold"


def center_label(payload: Dict[str, Any], kind: str) -> str:
    gate, action = verdict_pills(payload, kind)
    if action:
        return f"{gate} · {action}"
    return gate


def verdict_pills(payload: Dict[str, Any], kind: str) -> tuple[str, Optional[str]]:
    """Gate + action chips for HUD cockpit center (hydrate mirrors in JS)."""
    if kind == "sealed":
        act = str(payload.get("action") or "LONG").upper()
        if act == "BUY":
            act = "LONG"
        return "SEALED", act
    if kind == "gated":
        return "GATED", "HOLD"
    if kind == "forming":
        return "FORMING", None
    return "COLD", None


def conviction_temp(kind: str, gauge_pct: Optional[float]) -> str:
    """Warm vs cool climate for hero ring + council border (conviction-scaled)."""
    if kind in ("cold", "forming"):
        return "cool"
    if kind == "sealed":
        return "warm"
    if gauge_pct is None:
        return "cool"
    return "warm" if float(gauge_pct) >= _CONVICTION_WARM_PCT else "cool"


def conviction_pct(payload: Dict[str, Any]) -> Optional[float]:
    active = payload.get("pick") or payload.get("candidate")
    if not active:
        return None
    raw = (
        active.get("final_confidence")
        if active.get("final_confidence") is not None
        else active.get("confidence")
        if active.get("confidence") is not None
        else active.get("conviction")
    )
    if raw is None:
        return None
    val = float(raw)
    if val <= 1:
        val *= 100
    return val


def _judge_score_pct(raw: Any) -> Optional[float]:
    if isinstance(raw, dict):
        for key in ("confidence", "score"):
            if raw.get(key) is not None:
                try:
                    val = float(raw[key])
                    return val * 100 if val <= 1 else val
                except (TypeError, ValueError):
                    continue
    elif raw is not None:
        try:
            val = float(raw)
            return val * 100 if val <= 1 else val
        except (TypeError, ValueError):
            pass
    return None


def judge_signals_from_pick(payload: Dict[str, Any]) -> Dict[str, Optional[float]]:
    active = payload.get("pick") or payload.get("candidate") or {}
    scores = active.get("judge_scores_at_creation")
    out: Dict[str, Optional[float]] = {k: None for k in _JUDGE_KEYS}
    if isinstance(scores, dict):
        for key in _JUDGE_KEYS:
            out[key] = _judge_score_pct(scores.get(key))
    return out


def _pick_utc_date(payload: Dict[str, Any]) -> Optional[str]:
    """UTC calendar date for the daily-pick row (YYYY-MM-DD)."""
    if not isinstance(payload, dict):
        return None
    raw = payload.get("date")
    if raw:
        return str(raw)[:10]
    ts = _pick_timestamp(payload)
    return ts.date().isoformat() if ts else None


def judge_scores_for_daily_pick(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Judge scores from the prediction row that matches this daily pick."""
    if not isinstance(payload, dict):
        return None
    active = payload.get("pick") or payload.get("candidate")
    if not isinstance(active, dict):
        return None
    sn = active.get("subnet") if isinstance(active.get("subnet"), dict) else {}
    netuid = sn.get("netuid") or active.get("netuid")
    if netuid is None:
        return None
    try:
        netuid_i = int(netuid)
    except (TypeError, ValueError):
        return None
    pick_date = _pick_utc_date(payload)
    try:
        from internal.learning.predictions_store import load_predictions
    except Exception:
        return None

    def _created_date(row: Dict[str, Any]) -> Optional[str]:
        raw = row.get("created_at") or row.get("timestamp_utc")
        if not raw:
            return None
        try:
            return (
                datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
                .astimezone(timezone.utc)
                .date()
                .isoformat()
            )
        except (TypeError, ValueError):
            return str(raw)[:10] if raw else None

    try:
        data = load_predictions()
        for bucket in ("predictions", "resolved"):
            rows = list(data.get(bucket) or [])
            for pred in reversed(rows):
                if not isinstance(pred, dict):
                    continue
                if pred.get("netuid") != netuid_i:
                    continue
                if str(pred.get("horizon_type") or "hour") != "day":
                    continue
                if pick_date and _created_date(pred) != pick_date:
                    continue
                scores = pred.get("judge_scores_at_creation")
                if isinstance(scores, dict) and scores:
                    return scores
    except Exception:
        return None
    return None


def attach_judge_scores_to_daily_pick(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Attach creation-time judge scores from the matching day prediction."""
    if not isinstance(payload, dict):
        return {}
    out = dict(payload)
    linked = judge_scores_for_daily_pick(out)
    if not linked:
        return out
    for block_key in ("pick", "candidate"):
        block = out.get(block_key)
        if not isinstance(block, dict):
            continue
        existing = block.get("judge_scores_at_creation")
        if isinstance(existing, dict) and existing:
            continue
        out[block_key] = {**block, "judge_scores_at_creation": dict(linked)}
    return out


def _judge_weight_fractions(weights: Dict[str, float]) -> Dict[str, float]:
    """Normalize soul_map judge weights (0.1–2.0 each) to blend fractions summing to 1."""
    fracs: Dict[str, float] = {}
    total = 0.0
    for key in _JUDGE_KEYS:
        raw = weights.get(key)
        if raw is None:
            continue
        try:
            val = float(raw)
        except (TypeError, ValueError):
            continue
        if val <= 0:
            continue
        fracs[key] = val
        total += val
    if total <= 0:
        return {}
    return {key: fracs[key] / total for key in fracs}


def _registry_subnet_row(netuid: int) -> Optional[Dict[str, Any]]:
    try:
        from internal.store import load_data

        registry = load_data("config/registry.json")
        if not isinstance(registry, dict):
            return None
        for row in registry.values():
            if not isinstance(row, dict):
                continue
            nu = row.get("netuid") if row.get("netuid") is not None else row.get("id")
            if nu is not None and int(nu) == int(netuid):
                return dict(row)
    except Exception:
        return None
    return None


def _judge_scores_from_subnet_result(result: Dict[str, Any]) -> Dict[str, Any]:
    scores: Dict[str, Any] = {}
    for key in _JUDGE_KEYS:
        block = result.get(key)
        if not isinstance(block, dict):
            continue
        conf = block.get("confidence")
        if conf is None:
            continue
        scores[key] = {"confidence": conf}
    return scores


def enrich_active_subnet_fields(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Merge registry indicators into pick/candidate subnet for instrument SSR."""
    if not isinstance(payload, dict):
        return {}
    out = dict(payload)
    for block_key in ("pick", "candidate"):
        block = out.get(block_key)
        if not isinstance(block, dict):
            continue
        sn = block.get("subnet") if isinstance(block.get("subnet"), dict) else {}
        netuid = sn.get("netuid") or block.get("netuid")
        if netuid is None:
            continue
        try:
            netuid_i = int(netuid)
        except (TypeError, ValueError):
            continue
        row = _registry_subnet_row(netuid_i)
        if not row:
            continue
        merged_subnet = {**row, **sn}
        out[block_key] = {**block, "subnet": merged_subnet}
    return out


def attach_focus_judge_scores_to_daily_pick(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Score focus subnet only when creation scores are missing from disk."""
    if not isinstance(payload, dict):
        return {}
    signals = judge_signals_from_pick(payload)
    if any(signals.get(key) is not None for key in _JUDGE_KEYS):
        return payload
    active = payload.get("pick") or payload.get("candidate")
    if not isinstance(active, dict):
        return payload
    sn = active.get("subnet") if isinstance(active.get("subnet"), dict) else {}
    netuid = sn.get("netuid") or active.get("netuid")
    if netuid is None:
        return payload
    try:
        netuid_i = int(netuid)
    except (TypeError, ValueError):
        return payload
    subnet_row = _registry_subnet_row(netuid_i) or dict(sn)
    subnet_row.setdefault("netuid", netuid_i)
    try:
        from internal.judges.subnet_judges import score_subnet

        result = score_subnet(netuid_i, subnet_row)
    except Exception:
        return payload
    if not isinstance(result, dict):
        return payload
    scores = _judge_scores_from_subnet_result(result)
    if not scores:
        return payload
    out = dict(payload)
    for block_key in ("pick", "candidate"):
        block = out.get(block_key)
        if not isinstance(block, dict):
            continue
        existing = block.get("judge_scores_at_creation")
        if isinstance(existing, dict) and existing:
            continue
        out[block_key] = {**block, "judge_scores_at_creation": scores}
    return out


def weighted_verdict_pct(
    weights: Dict[str, float],
    signals: Dict[str, Optional[float]],
) -> Optional[float]:
    """Σ(weight_j × signal_j_pct) with normalized trust weights."""
    fracs = _judge_weight_fractions(weights)
    if not fracs:
        return None
    total = 0.0
    used = False
    for key, frac in fracs.items():
        s = signals.get(key)
        if s is None:
            continue
        total += frac * float(s)
        used = True
    if not used:
        return None
    return round(total, 1)


def format_gauge_pct(val: Optional[float]) -> str:
    if val is None:
        return "—"
    if abs(val - round(val)) < 0.05:
        return f"{int(round(val))}%"
    return f"{val:.1f}%"


def gauge_attr(val: Optional[float]) -> Optional[str]:
    if val is None:
        return None
    if abs(val - round(val)) < 0.05:
        return str(int(round(val)))
    return f"{val:.1f}"


def gauge_pct_for_view(
    payload: Dict[str, Any],
    weights: Dict[str, float],
) -> Optional[float]:
    signals = judge_signals_from_pick(payload)
    weighted = weighted_verdict_pct(weights, signals)
    if weighted is not None:
        return weighted
    raw = conviction_pct(payload)
    if raw is None:
        return None
    return round(raw, 1)


def synced_at_iso(payload: Dict[str, Any]) -> Optional[str]:
    pick = payload if isinstance(payload, dict) else {}
    meta = pick.get("_meta") or {}
    for source in (pick, meta):
        for key in ("timestamp_utc", "generated_at"):
            val = source.get(key)
            if val:
                return str(val)
    return None


def subnet_label(payload: Dict[str, Any]) -> str:
    active = payload.get("pick") or payload.get("candidate")
    if not active:
        act = str(payload.get("action") or "HOLD").upper()
        if (
            not payload.get("pick")
            and act == "HOLD"
            and payload.get("desk_candidate")
            and payload.get("hero_spotlight_blocked")
        ):
            return "Council held"
        if (
            not payload.get("pick")
            and act == "HOLD"
            and payload.get("hero_spotlight_pending")
        ):
            return "Awaiting near call"
        return "Awaiting subnet"
    subnet = active.get("subnet") if isinstance(active.get("subnet"), dict) else {}
    name = str(subnet.get("name") or "").strip()
    netuid = subnet.get("netuid")
    if netuid is None:
        base = name or "—"
    else:
        sn_prefix = f"SN{netuid}"
        if not name or name.upper() == sn_prefix.upper() or re.match(r"^SN\d+$", name, re.I):
            base = sn_prefix
        else:
            base = f"{sn_prefix} · {name}"
    act = str(payload.get("action") or "HOLD").upper()
    if not payload.get("pick") and payload.get("candidate") and act == "HOLD":
        prefix = (
            "Near call · "
            if str(payload.get("hero_spotlight_source") or "").lower()
            in ("judge_long", "weighing_lead")
            else "Closest · "
        )
        return f"{prefix}{base}"
    return base


def subnet_label_title(payload: Dict[str, Any]) -> Optional[str]:
    """Plain-English tooltip for hero masthead — closest vs published call."""
    if not isinstance(payload, dict):
        return None
    act = str(payload.get("action") or "HOLD").upper()
    if payload.get("pick"):
        return "Today's published council long call."
    if not payload.get("pick") and payload.get("candidate") and act == "HOLD":
        if str(payload.get("hero_spotlight_source") or "").lower() in (
            "judge_long",
            "weighing_lead",
        ):
            return (
                "Top name on today's weighing desk — not a published long. "
                "Council held because the expert tail had a directional conflict."
            )
        return (
            "Closest name on today's desk — not a published long. "
            "Council held because conviction or direction did not clear the gate."
        )
    if (
        not payload.get("pick")
        and act == "HOLD"
        and payload.get("desk_candidate")
        and payload.get("hero_spotlight_blocked")
    ):
        return (
            "Council held on a directional conflict — no weighing alternative cleared "
            "the spotlight bar for today's hero."
        )
    return None


def hold_reason_line(payload: Dict[str, Any]) -> Optional[str]:
    """Plain-English publish blocker for HOLD / degraded (shown under council hero)."""
    if not isinstance(payload, dict):
        return None
    if payload.get("pick"):
        return None
    act = str(payload.get("action") or "HOLD").upper()
    if act not in ("HOLD", "NONE", ""):
        return None
    line: Optional[str] = None
    raw_reason = payload.get("reason")
    if raw_reason:
        line = str(raw_reason).strip()
    if not line:
        brief = payload.get("brief")
        if isinstance(brief, dict) and brief.get("trigger"):
            line = str(brief["trigger"]).strip()
    if not line and str(payload.get("status") or "").lower() == "degraded":
        line = str(payload.get("detail") or "Worker volume temporarily unavailable").strip()
    if not line:
        return None
    # When directional guard fired, show the weighted signal net so users can audit the block.
    if "directional" in line.lower():
        active = payload.get("candidate") if isinstance(payload.get("candidate"), dict) else {}
        if not active and isinstance(payload.get("desk_candidate"), dict):
            active = payload["desk_candidate"]
        si = active.get("signal_impact") if isinstance(active.get("signal_impact"), dict) else {}
        net = si.get("net_predicted_pct")
        if net is not None:
            try:
                line = f"{line} · council signal net {float(net):+.2f}%"
            except (TypeError, ValueError):
                pass
    return line


_EQUAL_WEIGHT_SPREAD = 0.015  # normalized fractions (~1.5pp)


def _format_judge_weight_pct(weights: Dict[str, float], key: str) -> str:
    """Trust-weight share for verdict blend — not the judge's signal score."""
    fracs = _judge_weight_fractions(weights)
    if key not in fracs:
        return "—"
    vals = list(fracs.values())
    if len(vals) >= 2 and max(vals) - min(vals) < _EQUAL_WEIGHT_SPREAD:
        return "Equal weight"
    pct = fracs[key] * 100.0
    if abs(pct - round(pct)) < 0.05:
        return f"{int(round(pct))}%"
    return f"{pct:.1f}%"


def _judge_agreement_labels(signals: Dict[str, Optional[float]]) -> Dict[str, str]:
    """Consensus/dissent from the three judge signal scores already on the pick."""
    vals: List[float] = []
    for key in _JUDGE_KEYS:
        raw = signals.get(key)
        if raw is None:
            continue
        try:
            vals.append(float(raw))
        except (TypeError, ValueError):
            continue
    if len(vals) < 2:
        return {"consensus": "—", "dissent": "—"}

    spread = max(vals) - min(vals)
    if spread <= 10:
        consensus = "High agreement"
    elif spread <= 25:
        consensus = "Moderate agreement"
    else:
        consensus = "Low agreement"

    if spread < 1:
        dissent = "Unanimous"
    elif spread >= 30:
        dissent = f"High dissent · {spread:.0f} pts"
    else:
        dissent = f"{spread:.0f} pt spread"

    return {"consensus": consensus, "dissent": dissent}


def _format_signal_pct(val: Optional[float]) -> str:
    if val is None:
        return "—"
    if abs(val - round(val)) < 0.05:
        return f"{int(round(val))}%"
    return f"{val:.1f}%"


def _delta_arrow(delta: Optional[float]) -> str:
    if delta is None:
        return "·"
    if delta > 0.0005:
        return "▲"
    if delta < -0.0005:
        return "▼"
    return "·"


def _decision_log_panel(
    payload: Dict[str, Any],
    kind: str,
    gauge: Optional[float],
    signals: Optional[Dict[str, Optional[float]]] = None,
) -> Dict[str, Any]:
    active = payload.get("pick") or payload.get("candidate") or {}
    agreement = _judge_agreement_labels(signals or {})

    consensus_str = agreement["consensus"]
    if consensus_str == "—":
        consensus = active.get("consensus_score")
        if consensus is not None:
            try:
                cval = float(consensus)
                consensus_str = f"{cval * 100:.0f}%" if cval <= 1 else f"{cval:.0f}%"
            except (TypeError, ValueError):
                consensus_str = "—"

    brain = (
        active.get("brain_recommendation")
        or active.get("recommended_action")
        or payload.get("brain_recommendation")
    )
    if isinstance(brain, dict):
        brain = brain.get("action") or brain.get("recommended_action")
    brain_str = str(brain).upper() if brain else "—"
    if brain_str == "—":
        fallback = payload.get("action") or active.get("action")
        if fallback:
            brain_str = str(fallback).upper()
            if brain_str == "BUY":
                brain_str = "LONG"

    dissent_str = agreement["dissent"]
    if dissent_str == "—":
        dissenters = payload.get("dissenters")
        if not isinstance(dissenters, list):
            dissenters = active.get("dissenters")
        if isinstance(dissenters, list) and dissenters:
            dissent_str = ", ".join(str(d) for d in dissenters)
        else:
            dissent_str = "Unanimous" if payload.get("council_unanimous") else "—"

    return {
        "verdict_kind": kind.upper(),
        "confidence": format_gauge_pct(gauge),
        "consensus": consensus_str,
        "brain": brain_str,
        "dissent": dissent_str,
    }


def _accuracy_ledger_panel(stats: Dict[str, Any]) -> Dict[str, Any]:
    tb = stats.get("trust_banner") or {}
    graded = int(tb.get("graded") or 0)
    correct = int(tb.get("correct") or 0)
    wrong = int(tb.get("wrong") or 0)
    under_review = bool(tb.get("accuracy_under_review"))
    win_rate = None
    if under_review:
        win_rate = None
    elif tb.get("ready") and tb.get("accuracy") is not None:
        win_rate = round(float(tb["accuracy"]) * 100, 1)
    elif graded > 0 and correct + wrong > 0:
        win_rate = round(correct / (correct + wrong) * 100, 1)
    council_last5 = stats.get("council_last5")
    last5 = None
    if isinstance(council_last5, list) and len(council_last5) == 5:
        last5 = council_last5
    return {
        "graded": graded,
        "correct": correct,
        "wrong": wrong,
        "win_rate": UNDER_REVIEW_DISPLAY if under_review else (f"{win_rate:.1f}%" if win_rate is not None else "—"),
        "sub": tb.get("headline") or tb.get("message") or "Building sample",
        "ready": bool(tb.get("ready")),
        "last5": last5,
    }


def _acc_display(tb: Dict[str, Any]) -> tuple[str, Optional[float]]:
    """Honest accuracy — never paint 0% when nothing has been graded."""
    if not isinstance(tb, dict):
        return "—", 0.0
    if tb.get("accuracy_under_review"):
        return UNDER_REVIEW_DISPLAY, None
    if tb.get("ready") and tb.get("accuracy") is not None:
        try:
            pct = round(float(tb["accuracy"]) * 100, 1)
            return format_gauge_pct(pct), max(0.0, min(100.0, pct))
        except (TypeError, ValueError):
            pass
    graded = int(tb.get("graded") or 0)
    correct = int(tb.get("correct") or 0)
    wrong = int(tb.get("wrong") or 0)
    if graded > 0 and correct + wrong > 0:
        pct = round(correct / (correct + wrong) * 100, 1)
        return format_gauge_pct(pct), max(0.0, min(100.0, pct))
    return "—", 0.0


def _pick_block(payload: Dict[str, Any]) -> Dict[str, Any]:
    active = payload.get("pick") or payload.get("candidate")
    return active if isinstance(active, dict) else {}


def _instrument_panel(
    payload: Dict[str, Any],
    stats: Dict[str, Any],
    signals: Dict[str, Optional[float]],
) -> Dict[str, Any]:
    """Council Instrument cells — SSR so boxes aren't empty while JS fetches."""
    tb = stats.get("trust_banner") or {}
    acc_txt, acc_pct = _acc_display(tb)

    deltas = stats.get("judge_weight_deltas") or {}
    signed = 0.0
    have_delta = False
    if isinstance(deltas, dict):
        for key in _JUDGE_KEYS:
            try:
                signed += float(deltas[key])
                have_delta = True
            except (TypeError, ValueError, KeyError):
                continue
    if have_delta and abs(signed) >= 0.0005:
        signal_txt = f"{signed:+.2f}"
        signal_arrow = "up" if signed >= 0 else "down"
    else:
        signal_txt = "·"
        signal_arrow = ""

    active = _pick_block(payload)
    tags = active.get("scenario_tags") if isinstance(active.get("scenario_tags"), dict) else {}
    rsi_txt = "—"
    rsi_arrow = ""
    raw_rsi = tags.get("rsi")
    sn = active.get("subnet") if isinstance(active.get("subnet"), dict) else {}
    for candidate in (sn.get("rsi"), active.get("rsi")):
        if candidate is None:
            continue
        try:
            rsi_n = float(candidate)
            rsi_txt = str(int(round(rsi_n)))
            rsi_arrow = "up" if rsi_n >= 50 else "down"
            break
        except (TypeError, ValueError):
            continue
    if rsi_txt == "—" and raw_rsi:
        rsi_txt = str(raw_rsi).replace("_", " ").upper()

    stoch_txt = "—"
    stoch_arrow = ""
    contrib = active.get("signal_contributions") if isinstance(active.get("signal_contributions"), dict) else {}
    stoch_c = contrib.get("stochastic_reversal") if isinstance(contrib, dict) else None
    stoch_n = None
    if isinstance(stoch_c, dict) and stoch_c.get("score") is not None:
        try:
            stoch_n = float(stoch_c["score"])
            if stoch_n <= 1:
                stoch_n *= 100
        except (TypeError, ValueError):
            stoch_n = None
    for candidate in (sn.get("stochastic_k"), sn.get("stoch"), stoch_n):
        if candidate is None:
            continue
        try:
            val = float(candidate)
            stoch_txt = str(int(round(val)))
            stoch_arrow = "up" if val >= 50 else "down"
            break
        except (TypeError, ValueError):
            continue

    d7_txt = "—"
    d7_arrow = ""
    d7 = None
    hv = payload.get("horizon_views") if isinstance(payload.get("horizon_views"), dict) else {}
    views = hv.get("views") if isinstance(hv.get("views"), dict) else {}
    view7 = views.get("7d") if isinstance(views.get("7d"), dict) else {}
    for candidate in (
        sn.get("price_change_7d"),
        sn.get("change_7d"),
        active.get("price_change_7d"),
        view7.get("pct_7d"),
    ):
        if candidate is None:
            continue
        try:
            d7 = float(candidate)
            break
        except (TypeError, ValueError):
            continue
    if d7 is not None:
        d7_txt = f"{d7:+.1f}%"
        d7_arrow = "up" if d7 >= 0 else "down"

    vals: List[float] = []
    for key in _JUDGE_KEYS:
        raw = signals.get(key)
        if raw is None:
            continue
        try:
            vals.append(float(raw))
        except (TypeError, ValueError):
            continue
    if len(vals) >= 2:
        spread = max(vals) - min(vals)
        var_txt = f"{spread:.0f} pt"
        var_pct = max(0.0, min(100.0, 100.0 - spread))
    else:
        var_txt = "—"
        var_pct = 0.0

    acc_arrow = ""
    if acc_txt != "—" and acc_pct is not None:
        acc_arrow = "up" if acc_pct >= 50 else "down"

    return {
        "avg_acc": acc_txt,
        "avg_acc_pct": acc_pct,
        "avg_acc_arrow": acc_arrow,
        "win_rate": acc_txt,
        "win_rate_pct": acc_pct,
        "win_rate_arrow": acc_arrow,
        "signal": signal_txt,
        "signal_arrow": signal_arrow,
        "rsi": rsi_txt,
        "rsi_arrow": rsi_arrow,
        "stoch": stoch_txt,
        "stoch_arrow": stoch_arrow,
        "d7": d7_txt,
        "d7_arrow": d7_arrow,
        "variance": var_txt,
        "variance_pct": var_pct,
    }


def _jury_move_panel(stats: Dict[str, Any]) -> List[Dict[str, Any]]:
    deltas = stats.get("judge_weight_deltas") or {}
    rows: List[Dict[str, Any]] = []
    for key, label in (("oracle", "ORACLE"), ("echo", "ECHO"), ("pulse", "PULSE")):
        delta = deltas.get(key) if isinstance(deltas, dict) else None
        try:
            delta_f = float(delta) if delta is not None else None
        except (TypeError, ValueError):
            delta_f = None
        rows.append(
            {
                "key": key,
                "label": label,
                "arrow": _delta_arrow(delta_f),
                "delta": f"{delta_f:+.3f}" if delta_f is not None else "—",
            }
        )
    return rows


def _fixture_daily_pick(state: str) -> Dict[str, Any]:
    today = datetime.now(timezone.utc).date().isoformat()
    if state == "sealed":
        return {
            "status": "ok",
            "date": today,
            "action": "LONG",
            "generated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "pick": {
                "subnet": {"netuid": 14, "name": "TaoHash", "symbol": "TH", "price_change_7d": 8.1},
                "final_confidence": 0.71,
                "audit": {"approved": True},
                "action": "LONG",
                "scenario_tags": {"rsi": "neutral"},
                "signal_contributions": {"stochastic_reversal": {"score": 0.71}},
                "judge_scores_at_creation": {
                    "oracle": {"confidence": 0.72},
                    "echo": {"confidence": 0.70},
                    "pulse": {"confidence": 0.71},
                },
            },
            "candidate": None,
        }
    if state == "gated":
        return {
            "status": "ok",
            "date": today,
            "action": "HOLD",
            "pick": None,
            "candidate": {
                "subnet": {"netuid": 99, "name": "SN99", "symbol": "T99", "price_change_7d": -2.4},
                "final_confidence": 0.34,
                "action": "LONG",
                "scenario_tags": {"rsi": "neutral"},
                "signal_contributions": {"stochastic_reversal": {"score": 0.32}},
                "judge_scores_at_creation": {
                    "oracle": {"confidence": 0.36},
                    "echo": {"confidence": 0.32},
                    "pulse": {"confidence": 0.32},
                },
            },
        }
    if state == "forming":
        return {"status": "pending", "date": today, "action": "HOLD", "pick": None, "candidate": None}
    return {"status": "timeout", "date": today, "action": "HOLD", "pick": None, "candidate": None}


def _fixture_learning_stats(state: str) -> Dict[str, Any]:
    weights = {"oracle": 0.40, "echo": 0.30, "pulse": 0.30}
    if state == "sealed":
        trust = {
            "ready": True,
            "graded": 443,
            "correct": 139,
            "wrong": 304,
            "accuracy": 0.314,
            "headline": "Last 443 graded: 31% directionally right",
            "message": None,
        }
        return {
            "judge_weights": weights,
            "judge_weight_deltas": {"oracle": 0.02, "echo": -0.01, "pulse": 0.0},
            "judge_last5": {
                "oracle": [True, True, None, True, False],
                "echo": [True, False, True, True, False],
                "pulse": [None, True, True, True, True],
            },
            "council_last5": [True, True, True, False, False],
            "trust_banner": trust,
        }
    if state == "gated":
        return {
            "judge_weights": weights,
            "judge_weight_deltas": {"pulse": -0.02},
            "trust_banner": {
                "ready": False,
                "graded": 12,
                "correct": 4,
                "wrong": 8,
                "accuracy": None,
                "headline": None,
                "message": "Not enough graded picks yet (12/30)",
            },
        }
    return {
        "judge_weights": weights,
        "trust_banner": {
            "ready": False,
            "graded": 0,
            "correct": 0,
            "wrong": 0,
            "accuracy": None,
            "headline": None,
            "message": "Not enough graded picks yet (0/30)",
        },
    }


def build_tribunal_view(
    daily_pick: Dict[str, Any],
    learning_stats: Dict[str, Any],
) -> Dict[str, Any]:
    """Build tribunal hero template context from live or fixture data."""
    pick = daily_pick if isinstance(daily_pick, dict) else {}
    stats = learning_stats if isinstance(learning_stats, dict) else {}
    kind = verdict_kind(pick)
    weights = stats.get("judge_weights") or {}
    signals = judge_signals_from_pick(pick)
    gauge = gauge_pct_for_view(pick, weights) if kind not in ("forming", "cold") else None
    judge_last5 = stats.get("judge_last5")
    judges: List[Dict[str, Any]] = []
    for key, label in (("oracle", "ORACLE"), ("echo", "ECHO"), ("pulse", "PULSE")):
        w = weights.get(key)
        last5 = None
        if isinstance(judge_last5, dict):
            last5 = judge_last5.get(key)
        judges.append(
            {
                "key": key,
                "label": label,
                "weight_pct": _format_judge_weight_pct(weights, key),
                "signal_pct": _format_signal_pct(signals.get(key)),
                "last5": last5 if isinstance(last5, list) and len(last5) == 5 else None,
            }
        )

    gate_label, action_label = verdict_pills(pick, kind)
    brief = pick.get("brief") if isinstance(pick.get("brief"), dict) else {}
    brief_move = brief.get("move")
    headline = center_label(pick, kind)
    if brief_move and kind != "sealed":
        headline = str(brief_move)
    elif gauge is not None:
        headline = f"{headline} — {format_gauge_pct(gauge)} conviction"

    epoch_raw = pick.get("epoch") or pick.get("bittensor_epoch")
    epoch_label = str(epoch_raw) if epoch_raw is not None else None

    return {
        "verdict_kind": kind,
        "conviction_temp": conviction_temp(kind, gauge),
        "subnet_label": subnet_label(pick),
        "subnet_label_title": subnet_label_title(pick),
        "hold_reason": hold_reason_line(pick),
        "center_label": center_label(pick, kind),
        "gate_label": gate_label,
        "action_label": action_label,
        "epoch_label": epoch_label,
        "conviction_pct": gauge,
        "gauge_display": format_gauge_pct(gauge),
        "gauge_attr": gauge_attr(gauge),
        "synced_at": synced_at_iso(pick),
        "judges": judges,
        "weight_fracs": _judge_weight_fractions(weights),
        "instrument": _instrument_panel(pick, stats, signals),
        "panels": {
            "decision_log": _decision_log_panel(pick, kind, gauge, signals),
            "accuracy_ledger": _accuracy_ledger_panel(stats),
            "jury_move": _jury_move_panel(stats),
        },
        "headline": headline,
        "daily_pick": pick,
        "learning_stats": stats,
    }


def build_tribunal_hero_preview_context(request: Request) -> Dict[str, Any]:
    """Full SSR context for /preview/tribunal."""
    state = str(request.query_params.get("state") or "gated").lower()
    if state not in _VALID_STATES:
        state = "gated"

    daily_pick = _fixture_daily_pick(state)
    learning_stats = _fixture_learning_stats(state)

    return {
        "request": request,
        "public_base_url": str(request.base_url).rstrip("/"),
        "preview_mode": True,
        "preview_state": state,
        "tribunal": build_tribunal_view(daily_pick, learning_stats),
    }
