"""
Lifecycle integration between predictions and the judge layer.

- When a prediction is created, each judge opens a sized paper position.
- When a prediction resolves, each judge closes its position and, if the pick
  was wrong, records a scientific-method postmortem.

This feeds the Council learning loop with portfolio-level feedback on top of
expert-weight nudges.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Iterable, Optional

from internal.judges import echo_judge, oracle_judge, pulse_judge
from internal.judges.judges import all_judges
from internal.judges.postmortems import (
    PostmortemFileCorrupt,
    PostmortemLockTimeout,
    list_for_judge,
    normalize_prediction_id,
)

logger = logging.getLogger(__name__)

try:
    from internal.learning.trail_events import emit_trail_event
except ImportError:
    logger.exception("trail_events unavailable; judge trail emits are no-ops")

    def emit_trail_event(*_args, **_kwargs) -> None:
        pass


class _AlreadyNudged(Exception):
    """This judge already holds its nudge receipt for the row."""


def _judge_nudge_effect(judge_name: str) -> str:
    return f"judge_nudge:{judge_name}"


def _write_judge_nudge_receipt(row_key: Any, judge_name: str, prediction: Dict[str, Any], *, nudged: bool = True) -> None:
    """Receipt one judge's applied (or terminally skipped) nudge. Raises only on a receipts lock timeout.

    After an applied nudge, a failed receipt write marks the judge indeterminate before the caller's
    apply lock is released, so the next sweep settles the receipt and does not nudge it again.
    """
    if row_key is None:
        return
    from internal.learning import expired_recovery

    effect = _judge_nudge_effect(judge_name)
    try:
        expired_recovery.write_effect_receipt(row_key, effect)
    except expired_recovery.LearningEffectReceiptsLockTimeout:
        if nudged:
            expired_recovery.mark_applied_effect_indeterminate(prediction, effect)
        # Stop the flush or sweep here, not once per judge and row.
        raise
    except Exception:
        # The weight moved. Without its receipt a later replay of this judge repeats it.
        logger.exception("judge nudge receipt not written judge=%s key=%s", judge_name, row_key)
        if nudged:
            expired_recovery.mark_applied_effect_indeterminate(prediction, effect)


class _SkipJudgeNudge(Exception):
    """Internal: skip this judge nudge without treating it as an error."""


def _postmortem_already_recorded(judge_name: str, prediction_id: Any) -> bool:
    """True when this judge already has a postmortem row for the prediction."""
    pred_id = normalize_prediction_id(prediction_id)
    if pred_id is None:
        return True
    try:
        rows = list_for_judge(judge_name)
    except PostmortemFileCorrupt as exc:
        logger.error(
            "postmortem file corrupt judge=%s prediction=%s: %s",
            judge_name,
            pred_id,
            exc,
        )
        return False
    except ValueError:
        return True
    return any(
        isinstance(row, dict)
        and normalize_prediction_id(row.get("prediction_id")) == pred_id
        for row in rows
    )


def _actual_pct(prediction: Dict[str, Any]) -> float:
    if "actual_pct" in prediction:
        return float(prediction["actual_pct"] or 0)
    ref = float(prediction.get("reference_price", 0) or 0)
    resolved = float(prediction.get("resolved_price", 0) or 0)
    if ref > 0 and resolved > 0:
        return (resolved - ref) / ref * 100
    return 0.0


def on_prediction_created(
    prediction: Dict[str, Any],
    signal_impact: Optional[Dict[str, Any]] = None,
    subnet: Optional[Dict[str, Any]] = None,
    expert_weights: Optional[Dict[str, float]] = None,
) -> Dict[str, Any]:
    """Open a paper position in each judge's portfolio.

    Returns the judge scores so callers can store them on the prediction.
    """
    scores = evaluate_prediction(
        prediction, signal_impact=signal_impact, subnet=subnet, expert_weights=expert_weights
    )
    if normalize_prediction_id(prediction.get("id")) is None:
        return scores
    from internal.judges.portfolios import PortfolioLockTimeout, open_positions_for_prediction

    try:
        open_positions_for_prediction(prediction, scores)
    except PortfolioLockTimeout:
        logger.warning(
            "judge positions not opened (portfolio lock contention) prediction=%s",
            prediction.get("id"),
        )
        prediction["judge_positions_open_error"] = "PortfolioLockTimeout"
    return scores


def evaluate_prediction(
    prediction: Dict[str, Any],
    signal_impact: Optional[Dict[str, Any]] = None,
    subnet: Optional[Dict[str, Any]] = None,
    expert_weights: Optional[Dict[str, float]] = None,
) -> Dict[str, Any]:
    return {
        "oracle": oracle_judge.evaluate(prediction, signal_impact=signal_impact, subnet=subnet),
        "echo": echo_judge.evaluate(prediction, signal_impact=signal_impact, expert_weights=expert_weights),
        "pulse": pulse_judge.evaluate(prediction, signal_impact=signal_impact, subnet=subnet),
    }


def on_prediction_resolved(
    prediction: Dict[str, Any],
    *,
    apply_judge_nudge: bool = True,
    retry_nudge: Iterable[str] = (),
    allow_no_stamp_fallback: bool = False,
) -> Dict[str, Any]:
    """Close judge positions and record postmortems for wrong picks.

    Returns a summary of judge outcomes for this prediction. ``summary["judge_nudge_failed"]``
    lists the judges whose nudge raised. A replay passes those names as ``retry_nudge``: the
    position is already closed then, so ``closed`` is None, and the nudge runs for them anyway.
    ``allow_no_stamp_fallback`` lets a judge that holds the row closed with no receipt nudge although
    no stamp names it. Only the expired-recovery replay of a live-marker row may set it: on any other
    path a closed position with no receipt can be a row a pre-receipt deploy already nudged.
    """
    retry_nudge = frozenset(retry_nudge)
    nudge_failed: list = []
    actual_pct = _actual_pct(prediction)
    outcome = prediction.get("outcome", "unknown")
    stored_correct = prediction.get("correct")
    if stored_correct is None:
        stored_correct = str(outcome).lower() == "hit"
    wrong = not stored_correct
    pred_id = normalize_prediction_id(prediction.get("id"))
    if pred_id is None:
        logger.error(
            "judge resolution skipped invalid prediction id=%r",
            prediction.get("id"),
        )
        try:
            emit_trail_event(
                "judge_resolution_skipped",
                evidence={"prediction_id": prediction.get("id")},
            )
        except Exception:
            logger.exception("judge_resolution_skipped trail emit failed")
        return {"judges": {}, "skipped": True}

    summary: Dict[str, Any] = {
        "prediction_id": pred_id,
        "actual_pct": round(actual_pct, 4),
        "outcome": outcome,
        "wrong": wrong,
        "judges": {},
    }

    from internal.judges.portfolios import (
        PortfolioLockTimeout,
        PortfolioUnreadable,
        closed_position_for_prediction,
        holds_closed,
        holds_open,
        observe_portfolios,
        portfolios_operation_deadline,
    )

    from internal.learning import expired_recovery
    from internal.learning.predictions_store import _row_key

    row_key = _row_key(prediction)
    netuid = prediction.get("netuid")
    portfolios_unobservable = False
    unstamped_unsettled: list = []
    for judge in all_judges():
        judge_unobservable = None
        # A stamped retry must not nudge a judge that never closed the row. Read where the
        # position stands before this call closes anything.
        held_before = open_before = open_after = False
        closed_before = None
        with portfolios_operation_deadline():
            closed = None
            try:
                if apply_judge_nudge and (judge.name in retry_nudge or not retry_nudge):
                    # One snapshot, so the three reads agree and an unreadable book fails them all.
                    obs = observe_portfolios()
                    # A stamped judge, or an unstamped replay that checks every judge, owes a nudge only
                    # if it held a position. A missing book cannot say it did not, so it is as
                    # unobservable as an unreadable one.
                    if obs["kind"] == "unreadable" or (
                        obs["kind"] == "missing" and (judge.name in retry_nudge or allow_no_stamp_fallback)
                    ):
                        raise PortfolioUnreadable(obs.get("error") or "unreadable portfolios")
                    book = obs["data"]
                    held_before = holds_closed(judge.name, pred_id, data=book, netuid=netuid, row=prediction)
                    open_before = holds_open(judge.name, pred_id, data=book, netuid=netuid, row=prediction)
                    closed_before = closed_position_for_prediction(
                        judge.name, pred_id, data=book, netuid=netuid, row=prediction
                    )
                closed = judge.close_position(prediction, actual_pct=actual_pct, outcome=outcome)
                open_after = open_before
                if not closed and held_before and open_before:
                    # A duplicate open entry beside the closed one: close_position prunes it and
                    # returns None. The closed position is canonical, so re-read to see if it is gone.
                    obs_after = observe_portfolios()
                    if obs_after["kind"] != "readable":
                        raise PortfolioUnreadable(obs_after.get("error") or "unreadable portfolios")
                    open_after = holds_open(
                        judge.name, pred_id, data=obs_after["data"], netuid=netuid, row=prediction
                    )
            except (PortfolioUnreadable, PortfolioLockTimeout) as exc:
                judge_unobservable = type(exc).__name__
                closed = None
                open_after = open_before
        # A stamp names every judge that owes a nudge, so it wins. With no stamp (a crash or a failed
        # ledger write can lose it), a judge that holds the row closed and has no receipt still owes
        # one. The nudge itself checks the receipt before it applies.
        retry_owed = (
            not judge_unobservable
            and held_before
            and not open_after
            and (judge.name in retry_nudge or (allow_no_stamp_fallback and not retry_nudge and row_key is not None))
        )
        if apply_judge_nudge and not closed and not retry_owed and (judge.name in retry_nudge or not retry_nudge):
            # Never opened: nothing to nudge and nothing to wait for. Unreadable or still open:
            # a stamped judge still owes the nudge, so it stays stamped and finalize stays pending.
            if judge_unobservable or open_after:
                if judge.name in retry_nudge:
                    nudge_failed.append(judge.name)
                else:
                    unstamped_unsettled.append(judge.name)
            elif not held_before and (judge.name in retry_nudge or allow_no_stamp_fallback):
                logger.warning(
                    "judge holds no position in a readable book, treated as never opened judge=%s prediction=%s",
                    judge.name,
                    pred_id,
                )
        if apply_judge_nudge and (closed or retry_owed):
            try:
                # Fail closed: an unreadable journal raises here, so the nudge does not run
                # and the judge is reported failed. The effect stays pending for a retry.
                if row_key is not None and (
                    expired_recovery.effect_is_indeterminate(prediction, _judge_nudge_effect(judge.name))
                    or expired_recovery.has_effect_receipt(row_key, _judge_nudge_effect(judge.name))
                ):
                    raise _AlreadyNudged()
                from internal.council.grading import is_pump_desk_claim
                from internal.judges.grading import (
                    judge_nudge_correct,
                    judge_nudge_magnitude_scale,
                )
                from internal.judges.weights import nudge_judge
                from internal.learning.freeze import learning_frozen, log_skip

                if is_pump_desk_claim(prediction) or prediction.get("shadow") or prediction.get("counterfactual"):
                    raise _SkipJudgeNudge()
                if learning_frozen():
                    from internal.judges.weights import SOUL_MAP_PATH

                    log_skip("nudge_judge", judge.name, SOUL_MAP_PATH)
                    raise _SkipJudgeNudge()
                from internal.council.capture import (
                    capture_from_row,
                    capture_mode_enabled,
                    capture_nudge_correct,
                    nudge_multiplier,
                )

                # A retry sees the position already closed. Grade it by the pnl the first attempt
                # saw, which the book keeps on the closed position.
                pnl_pct = (closed or closed_before or {}).get("pnl_pct")
                correct = judge_nudge_correct(
                    prediction,
                    judge.name,
                    actual_pct,
                    pnl_pct=pnl_pct,
                )
                extra = None
                if capture_mode_enabled():
                    cap = capture_from_row(prediction)
                    flag = capture_nudge_correct(cap)
                    if flag is None:
                        raise _SkipJudgeNudge()
                    correct = flag
                    mult = nudge_multiplier(cap)
                    if mult is None:
                        raise _SkipJudgeNudge()
                    # Same multiplier as expert/signal (HIT 1.0 / NEAR-HIT c / MISS 1.0).
                    scale = float(mult)
                    extra = {"band": cap.band, "capture": cap.capture_capped}
                else:
                    scale = judge_nudge_magnitude_scale(
                        prediction,
                        actual_pct,
                        correct,
                        judge.name,
                        pnl_pct=pnl_pct,
                    )
                nudge_judge(
                    judge.name,
                    correct=correct,
                    scale=scale,
                    actual_pct=actual_pct,
                    extra=extra,
                    raise_on_refused=True,
                )
                _write_judge_nudge_receipt(row_key, judge.name, prediction)
            except _SkipJudgeNudge:
                # Terminal skip (pump desk, shadow, counterfactual, capture deadband or noise): this
                # judge never nudges this row, so a retry has nothing to redo.
                _write_judge_nudge_receipt(row_key, judge.name, prediction, nudged=False)
            except _AlreadyNudged:
                pass
            except expired_recovery.LearningEffectReceiptsLockTimeout:
                raise
            except Exception:
                logger.exception("judge nudge failed judge=%s prediction=%s", judge.name, pred_id)
                nudge_failed.append(judge.name)
        postmortem = None
        # Replay returns None after a durable close; still retry a missing postmortem,
        # unless this judge already has the row. Skip if this judge still has the id
        # open (the close itself failed). PostmortemLockTimeout/FileCorrupt drops this
        # judge's row (ERROR + postmortem_skipped).
        postmortem_error = None
        should_record = False
        if wrong and not judge_unobservable:
            try:
                if closed:
                    should_record = True
                else:
                    held = holds_closed(judge.name, pred_id, netuid=netuid, row=prediction)
                    still_open = holds_open(judge.name, pred_id, netuid=netuid, row=prediction)
                    should_record = (
                        held
                        and not still_open
                        and not _postmortem_already_recorded(judge.name, pred_id)
                    )
            except (PortfolioUnreadable, PortfolioLockTimeout) as exc:
                judge_unobservable = type(exc).__name__
            except Exception:
                logger.exception("postmortem gate failed judge=%s prediction=%s", judge.name, pred_id)
        if should_record:
            try:
                postmortem = judge.record_postmortem(prediction, actual_pct)
            except Exception as exc:
                if not isinstance(exc, (PostmortemFileCorrupt, PostmortemLockTimeout)):
                    raise
                logger.error(
                    "postmortem skipped judge=%s prediction=%s: %s",
                    judge.name,
                    prediction.get("id"),
                    exc,
                )
                postmortem = None
                postmortem_error = type(exc).__name__
                try:
                    emit_trail_event(
                        "postmortem_skipped",
                        judge=judge.name,
                        evidence={
                            "prediction_id": prediction.get("id"),
                            "error_type": postmortem_error,
                        },
                    )
                except Exception:
                    logger.exception(
                        "postmortem_skipped trail emit failed judge=%s prediction=%s",
                        judge.name,
                        prediction.get("id"),
                    )
        judge_summary: Dict[str, Any] = {
            "closed": closed,
            "postmortem": postmortem,
        }
        if postmortem_error:
            judge_summary["postmortem_error"] = postmortem_error
        if judge_unobservable:
            portfolios_unobservable = True
            judge_summary["portfolio_error"] = judge_unobservable
        summary["judges"][judge.name] = judge_summary
        try:
            from internal.learning.trail_bus import emit_judge_pnl, emit_judge_postmortem

            emit_judge_pnl(judge.name, prediction, closed)
            if postmortem:
                emit_judge_postmortem(judge.name, prediction, postmortem)
        except Exception:
            pass

    if portfolios_unobservable:
        summary["portfolios_unobservable"] = True
    if nudge_failed:
        # The stamp is closed-world: once it names any judge, the next sweep skips the no-stamp
        # fallback for the rest. So an unsettled judge must be named beside the failed one.
        nudge_failed.extend(n for n in unstamped_unsettled if n not in nudge_failed)
        summary["judge_nudge_failed"] = nudge_failed
    return summary
