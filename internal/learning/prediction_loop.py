"""Close the learning loop: pick → prediction → resolver → weights → next pick.

Bridges Council picks, ``predictions.json``, judge paper portfolios, scenario
memory, and the Soul-Map / Mindmap trail so outcomes feed the next scoring pass.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
import uuid
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Dict, Optional

from internal.council.state_vector import build_prediction_statement
from internal.council.weights import load_weights
from internal.learning.predictions_store import PersistOutcome, append_prediction_result, has_pending_duplicate

logger = logging.getLogger(__name__)


class PickRecordKind(str, Enum):
    COMMITTED = "committed"
    SKIPPED = "skipped"
    INDETERMINATE = "indeterminate"


@dataclass(frozen=True)
class PickRecord:
    kind: PickRecordKind
    prediction: Optional[Dict[str, Any]] = None
    reason: Optional[str] = None

    @property
    def ledger_committed(self) -> bool:
        """True when this record's prediction row is in the ledger.

        Committed rows qualify. An indeterminate row qualifies only for
        positions_incomplete, because the row was written before the judge
        positions failed. ledger_indeterminate means the append outcome is
        unknown, so the row may not be there.
        """
        if self.kind is PickRecordKind.COMMITTED:
            return True
        return (
            self.kind is PickRecordKind.INDETERMINATE
            and self.reason == "positions_incomplete"
            and self.prediction is not None
        )


from internal.council.expert_display import (
    canonical_expert_contributions,
    dominant_expert_for_learning,
)

_COUNCIL_EXPERTS = frozenset({"quant", "hype", "dark_horse", "technical"})


def _dominant_expert(expert_contributions: Optional[Dict[str, Any]]) -> str:
    """Legacy wrapper — prefer signal-fired expert when pick-shaped data is available."""
    if isinstance(expert_contributions, dict) and any(
        k in expert_contributions for k in ("active_signals", "signal_impact", "subnet")
    ):
        return dominant_expert_for_learning(expert_contributions)
    if not isinstance(expert_contributions, dict) or not expert_contributions:
        return "quant"
    best_name = "quant"
    best_val = float("-inf")
    for name, raw in expert_contributions.items():
        if name not in _COUNCIL_EXPERTS:
            continue
        try:
            val = float(raw)
        except (TypeError, ValueError):
            continue
        if val > best_val:
            best_val = val
            best_name = str(name)
    if best_name in ("contrarian",):
        return "dark_horse"
    return best_name


def _subnet_snapshot(subnet: Dict[str, Any]) -> Dict[str, Any]:
    """Persist market context at creation for N4 backtest replay (N1 follow-up)."""
    snap = {
        k: subnet.get(k)
        for k in (
            "netuid",
            "name",
            "price_change_24h",
            "price_change_7d",
            "price_change_30d",
            "price",
            "apy",
            "emission",
            "volume",
            "social_mentions",
        )
        if subnet.get(k) is not None
    }
    try:
        from internal.analytics.market_drivers import market_driver_tags
        from internal.subnets.apy import subnet_apy_percent

        tags = market_driver_tags(subnet)
        snap.update(tags)
        apy = subnet_apy_percent(subnet)
        if apy is not None:
            snap["staking_yield_apy"] = apy
    except Exception:
        pass
    return snap


def _pump_phase_at_prediction(netuid: Any) -> Optional[str]:
    """Stamp ladder phase at pick time (pump learning step 0 — council path only)."""
    try:
        from internal.pump.state import load_state

        data = load_state()
        subnets = data.get("subnets") if isinstance(data.get("subnets"), dict) else {}
        entry = subnets.get(str(netuid)) or subnets.get(int(netuid))  # type: ignore[arg-type]
        if not isinstance(entry, dict):
            return None
        phase = entry.get("phase") or entry.get("current_phase")
        return str(phase).upper() if phase else None
    except Exception as exc:
        logger.debug("pump phase stamp skipped for SN%s: %s", netuid, exc)
        return None


def _pattern_at_prediction(netuid: Any) -> Optional[Dict[str, Any]]:
    """Stamp pump waveform pattern at pick time (PP-2)."""
    try:
        from internal.pump.pattern_ledger import pattern_payload

        payload = pattern_payload(netuid)
        cls = payload.get("pattern_class")
        if not cls or cls == "insufficient_data":
            return None
        return {
            "pattern_class": cls,
            "pattern_label": payload.get("pattern_label") or payload.get("waveform"),
            "shape_hash": payload.get("shape_hash"),
        }
    except Exception as exc:
        logger.debug("pump pattern stamp skipped for SN%s: %s", netuid, exc)
        return None


def _signal_impact_from_pick(pick: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    for key in ("signal_impact", "signals"):
        raw = pick.get(key)
        if isinstance(raw, dict) and (
            raw.get("net_predicted_pct") is not None or raw.get("impacts")
        ):
            return raw
    score = pick.get("score_payload") if isinstance(pick.get("score_payload"), dict) else None
    if score and isinstance(score.get("signal_impact"), dict):
        return score["signal_impact"]
    return None


def _predicted_pct_from_pick(pick: Dict[str, Any], subnet: Dict[str, Any]) -> tuple[float, str]:
    """Signal-derived move for new predictions (§17.S2) — never confidence×5 proxy.

    Returns ``(predicted_pct, magnitude_source)``.
    """
    si = _signal_impact_from_pick(pick)
    if isinstance(si, dict):
        raw = si.get("net_predicted_pct")
        try:
            if raw is not None and float(raw) != 0.0:
                return float(raw), "signal_impact"
        except (TypeError, ValueError):
            pass
        # Build net from impacts if present
        impacts = si.get("impacts")
        if isinstance(impacts, list) and impacts:
            net = 0.0
            for item in impacts:
                if not isinstance(item, dict):
                    continue
                try:
                    mag = abs(float(item.get("magnitude_pct") or 0))
                except (TypeError, ValueError):
                    continue
                direction = str(item.get("direction") or "").lower()
                if direction in {"bullish", "up"}:
                    net += mag
                elif direction in {"bearish", "down"}:
                    net -= mag
            if net != 0.0:
                try:
                    from internal.subnets.impact import scale_move_by_impact

                    return scale_move_by_impact(net, subnet), "signal_impact"
                except Exception:
                    return round(net, 4), "signal_impact"

    # Market momentum from subnet (price change + impact scale) — still not confidence
    try:
        change_24h = float(subnet.get("price_change_24h", 0) or 0)
    except (TypeError, ValueError):
        change_24h = 0.0
    action = str(pick.get("action") or "long").lower()
    direction = str(pick.get("direction") or "").lower()
    if direction not in {"up", "down"}:
        direction = "down" if action in {"short", "sell"} else "up"

    if abs(change_24h) >= 0.5:
        mag = max(0.5, abs(change_24h) * 0.5)
    else:
        mag = 1.0  # minimal market-based floor, not confidence-scaled
    signed = mag if direction == "up" else -mag
    try:
        from internal.subnets.impact import scale_move_by_impact

        return scale_move_by_impact(signed, subnet), "market_momentum"
    except Exception:
        return round(signed, 4), "market_momentum"


def record_pick(
    pick: Dict[str, Any],
    subnet: Dict[str, Any],
    *,
    horizon_type: str = "hour",
    market_context: Optional[Dict[str, Any]] = None,
    shadow: bool = False,
    predictions_path: Optional[str] = None,
    pick_date: Optional[str] = None,
) -> PickRecord:
    """Persist a Council pick as a pending prediction and open judge positions.

    When ``shadow=True`` (HOLD counterfactual), the row is gradeable for
    research but excluded from RF-2 trust stats and council weight nudges.

    ``pick_date`` (UTC ``YYYY-MM-DD``) is stamped on new day rows so a regen on
    the same day keeps the same day key. A ``horizon_type="day"`` call with no
    ``pick_date`` defaults to today's UTC date, so a caller that forgets the key
    (daily engine, heal, server) still gets the day-keyed row instead of being
    skipped by an older pending day row.

    Returns the stored prediction dict, or None when skipped (duplicate / invalid).
    """
    if not isinstance(pick, dict) or not isinstance(subnet, dict):
        return PickRecord(PickRecordKind.SKIPPED, reason="invalid_pick")

    netuid = subnet.get("netuid")
    if netuid is None:
        subnet_info = pick.get("subnet")
        if isinstance(subnet_info, dict):
            netuid = subnet_info.get("netuid")
    if netuid is None:
        return PickRecord(PickRecordKind.SKIPPED, reason="missing_netuid")
    try:
        from internal.subnets.tradable import is_tradable_subnet

        check = dict(subnet)
        check.setdefault("netuid", netuid)
        if not is_tradable_subnet(check):
            return PickRecord(PickRecordKind.SKIPPED, reason="untradable")
    except Exception:
        if int(netuid) <= 0:
            return PickRecord(PickRecordKind.SKIPPED, reason="untradable")

    # LEDGER-0: a day row with no explicit pick_date is today's day row. Default
    # it here (not at call sites) so the daily engine, heal, and server all get
    # the day-keyed row instead of being skipped by an older pending day row.
    if horizon_type == "day" and pick_date is None:
        pick_date = datetime.now(timezone.utc).date().isoformat()

    if has_pending_duplicate(
        netuid, horizon_type, shadow=shadow, path=predictions_path, pick_date=pick_date
    ):
        return PickRecord(PickRecordKind.SKIPPED, reason="duplicate")

    ref_price = float(subnet.get("price", 0) or 0)
    if ref_price <= 0:
        return PickRecord(PickRecordKind.SKIPPED, reason="invalid_price")

    expert = dominant_expert_for_learning(pick)
    expert_contributions = pick.get("expert_contributions") or {}
    existing_pred = pick.get("prediction") if isinstance(pick.get("prediction"), dict) else None
    magnitude_source = "preattached"
    if existing_pred and existing_pred.get("predicted_pct") is not None:
        predicted_pct = float(existing_pred["predicted_pct"])
        magnitude_source = str(
            existing_pred.get("magnitude_source") or "preattached"
        )
    else:
        predicted_pct, magnitude_source = _predicted_pct_from_pick(pick, subnet)
    from internal.learning.pick_horizon import day_horizon_hours

    horizon_hours = 1 if horizon_type == "hour" else day_horizon_hours()
    if existing_pred and existing_pred.get("horizon_hours") is not None:
        try:
            horizon_hours = int(existing_pred["horizon_hours"])
        except (TypeError, ValueError):
            pass
    now = datetime.now(timezone.utc)

    # Prefer tech signal stamps on the pick root; fall back to nested score shape.
    signal_contributions = pick.get("signal_contributions")
    if not isinstance(signal_contributions, dict):
        nested = expert_contributions.get("signal_contributions")
        signal_contributions = nested if isinstance(nested, dict) else None
    active_signals = pick.get("active_signals")
    if not isinstance(active_signals, list):
        nested_active = expert_contributions.get("active_signals")
        active_signals = nested_active if isinstance(nested_active, list) else []
    signal_impact = pick.get("signal_impact")
    if not isinstance(signal_impact, dict):
        signal_impact = pick.get("signals") if isinstance(pick.get("signals"), dict) else None

    if existing_pred and existing_pred.get("statement"):
        prediction = dict(existing_pred)
        prediction.setdefault("horizon_type", horizon_type)
        prediction.setdefault("expert", expert)
        if signal_contributions and not prediction.get("signal_contributions"):
            prediction["signal_contributions"] = signal_contributions
        if active_signals and not prediction.get("active_signals"):
            prediction["active_signals"] = list(active_signals)
    else:
        prediction = build_prediction_statement(
            sn=subnet,
            predicted_pct=predicted_pct,
            horizon=horizon_hours,
            ref_price=ref_price,
            signal_source=f"council_{horizon_type}_pick",
            expert=expert,
            now=now.replace(tzinfo=None),
            signal_contributions=signal_contributions,
            horizon_type=horizon_type,
            active_signals=active_signals or None,
        )
        # A pre-attached prediction without a statement gets a rebuilt one. Keep
        # its id so the stored row is still the pick the caller meant.
        if existing_pred and existing_pred.get("id"):
            prediction["id"] = existing_pred["id"]
    # Identity is guaranteed, whichever branch built the row. A statement-bearing
    # prediction cloned from the pick (daily_pick_engine) often carries no netuid
    # or id; without netuid, append_prediction_result APPLIED with empty commits
    # and record_pick treated the published pick as a silent duplicate (P0 on
    # #1748). Stamp netuid (the validated subnet) and allocate an id when the
    # nested statement dict has none, so the row is fully resolvable later.
    if prediction.get("netuid") is None:
        prediction["netuid"] = netuid
    if prediction.get("id") is None:
        prediction["id"] = existing_pred.get("id") if isinstance(existing_pred, dict) else None
        if prediction.get("id") is None and isinstance(pick, dict) and pick.get("id"):
            prediction["id"] = pick.get("id")
    if prediction.get("id") is None:
        prediction["id"] = uuid.uuid4().hex[:10]
    # The clone path may carry neither created_at nor status; reconcile skips a
    # row whose creation time is invalid, so stamp both (P2 on #1748). A
    # truncated clone also lacks resolve_at (resolver expires unparsed
    # resolve_at) and name; derive them so the row resolves like a normal row.
    if prediction.get("status") is None:
        prediction["status"] = "pending"
    if prediction.get("created_at") is None:
        prediction["created_at"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    if prediction.get("resolve_at") is None:
        try:
            created_ts = datetime.fromisoformat(str(prediction["created_at"]).replace("Z", "+00:00"))
            if created_ts.tzinfo is None:
                created_ts = created_ts.replace(tzinfo=timezone.utc)
            resolution = (created_ts + timedelta(hours=horizon_hours)).isoformat().replace("+00:00", "Z")
            prediction["resolve_at"] = resolution
        except (TypeError, ValueError):
            prediction["resolve_at"] = None
    if prediction.get("name") is None:
        sn_name = subnet.get("name") if isinstance(subnet, dict) else None
        if sn_name:
            prediction["name"] = sn_name
    prediction["pick_source"] = "council_shadow" if shadow else "council"
    prediction["pick_score"] = pick.get("score")
    prediction["pick_confidence"] = pick.get("confidence", pick.get("final_confidence"))
    scores = canonical_expert_contributions(expert_contributions)
    if scores:
        prediction["experts_involved"] = [
            name for name, _ in sorted(scores.items(), key=lambda row: (-row[1], row[0]))
        ][:3]
    else:
        prediction["experts_involved"] = [expert]
    prediction["magnitude_source"] = magnitude_source
    if shadow:
        prediction["shadow"] = True
        prediction["counterfactual"] = True
        prediction["shadow_reason"] = "hold_near_call"
    prediction["subnet_snapshot"] = _subnet_snapshot(subnet)
    pump_phase = _pump_phase_at_prediction(netuid)
    if pump_phase:
        prediction["phase_at_prediction"] = pump_phase
    pattern = _pattern_at_prediction(netuid)
    if pattern:
        prediction["pattern_at_prediction"] = pattern.get("pattern_class")
        if pattern.get("pattern_label"):
            prediction["pattern_label"] = pattern["pattern_label"]
        if pattern.get("shape_hash"):
            prediction["shape_hash"] = pattern["shape_hash"]
    try:
        from internal.council.weights import load_impact_strength
        from internal.subnets.impact import impact_profile

        impact = pick.get("impact") if isinstance(pick.get("impact"), dict) else None
        prediction["market_impact"] = impact or impact_profile(subnet)
        prediction["impact_tier"] = prediction["market_impact"].get("tier")
        strength = float(
            prediction["market_impact"].get("strength")
            if prediction["market_impact"].get("strength") is not None
            else load_impact_strength()
        )
        prediction["impact_strength"] = strength
        prediction["impact_strength_at_creation"] = strength
    except Exception:
        pass

    scenario_id = _link_scenario_memory(prediction, subnet, market_context)
    if scenario_id:
        prediction["scenario_id"] = scenario_id

    expert_weights = load_weights()
    prediction["weights_at_creation"] = dict(expert_weights)
    prediction["learning_state_at_creation"] = {
        "council_weights": dict(expert_weights),
        "impact_strength": prediction.get("impact_strength_at_creation"),
        "impact_tier": prediction.get("impact_tier"),
    }
    try:
        from internal.council.prediction_trace import record_prediction_created

        record_prediction_created(
            prediction,
            weights_at_creation=expert_weights,
        )
    except Exception as exc:
        logger.warning("Prediction trace on create failed: %s", exc)

    judge_scores = None
    try:
        from internal.judges.tracker import evaluate_prediction

        if isinstance(signal_impact, dict):
            prediction["signal_impact"] = signal_impact

        judge_scores = evaluate_prediction(
            prediction,
            signal_impact=signal_impact,
            subnet=subnet,
            expert_weights=expert_weights,
        )
        prediction["judge_scores_at_creation"] = judge_scores
    except Exception as exc:
        logger.warning("Judge evaluation failed; keeping the pick without judge scores: %s", exc)
        judge_scores = None

    if horizon_type == "day" and pick_date:
        prediction["pick_date"] = pick_date[:10]

    persisted = append_prediction_result(prediction, path=predictions_path)
    if persisted.outcome is PersistOutcome.INDETERMINATE:
        return PickRecord(PickRecordKind.INDETERMINATE, prediction, "ledger_indeterminate")
    if persisted.outcome is not PersistOutcome.APPLIED:
        return PickRecord(PickRecordKind.SKIPPED, reason=f"ledger_{persisted.outcome.value}")
    if not persisted.committed_keys:
        return PickRecord(PickRecordKind.SKIPPED, reason="duplicate")

    positions_failed = judge_scores is None
    if not positions_failed:
        try:
            from internal.judges.portfolios import open_positions_for_prediction

            open_positions_for_prediction(prediction, judge_scores)
        except Exception as exc:
            logger.warning("Committed pick needs portfolio reconciliation: %s", exc)
            positions_failed = True

    _append_mindmap_trail(pick, prediction, horizon_type)
    _mirror_pick_to_soul_map(pick, prediction, horizon_type)

    try:
        from internal.learning.trail_bus import emit_conviction_update, emit_signal_triggered

        conf = pick.get("confidence", pick.get("final_confidence"))
        emit_conviction_update(
            subnet=prediction.get("name"),
            netuid=prediction.get("netuid"),
            conviction=float(conf) * 100 if conf and float(conf) <= 1 else conf,
            horizon_type=horizon_type,
            evidence={
                "pick_score": pick.get("score"),
                "expert": expert,
                "impact_tier": prediction.get("impact_tier"),
                "impact_strength": prediction.get("impact_strength_at_creation"),
            },
        )
        emit_signal_triggered(
            subnet=prediction.get("name"),
            netuid=prediction.get("netuid"),
            signal_name=f"council_{horizon_type}_pick",
            direction=prediction.get("direction"),
            evidence={
                "prediction_id": prediction.get("id"),
                "impact_tier": prediction.get("impact_tier"),
            },
        )
    except Exception as exc:
        logger.warning("Pick trail emission failed: %s", exc)

    if positions_failed:
        return PickRecord(PickRecordKind.INDETERMINATE, prediction, "positions_incomplete")
    return PickRecord(PickRecordKind.COMMITTED, prediction)


def record_pick_prediction(*args, **kwargs):
    """Persist a Council pick; ``Optional[Dict]`` (the stored row) by default.

    ``return_record=True`` returns the full ``PickRecord`` instead (never drops
    a skip's reason), which the daily engine needs for F5/0b logging.
    """
    return_record = bool(kwargs.pop("return_record", False))
    result = record_pick(*args, **kwargs)
    if return_record:
        return result
    return result.prediction if result.ledger_committed else None


def _gradeable_for_judge_close(row: Dict[str, Any]) -> bool:
    """True when a resolved row has a real grade, including legacy rows without `correct`."""
    outcome = str(row.get("outcome") or "").lower()
    return outcome in {"hit", "miss"} and row.get("actual_pct") is not None


def _is_wrong_pick(row: Dict[str, Any]) -> bool:
    """Match tracker: missing or null `correct` falls back to outcome == hit."""
    stored = row.get("correct")
    if stored is None:
        stored = str(row.get("outcome") or "").lower() == "hit"
    return not stored


def reconcile_judge_positions(*, predictions_path: Optional[str] = None) -> int:
    from internal.judges.portfolios import (
        PortfolioUnreadable,
        get_portfolio,
        open_positions_for_prediction,
    )
    from internal.judges.postmortems import normalize_prediction_id
    from internal.judges.tracker import on_prediction_resolved
    from internal.learning.pick_horizon import day_horizon_hours
    from internal.learning.predictions_store import load_predictions

    data = load_predictions(path=predictions_path, fail_closed=True)
    cutoff = datetime.now(timezone.utc) - timedelta(hours=day_horizon_hours() + 1)
    reconciled = 0
    for row in data["predictions"]:
        if row.get("pick_source") != "council" or row.get("shadow") or row.get("counterfactual"):
            continue
        if row.get("status", "pending") != "pending" or normalize_prediction_id(row.get("id")) is None:
            continue
        try:
            created = datetime.fromisoformat(str(row["created_at"]).replace("Z", "+00:00"))
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
        except (KeyError, ValueError):
            logger.warning("Cannot reconcile pick with invalid creation time id=%s", row.get("id"))
            continue
        if created < cutoff:
            continue
        try:
            scores = row.get("judge_scores_at_creation")
            if not isinstance(scores, dict):
                from internal.judges.tracker import evaluate_prediction

                scores = evaluate_prediction(
                    row, signal_impact=row.get("signal_impact"),
                    subnet=row.get("subnet_snapshot"), expert_weights=row.get("weights_at_creation"),
                )
            open_positions_for_prediction(row, scores)
        except (OSError, PortfolioUnreadable):
            # A systemic store failure (disk error, held lock, unreadable book) is not a bad
            # pick; it must fail the sweep. PortfolioLockTimeout is a TimeoutError, an OSError.
            raise
        except Exception:
            # One bad pick must not stop the sweep; it is retried on the next pass.
            logger.exception("Reconcile skipped pick id=%s", row.get("id"))
            continue
        reconciled += 1

    from internal.judges.portfolios import observe_portfolios

    observation = observe_portfolios()
    if observation.get("kind") == "unreadable":
        # Fail closed: an unreadable book cannot tell us which picks are still open.
        raise PortfolioUnreadable(observation.get("error") or "portfolios_unreadable")
    open_ids = set()
    if observation.get("kind") == "readable":
        for name in ("oracle", "echo", "pulse"):
            judge = (observation.get("data") or {}).get(name) or {}
            for pos in judge.get("open_positions") or []:
                pred_id = normalize_prediction_id(pos.get("id"))
                if pred_id is not None:
                    open_ids.add(pred_id)
    if open_ids:
        for row in list(data.get("predictions") or []) + list(data.get("resolved") or []):
            if not isinstance(row, dict):
                continue
            if normalize_prediction_id(row.get("id")) not in open_ids:
                continue
            if not _gradeable_for_judge_close(row):
                continue
            effects = row.get("learning_effects")
            if isinstance(effects, dict) and "finalize" in (effects.get("pending") or []):
                # The row's own finalize closes these positions and nudges them. Closing here
                # first would leave that finalize a closed position with no nudge to apply.
                continue
            try:
                on_prediction_resolved(row, apply_judge_nudge=False)
            except (OSError, PortfolioUnreadable):
                raise
            except Exception:
                # One bad row must not starve later rows or the postmortem retry below.
                logger.exception("Reconcile close skipped row id=%s", row.get("id"))
                continue
            reconciled += 1
    retry_pending_postmortems(data, observation)
    return reconciled


def retry_pending_postmortems(data: Optional[Dict[str, Any]] = None, observation: Optional[Dict[str, Any]] = None) -> int:
    """Write missing postmortems only for judges that actually closed the pick."""
    from internal.judges import postmortems
    from internal.judges.portfolios import observe_portfolios
    from internal.judges.postmortems import normalize_prediction_id

    if data is None:
        from internal.learning.predictions_store import load_predictions as _load_predictions

        data = _load_predictions()
    if observation is None:
        observation = observe_portfolios()
    if observation.get("kind") != "readable":
        return 0
    retried = 0
    book = observation.get("data") or {}
    rows = list(data.get("predictions") or []) + list(data.get("resolved") or [])
    for name in ("oracle", "echo", "pulse"):
        judge = book.get(name) or {}
        held = {
            normalize_prediction_id(c.get("id")) for c in judge.get("closed_positions") or []
        } - {None}
        if not held:
            continue
        try:
            existing = {
                normalize_prediction_id(entry.get("prediction_id"))
                for entry in postmortems.list_for_judge(name)
                if isinstance(entry, dict)
            } - {None}
        except Exception:
            # An unreadable postmortem file must not look empty: writing now would duplicate records.
            logger.exception("postmortem read failed judge=%s; skipping retry", name)
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            pred_id = normalize_prediction_id(row.get("id"))
            if pred_id is None or pred_id not in held or pred_id in existing:
                continue
            if not _gradeable_for_judge_close(row) or not _is_wrong_pick(row):
                continue
            try:
                postmortems.record(name, row, actual_pct=row.get("actual_pct"))
                retried += 1
                existing.add(pred_id)
            except Exception:
                logger.exception("postmortem retry failed judge=%s id=%s", name, pred_id)
    return retried


def _link_scenario_memory(
    prediction: Dict[str, Any],
    subnet: Dict[str, Any],
    market_context: Optional[Dict[str, Any]],
) -> Optional[str]:
    try:
        from internal.council import scenario_memory
        from internal.council.state_vector import _scenario_tags, _compute_technical_indicators

        prediction_id = prediction.get("id")
        if prediction_id:
            snap = scenario_memory.get_memory_snapshot()
            existing = scenario_memory._find_scenario_by_prediction_id(
                snap.get("scenarios", []), str(prediction_id)
            )
            if existing is not None:
                return existing.get("id")

        indicators = _compute_technical_indicators(subnet, allow_hydration=False)
        tags = _scenario_tags(subnet, indicators, market_context or {})
        try:
            from internal.analytics.market_drivers import market_driver_tags

            tags = {**tags, **market_driver_tags(subnet)}
        except Exception:
            pass
        created = scenario_memory.add_scenario(
            name=str(prediction.get("name") or subnet.get("name") or f"SN{prediction.get('netuid')}"),
            features={
                **tags,
                "netuid": prediction.get("netuid"),
                "direction": prediction.get("direction"),
                "predicted_pct": prediction.get("predicted_pct"),
                "horizon_type": prediction.get("horizon_type"),
                "expert": prediction.get("expert"),
                "impact_tier": prediction.get("impact_tier"),
                "impact_strength": prediction.get("impact_strength_at_creation"),
                "relative_flow": (prediction.get("market_impact") or {}).get("relative_flow")
                if isinstance(prediction.get("market_impact"), dict)
                else None,
                "pattern_at_prediction": prediction.get("pattern_at_prediction"),
                "pattern_label": prediction.get("pattern_label"),
            },
            outcome=None,
            prediction_id=str(prediction_id) if prediction_id else None,
        )
        if not isinstance(created, dict):
            return None
        try:
            from internal.learning.trail_bus import emit_scenario_tagged

            emit_scenario_tagged(created)
        except Exception:
            pass
        return created.get("id")
    except Exception as exc:
        logger.warning("Scenario memory link failed: %s", exc)
        return None


def _append_mindmap_trail(
    pick: Dict[str, Any],
    prediction: Dict[str, Any],
    horizon_type: str,
) -> None:
    try:
        from internal.council.mindmap_bridge import MindmapBridge

        bridge = MindmapBridge()
        bridge.append_learning_trail(
            {
                "time": prediction.get("created_at"),
                "subnet": prediction.get("name"),
                "netuid": prediction.get("netuid"),
                "evidence": pick.get("scenario_tags") or pick.get("signals") or {},
                "signal": prediction.get("signal_source"),
                "decision": pick.get("action", "long"),
                "prediction": prediction.get("statement"),
                "judge": prediction.get("expert"),
                "horizon_type": horizon_type,
                "prediction_id": prediction.get("id"),
            }
        )
    except Exception as exc:
        logger.warning("Mindmap trail append failed: %s", exc)


def _mirror_pick_to_soul_map(
    pick: Dict[str, Any],
    prediction: Dict[str, Any],
    horizon_type: str,
    *,
    soul_map_path: Optional[str] = None,
) -> None:
    """Keep soul_map_state.last_pick in sync for dashboard / rotation readers.

    Non-blocking: a held soul-map lock skips the mirror instead of delaying the
    caller (LEDGER-0 0a). Idempotent by prediction id, so a re-run converges.
    """
    try:
        from internal.council.weights import SOUL_MAP_PATH
        from internal.store.soul_map_io import try_write_soul_map

        target = soul_map_path or SOUL_MAP_PATH

        def _apply(data):
            sms = data.setdefault("soul_map_state", {})
            if not isinstance(sms, dict):
                sms = {}
                data["soul_map_state"] = sms
            sms[f"last_{horizon_type}_pick"] = {
                "pick": pick,
                "prediction_id": prediction.get("id"),
                "updated_at": prediction.get("created_at"),
            }

        result = try_write_soul_map(_apply, target)
        if result.outcome.name not in ("APPLIED", "DECLINED"):
            logger.warning("Soul-map pick mirror not applied: %s", result.detail)
    except Exception as exc:
        logger.warning("Soul-map pick mirror failed: %s", exc)


def record_hold_decision(
    *,
    candidate: Optional[Dict[str, Any]] = None,
    reason: Optional[str] = None,
    horizon_type: str = "day",
    subnet: Optional[Dict[str, Any]] = None,
    market_context: Optional[Dict[str, Any]] = None,
    record_shadow: bool = True,
    pick_date: Optional[str] = None,
) -> None:
    """HOLD still writes the brain — trail + soul-map, no gradeable primary prediction.

    Phase 3: also enqueue a ``shadow`` counterfactual prediction for the
    candidate when a priced subnet row is available (excluded from RF-2).
    ``record_shadow=False`` skips it.
    """
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    cand = candidate if isinstance(candidate, dict) else {}
    sn = cand.get("subnet") if isinstance(cand.get("subnet"), dict) else {}
    name = sn.get("name") or cand.get("name")
    netuid = sn.get("netuid") if sn else cand.get("netuid")
    try:
        conv = float(cand.get("final_confidence", cand.get("confidence", 0)) or 0)
    except (TypeError, ValueError):
        conv = 0.0
    if 0.0 < conv <= 1.0:
        conv_pct = round(conv * 100.0, 1)
    else:
        conv_pct = round(conv, 1)

    try:
        from internal.council.publish_gate import publish_gate_fraction
        from internal.learning.trail_events import emit_trail_event

        if not record_shadow:
            gate = "data_blocker"
        elif cand:
            gate = f"confidence_below_{publish_gate_fraction():.2f}"
        else:
            gate = "no_subnets"
        emit_trail_event(
            "conviction_update",
            subnet=name,
            netuid=netuid,
            evidence={
                "action": "HOLD",
                "reason": reason or "No long call published",
                "conviction": conv_pct,
                "horizon_type": horizon_type,
                "gate": gate,
            },
            signal="council_hold",
            decision="HOLD",
            prediction=reason,
        )
    except Exception as exc:
        logger.warning("HOLD trail emit failed: %s", exc)

    try:
        from internal.council.weights import SOUL_MAP_PATH, _mutate_raw

        def _apply(data):
            sms = data.setdefault("soul_map_state", {})
            if not isinstance(sms, dict):
                sms = {}
                data["soul_map_state"] = sms
            entry = {
                "action": "HOLD",
                "pick": None,
                "candidate": cand or None,
                "reason": reason,
                "updated_at": now,
            }
            sms[f"last_{horizon_type}_pick"] = entry
            sms[f"last_{horizon_type}_hold"] = entry

        # B2 on #1748: mirror the non-blocking pick path (:802) so a held
        # soul-map lock never delays the HOLD tick result (blocking _mutate_raw
        # stalled up to the lock deadline).
        from internal.store.soul_map_io import try_write_soul_map

        result = try_write_soul_map(_apply, SOUL_MAP_PATH)
        if result.outcome.name not in ("APPLIED", "DECLINED"):
            logger.warning("HOLD soul-map mirror not applied: %s", result.detail)
    except Exception as exc:
        logger.warning("HOLD soul-map mirror failed: %s", exc)

    # Phase 3 — counterfactual shadow (no RF-2 / no weight nudge). Data holds pass
    # record_shadow=False: no honest counterfactual to grade.
    if cand and record_shadow:
        try:
            subnet_row = subnet if isinstance(subnet, dict) else None
            if subnet_row is None and netuid is not None:
                subnet_row = dict(sn) if sn else {"netuid": netuid}
                if "price" not in subnet_row and isinstance(cand.get("subnet"), dict):
                    # Candidate may lack live price; skip shadow quietly.
                    pass
            if subnet_row and float(subnet_row.get("price", 0) or 0) > 0:
                record_pick_prediction(
                    cand,
                    subnet_row,
                    horizon_type=horizon_type,
                    market_context=market_context,
                    shadow=True,
                    pick_date=pick_date,
                )
        except Exception as exc:
            logger.warning("HOLD shadow prediction failed: %s", exc)
