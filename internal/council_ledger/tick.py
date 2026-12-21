"""Daily tick orchestration: resolve → pure score → commit → drain (PR-C1)."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from internal.council.publish_gate import hold_kind_for, hold_reason_for, is_live_feed
from internal.council_ledger.outbox import drain_outbox_events
from internal.council_ledger.paths import council_db_path
from internal.council_ledger.scorer import score_universe_pure, select_daily_decision_pure
from internal.council_ledger.snapshot import resolve_scoring_snapshot
from internal.council_ledger.store import (
    CouncilLedgerWriter,
    build_provenance_from_snapshot,
    decision_audit_from_pure,
)
from internal.owner_guard import owner_guard_reason
from internal.subnets.impact import impact_profile

logger = logging.getLogger(__name__)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _coerce_signal_impact(raw: Any) -> float:
    if isinstance(raw, dict):
        for key in ("contribution", "score"):
            val = raw.get(key)
            if val is not None:
                return float(val)
        return 0.0
    if raw is None:
        return 0.0
    return float(raw)


def _signals_for_scored_row(
    row: Dict[str, Any],
    impact: Dict[str, Any],
    contrib: Dict[str, Any],
) -> List[Dict[str, Any]]:
    if isinstance(impact.get("active_signals"), dict):
        return [
            {"signal": k, "impact": _coerce_signal_impact(v)}
            for k, v in impact["active_signals"].items()
        ]
    names = contrib.get("active_signals")
    if isinstance(names, list) and names:
        sc = contrib.get("signal_contributions")
        if not isinstance(sc, dict):
            sc = {}
        return [
            {"signal": str(name), "impact": _coerce_signal_impact(sc.get(name))}
            for name in names
            if name
        ]
    return []


def _scored_rows_for_store(pure_rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for row in pure_rows:
        impact = row.get("signal_impact") if isinstance(row.get("signal_impact"), dict) else {}
        contrib = row.get("expert_contributions") if isinstance(row.get("expert_contributions"), dict) else {}
        out.append(
            {
                "netuid": int(row["netuid"]),
                "is_tradable": bool(row.get("is_tradable", True)),
                "expert_hype": contrib.get("hype"),
                "expert_flow": contrib.get("quant"),
                "expert_technical": contrib.get("technical"),
                "expert_social": contrib.get("dark_horse"),
                "value_boost": row.get("value_boost"),
                "flow_boost": row.get("flow_boost"),
                "size_tilt": row.get("size_tilt"),
                "memory_adj": row.get("memory_adj"),
                "pump_overlay_delta": row.get("pump_overlay_delta"),
                "recovery_adj": row.get("recovery_adj"),
                "total_score": row.get("total_score"),
                "net_direction": impact.get("net_direction"),
                "volume_24h": row.get("volume_24h"),
                "inputs": dict(row),
                "signals": _signals_for_scored_row(row, impact, contrib),
            }
        )
    return out


def _commit_allows_outbox_drain(commit: Any) -> bool:
    if owner_guard_reason() is not None:
        return False
    if commit.ok:
        return True
    return commit.outcome == "refused_terminal"


def _drain_ledger_outbox(writer: CouncilLedgerWriter, commit: Any) -> None:
    if not _commit_allows_outbox_drain(commit):
        return
    try:
        drain_outbox_events(writer)
    except Exception as exc:
        logger.warning("ledger outbox drain failed: %s", exc)


def _finalize_tick_payload(commit: Any, *, row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    payload = row if commit.ok else None
    if commit.outcome == "refused_terminal":
        try:
            from internal.council import daily_pick_engine as dpe

            kind_loaded, records, _err = dpe._load_checked()
            if kind_loaded not in dpe._UNREADABLE_KINDS:
                existing = dpe._find_today(records, str(row.get("date") or "") or None)
                if existing is not None and not existing.get("scheduler_hold"):
                    payload = existing
        except Exception as exc:
            logger.debug("ledger refused_terminal reload skipped: %s", exc)
        if payload is None:
            payload = {**row, "refused_terminal": True}
    return payload


def _winning_full_subnet(
    snapshot: Any,
    subnets: List[Dict[str, Any]],
    slim: Dict[str, Any],
) -> Dict[str, Any]:
    netuid = slim.get("netuid") if isinstance(slim, dict) else None
    try:
        want = int(netuid) if netuid is not None else None
    except (TypeError, ValueError):
        want = None
    if want is not None:
        for src in (list(getattr(snapshot, "subnets", None) or []), list(subnets or [])):
            for row in src:
                if not isinstance(row, dict):
                    continue
                try:
                    if int(row.get("netuid") or 0) == want:
                        return row
                except (TypeError, ValueError):
                    continue
    return slim if isinstance(slim, dict) else {}


def _enrich_outbox_prediction(
    pred: Dict[str, Any],
    *,
    pure_decision: Dict[str, Any],
    snapshot: Any,
    full_subnet: Dict[str, Any],
    pick_date: str,
    as_of: str,
    shadow: bool,
) -> Dict[str, Any]:
    # circular: tracker/portfolios → pick_scheduler → tick
    from internal.council.expert_display import canonical_expert_contributions
    from internal.judges.tracker import evaluate_prediction
    from internal.learning.prediction_loop import _subnet_snapshot

    out = dict(pred)
    out["pick_date"] = pick_date
    out["horizon_type"] = "day"
    if as_of:
        out["created_at"] = as_of
    weights = dict(getattr(snapshot, "weights_raw", None) or {})
    out["weights_at_creation"] = weights
    out["signal_impact"] = pure_decision.get("signal_impact")
    out["pick_score"] = pure_decision.get("score")
    out["pick_confidence"] = pure_decision.get(
        "final_confidence", pure_decision.get("confidence")
    )
    out["subnet_snapshot"] = _subnet_snapshot(full_subnet) if isinstance(full_subnet, dict) else {}
    nested_pred = pure_decision.get("prediction") if isinstance(pure_decision.get("prediction"), dict) else {}
    out["magnitude_source"] = nested_pred.get("magnitude_source") or "preattached"
    scores = canonical_expert_contributions(pure_decision.get("expert_contributions"))
    if scores:
        out["experts_involved"] = [
            name for name, _ in sorted(scores.items(), key=lambda r: (-r[1], r[0]))
        ][:3]
    out["learning_state_at_creation"] = {
        "council_weights": weights,
        "impact_strength": getattr(snapshot, "impact_strength", None),
    }
    if isinstance(full_subnet, dict) and full_subnet:
        try:
            impact = impact_profile(
                full_subnet, strength=getattr(snapshot, "impact_strength", None)
            )
        except Exception:
            impact = {}
        if impact:
            out["market_impact"] = impact
            out["impact_tier"] = impact.get("tier")
            strength = impact.get("strength")
            if strength is None:
                strength = getattr(snapshot, "impact_strength", None)
            if strength is not None:
                strength = float(strength)
                out["impact_strength"] = strength
                out["impact_strength_at_creation"] = strength
            out["learning_state_at_creation"]["impact_tier"] = out.get("impact_tier")
    if shadow:
        out["shadow"] = True
        out["counterfactual"] = True
        out["shadow_reason"] = "hold_near_call"
        out["pick_source"] = "council_shadow"
        out["action"] = "hold"
        out["status"] = "pending"
    else:
        out["pick_source"] = "council"
    try:
        judge = evaluate_prediction(
            out,
            signal_impact=out.get("signal_impact") if isinstance(out.get("signal_impact"), dict) else None,
            subnet=full_subnet if isinstance(full_subnet, dict) else None,
            expert_weights=weights or None,
        )
        if judge:
            out["judge_scores_at_creation"] = judge
    except Exception as exc:
        logger.warning("outbox judge evaluation failed: %s", exc)
    return out


def _daily_pick_row(
    *,
    pick_date: str,
    started: str,
    action: str,
    pure_pick: Optional[Dict[str, Any]],
    market_context: Dict[str, Any],
    feed_source: Optional[str],
    subnets: Optional[List[Dict[str, Any]]] = None,
    reason: Optional[str] = None,
    hold_kind: Optional[str] = None,
) -> Dict[str, Any]:
    from internal.council.scenario_memory import classify_regime
    from internal.council.rotation_tracker import get_rotation_summary

    stored_pick = pure_pick if action.lower() in ("long", "buy") else None
    candidate = pure_pick if action.upper() == "HOLD" and is_live_feed(feed_source) else None
    return {
        "status": "ok",
        "date": pick_date,
        "timestamp_utc": _now_iso(),
        "action": action,
        "reason": reason,
        "pick": stored_pick,
        "candidate": candidate,
        "hold_kind": hold_kind,
        "feed_source": (str(feed_source or "").strip().lower() or None),
        "market_context": market_context,
        "build_started_at": started,
        "regime": classify_regime(market_context),
        "rotation_summary": get_rotation_summary(list(subnets or [])),
    }


def run_daily_ledger_tick(
    subnets: List[Dict[str, Any]],
    market_context: Dict[str, Any],
    *,
    feed_source: Optional[str] = None,
    is_cancelled: Optional[Callable[[], bool]] = None,
    as_of: Optional[str] = None,
) -> Dict[str, Any]:
    """Return scheduler payload dict compatible with legacy ``get_or_create_today_pick``."""
    started = as_of or _now_iso()
    pick_date = started[:10]
    as_of_val = started
    attempt_id = str(uuid.uuid4())
    meta = {
        "feed_source_raw": feed_source,
        "market_context": {**market_context, "_subnets": subnets},
        "snapshot_status": market_context.get("snapshot_status", "ok"),
        "snapshot_degraded": bool(market_context.get("snapshot_degraded")),
        "_universe_snapshot_read": True,
    }
    snapshot = resolve_scoring_snapshot(list(subnets or []), meta, as_of=as_of_val)

    with CouncilLedgerWriter(council_db_path()) as writer:
        return _run_daily_ledger_tick_with_writer(
            writer,
            snapshot=snapshot,
            pick_date=pick_date,
            started=started,
            as_of_val=as_of_val,
            attempt_id=attempt_id,
            subnets=subnets,
            market_context=market_context,
            feed_source=feed_source,
            is_cancelled=is_cancelled,
        )


def _run_daily_ledger_tick_with_writer(
    writer: CouncilLedgerWriter,
    *,
    snapshot: Any,
    pick_date: str,
    started: str,
    as_of_val: str,
    attempt_id: str,
    subnets: List[Dict[str, Any]],
    market_context: Dict[str, Any],
    feed_source: Optional[str],
    is_cancelled: Optional[Callable[[], bool]],
) -> Optional[Dict[str, Any]]:
    cancel_latched = False

    def _cancelled() -> bool:
        nonlocal cancel_latched
        if not cancel_latched and callable(is_cancelled) and is_cancelled():
            cancel_latched = True
        return cancel_latched

    def _commit_and_drain(
        *,
        kind: str,
        row: Dict[str, Any],
        scored_rows: List[Dict[str, Any]],
        audit_source: Dict[str, Any],
        netuid: Optional[int] = None,
        prediction_id: Optional[str] = None,
        outbox_pred: Optional[Dict[str, Any]] = None,
        outbox_shadow: Optional[Dict[str, Any]] = None,
        horizon_hours: int = 24,
        cancel_fn: Optional[Callable[[], bool]] = None,
        warn_on_failure: bool = False,
    ) -> Optional[Dict[str, Any]]:
        commit = writer.commit_daily_build(
            attempt_id=attempt_id,
            pick_date_utc=pick_date,
            as_of=as_of_val,
            kind=kind,
            netuid=netuid,
            prediction_id=prediction_id,
            scored_rows=scored_rows,
            feed_source_raw=str(feed_source or ""),
            snapshot_status=snapshot.snapshot_status,
            snapshot_degraded=snapshot.snapshot_degraded,
            outbox_decision_row=row,
            outbox_prediction=outbox_pred,
            outbox_shadow_prediction=outbox_shadow,
            horizon_hours=horizon_hours,
            is_cancelled=cancel_fn,
            build_provenance=build_provenance_from_snapshot(snapshot),
            decision_audit=decision_audit_from_pure(audit_source, snapshot.publish_gate),
        )
        _drain_ledger_outbox(writer, commit)
        payload = _finalize_tick_payload(commit, row=row)
        if warn_on_failure and not commit.ok and payload is None:
            logger.warning("ledger commit failed outcome=%s error=%s", commit.outcome, commit.error)
        return payload

    def _record_cancelled() -> None:
        if owner_guard_reason() is None:
            writer.record_attempt_started(
                attempt_id=attempt_id,
                pick_date_utc=pick_date,
                feed_source_raw=str(feed_source or ""),
                snapshot_status=snapshot.snapshot_status,
                snapshot_degraded=snapshot.snapshot_degraded,
            )
            writer.finalize_attempt(attempt_id, outcome="cancelled")
        return None

    if not snapshot.subnets:
        row = _daily_pick_row(
            pick_date=pick_date,
            started=started,
            action="HOLD",
            pure_pick=None,
            market_context=dict(market_context),
            subnets=list(subnets or []),
            feed_source=feed_source,
            reason="No tradable subnets available" if subnets else "No subnets available",
            hold_kind="data",
        )
        return _commit_and_drain(
            kind="data_hold",
            row=row,
            scored_rows=[],
            audit_source={"confidence": 0.0, "blockers": ["no_tradable"]},
            cancel_fn=is_cancelled,
        )

    if _cancelled():
        return _record_cancelled()
    pure_rows = score_universe_pure(snapshot, is_cancelled=_cancelled)
    if _cancelled():
        return _record_cancelled()
    pure_decision = select_daily_decision_pure(snapshot, scored_universe=pure_rows)
    blockers = pure_decision.get("blockers") or []
    action = "HOLD" if blockers else str(pure_decision.get("action") or "HOLD")
    hold_kind = hold_kind_for(blockers) if blockers else None
    reason = hold_reason_for(pure_decision, blockers) if blockers else None
    kind = ("model_hold" if hold_kind != "data" else "data_hold") if action.upper() == "HOLD" else "published_long"

    netuid = prediction_id = outbox_pred = outbox_shadow = None
    if kind in ("published_long", "model_hold"):
        sn = pure_decision.get("subnet") if isinstance(pure_decision.get("subnet"), dict) else {}
        picked_netuid = int(sn.get("netuid") or 0) or None
        pred = pure_decision.get("prediction")
        full_sn = _winning_full_subnet(snapshot, subnets, sn)
        if kind == "published_long":
            netuid = picked_netuid
            prediction_id = str(uuid.uuid4())
            if isinstance(pred, dict):
                outbox_pred = _enrich_outbox_prediction(
                    {**pred, "id": prediction_id, "netuid": netuid},
                    pure_decision=pure_decision, snapshot=snapshot, full_subnet=full_sn,
                    pick_date=pick_date, as_of=as_of_val, shadow=False,
                )
        else:
            outbox_shadow = _enrich_outbox_prediction(
                {**(pred if isinstance(pred, dict) else {}), "id": str(uuid.uuid4()), "netuid": picked_netuid},
                pure_decision=pure_decision, snapshot=snapshot, full_subnet=full_sn,
                pick_date=pick_date, as_of=as_of_val, shadow=True,
            )

    row = _daily_pick_row(
        pick_date=pick_date,
        started=started,
        action=action,
        pure_pick=pure_decision,
        market_context=dict(market_context),
        subnets=list(snapshot.subnets or subnets or []),
        feed_source=feed_source,
        reason=reason,
        hold_kind=hold_kind,
    )
    return _commit_and_drain(
        kind=kind,
        row=row,
        scored_rows=_scored_rows_for_store(pure_rows),
        audit_source=pure_decision,
        netuid=netuid,
        prediction_id=prediction_id,
        outbox_pred=outbox_pred,
        outbox_shadow=outbox_shadow,
        horizon_hours=snapshot.day_horizon_hours,
        cancel_fn=_cancelled,
        warn_on_failure=True,
    )
