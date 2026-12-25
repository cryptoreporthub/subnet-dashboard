"""Transactional outbox drain for legacy JSON mirrors (PR-C1)."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence

from internal.learning.predictions_store import (
    PersistOutcome,
    PersistReason,
    PersistResult,
    _day_pick_date,
    append_prediction_result,
)

logger = logging.getLogger(__name__)

_DONE_PREFIX = "done:"
_PREDICTION_KINDS = frozenset({"mirror_prediction_primary", "mirror_prediction_shadow"})
_DECISION_KIND = "mirror_decision"
_RETRACTION_KIND = "mirror_retraction_stamp"
_STUCK_AFTER_TICKS = 2

_opened_positions: set[str] = set()
_drain_ticks_seen = 0
_pending_first_seen_tick: dict[str, int] = {}


def reset_outbox_drain_state_for_tests() -> None:
    global _drain_ticks_seen
    _opened_positions.clear()
    _drain_ticks_seen = 0
    _pending_first_seen_tick.clear()


def _utc_today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _parse_payload(raw: str) -> Dict[str, Any]:
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}


def _prediction_id_from_payload(payload: Dict[str, Any]) -> str:
    pred = payload.get("prediction")
    if isinstance(pred, dict) and pred.get("id") is not None:
        return str(pred.get("id"))
    return str(payload.get("prediction_id") or "")


def _primary_for_prediction_still_pending(
    pending_rows: Sequence[Dict[str, Any]],
    *,
    pred_id: str,
    done_event_ids: Optional[set[str]] = None,
) -> bool:
    if not pred_id:
        return False
    done_event_ids = done_event_ids or set()
    for row in pending_rows:
        event_id = str(row.get("event_id") or "")
        if event_id in done_event_ids or row.get("done_at"):
            continue
        if str(row.get("kind") or "") != "mirror_prediction_primary":
            continue
        payload = _parse_payload(str(row.get("payload_json") or "{}"))
        if _prediction_id_from_payload(payload) == pred_id:
            return True
    return False


def _primary_prediction_still_pending(
    pending_rows: Sequence[Dict[str, Any]],
    *,
    pick_date: str,
    decision_seq: Any,
    done_event_ids: Optional[set[str]] = None,
) -> bool:
    done_event_ids = done_event_ids or set()
    for row in pending_rows:
        event_id = str(row.get("event_id") or "")
        if event_id in done_event_ids or row.get("done_at"):
            continue
        if str(row.get("kind") or "") != "mirror_prediction_primary":
            continue
        if str(row.get("last_error") or "").startswith("open_positions_failed:"):
            continue
        payload = _parse_payload(str(row.get("payload_json") or "{}"))
        row_date = str(payload.get("pick_date_utc") or row.get("pick_date_utc") or "")
        if row_date != pick_date:
            continue
        if decision_seq is not None and payload.get("decision_seq") != decision_seq:
            continue
        return True
    return False


def _dependent_decision_ids(
    pending_rows: Sequence[Dict[str, Any]],
    pick_date: str,
    decision_seq: Any,
) -> List[str]:
    ids: List[str] = []
    for row in pending_rows:
        if row.get("done_at") or str(row.get("kind") or "") != _DECISION_KIND:
            continue
        payload = _parse_payload(str(row.get("payload_json") or "{}"))
        row_date = str(payload.get("pick_date_utc") or row.get("pick_date_utc") or "")
        if row_date != pick_date:
            continue
        if decision_seq is not None and payload.get("decision_seq") != decision_seq:
            continue
        ids.append(str(row["event_id"]))
    return ids


def _legacy_day_duplicate(prediction: Optional[Dict[str, Any]], ledger: Dict[str, Any]) -> bool:
    """Mirror append_prediction_result's own dedupe rule for day rows."""
    if not isinstance(prediction, dict):
        return False
    day = _day_pick_date(prediction)
    netuid = prediction.get("netuid")
    if day is None or netuid is None:
        return False
    shadow = bool(prediction.get("shadow") or prediction.get("counterfactual"))
    return any(
        isinstance(row, dict)
        and row.get("netuid") == netuid
        and row.get("horizon_type", "hour") == "day"
        and row.get("status") == "pending"
        and bool(row.get("shadow") or row.get("counterfactual")) == shadow
        and _day_pick_date(row) == day
        for row in ledger.get("predictions") or []
    )


def _present_prediction_ids(predictions_path: Optional[str]) -> set[str]:
    from internal.learning.predictions_store import load_predictions

    try:
        data = load_predictions(path=predictions_path)
    except Exception:
        return set()
    ids: set[str] = set()
    for bucket in ("predictions", "resolved"):
        for row in data.get(bucket) or []:
            if isinstance(row, dict) and row.get("id") is not None:
                ids.add(str(row.get("id")))
    return ids


def _prediction_sort_key(row: Dict[str, Any], present_ids: Optional[set[str]] = None) -> tuple:
    kind = str(row.get("kind") or "")
    present_ids = present_ids or set()
    if kind == _RETRACTION_KIND:
        payload = _parse_payload(str(row.get("payload_json") or "{}"))
        pred_id = str(payload.get("prediction_id") or "")
        order = 0 if pred_id and pred_id in present_ids else 2
    elif kind in _PREDICTION_KINDS:
        order = 1
    elif kind == _DECISION_KIND:
        order = 3
    else:
        order = 4
    return (order, str(row.get("created_at") or ""), str(row.get("event_id") or ""))


def drain_outbox_events(
    writer: Any,
    *,
    today_utc: Optional[str] = None,
    predictions_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Apply pending outbox rows to legacy writers; prediction always before decision."""
    from internal.owner_guard import owner_guard_reason

    global _drain_ticks_seen
    _drain_ticks_seen += 1
    today = today_utc or _utc_today()
    summary: Dict[str, Any] = {
        "drained": 0,
        "pending": 0,
        "stuck": False,
        "errors": [],
    }
    if owner_guard_reason() is not None:
        summary["pending"] = len(
            [r for r in writer.list_pending_outbox_events() if not r.get("done_at")]
        )
        summary["errors"].append({"error": "owner_guard_lost"})
        return summary
    pending_rows = writer.list_pending_outbox_events()
    present_ids = _present_prediction_ids(predictions_path)
    pending_rows.sort(key=lambda row: _prediction_sort_key(row, present_ids))
    current_tick = _drain_ticks_seen
    done_this_pass: set[str] = set()
    for row in pending_rows:
        if owner_guard_reason() is not None:
            summary["errors"].append({"error": "owner_guard_lost"})
            break
        if row.get("done_at") or str(row["event_id"]) in done_this_pass:
            continue
        event_id = str(row["event_id"])
        kind = str(row.get("kind") or "")
        payload = _parse_payload(str(row.get("payload_json") or "{}"))
        pick_date = str(payload.get("pick_date_utc") or row.get("pick_date_utc") or "")
        if kind == _DECISION_KIND and _primary_prediction_still_pending(
            pending_rows,
            pick_date=pick_date,
            decision_seq=payload.get("decision_seq"),
            done_event_ids=done_this_pass,
        ):
            if not writer.mark_outbox_error(event_id, "prediction_mirror_pending"):
                summary["errors"].append({"error": "owner_guard_lost"})
                break
            continue
        try:
            outcome = _drain_one(
                writer,
                event_id=event_id,
                kind=kind,
                payload=payload,
                pick_date=pick_date,
                today_utc=today,
                predictions_path=predictions_path,
                pending_rows=pending_rows,
                done_event_ids=done_this_pass,
            )
        except Exception as exc:
            if not writer.mark_outbox_error(event_id, str(exc)):
                summary["errors"].append({"error": "owner_guard_lost"})
                break
            row["last_error"] = str(exc)
            summary["errors"].append({"event_id": event_id, "error": str(exc)})
            continue
        if outcome.get("done"):
            marked = writer.mark_outbox_done(event_id, str(outcome.get("reason") or "ok"))
            if not marked:
                summary["errors"].append({"event_id": event_id, "error": "owner_guard_lost"})
                break
            done_this_pass.add(event_id)
            summary["drained"] += 1
        elif outcome.get("dead_letter"):
            reason = str(outcome["dead_letter"])
            # Dependents first, primary last: a partial failure leaves the primary
            # pending, so the next tick re-derives the same dead-letter instead of
            # mirroring a decision whose primary was already closed out.
            dependents = (
                _dependent_decision_ids(pending_rows, pick_date, payload.get("decision_seq"))
                if kind == "mirror_prediction_primary"
                else []
            )
            dead = dependents + [event_id]
            logger.warning(
                "ledger.outbox_dead_letter kind=%s reason=%s event_id=%s",
                kind,
                reason,
                event_id,
            )
            lost = False
            for dead_id in dead:
                dead_reason = reason if dead_id == event_id else "primary_dead_lettered"
                if not writer.mark_outbox_dead_letter(dead_id, dead_reason):
                    lost = True
                    break
                done_this_pass.add(dead_id)
            if lost:
                summary["errors"].append({"error": "owner_guard_lost"})
                break
        elif outcome.get("pending_reason"):
            if not writer.mark_outbox_error(event_id, outcome["pending_reason"]):
                summary["errors"].append({"error": "owner_guard_lost"})
                break
            row["last_error"] = outcome["pending_reason"]

    remaining = [r for r in writer.list_pending_outbox_events() if not r.get("done_at")]
    still_pending_ids = {str(r["event_id"]) for r in remaining}
    for eid in list(_pending_first_seen_tick):
        if eid not in still_pending_ids:
            del _pending_first_seen_tick[eid]
    max_pending_age_ticks = 0
    for eid in still_pending_ids:
        if eid not in _pending_first_seen_tick:
            _pending_first_seen_tick[eid] = current_tick
        max_pending_age_ticks = max(
            max_pending_age_ticks,
            current_tick - _pending_first_seen_tick[eid],
        )
    summary["pending"] = len(still_pending_ids)
    summary["max_pending_age_ticks"] = max_pending_age_ticks
    if summary["pending"] > 0 and max_pending_age_ticks >= _STUCK_AFTER_TICKS:
        summary["stuck"] = True
        logger.warning(
            "ledger.outbox_stuck pending=%s max_pending_age_ticks=%s",
            summary["pending"],
            max_pending_age_ticks,
        )
    return summary


def _drain_one(
    writer: Any,
    *,
    event_id: str,
    kind: str,
    payload: Dict[str, Any],
    pick_date: str,
    today_utc: str,
    predictions_path: Optional[str],
    pending_rows: Optional[Sequence[Dict[str, Any]]] = None,
    done_event_ids: Optional[set[str]] = None,
) -> Dict[str, Any]:
    if kind in _PREDICTION_KINDS:
        return _drain_prediction(
            writer,
            payload,
            pick_date=pick_date,
            today_utc=today_utc,
            predictions_path=predictions_path,
            shadow=kind.endswith("_shadow"),
        )
    if kind == _DECISION_KIND:
        return _drain_decision(
            writer,
            payload,
            pick_date=pick_date,
            today_utc=today_utc,
        )
    if kind == _RETRACTION_KIND:
        pred_id = str(payload.get("prediction_id") or "")
        waiting = _primary_for_prediction_still_pending(
            pending_rows or (),
            pred_id=pred_id,
            done_event_ids=done_event_ids,
        )
        return _drain_retraction(
            payload,
            predictions_path=predictions_path,
            primary_still_pending=waiting,
        )
    return {"done": True, "reason": "unknown_kind_skipped"}


def _is_superseded(writer: Any, pick_date: str, payload: Dict[str, Any]) -> bool:
    decision_seq = payload.get("decision_seq")
    latest_seq = None
    if pick_date and hasattr(writer, "latest_decision_seq"):
        try:
            latest_seq = int(writer.latest_decision_seq(pick_date))
        except Exception:
            latest_seq = None
    return latest_seq is not None and decision_seq is not None and int(decision_seq) < latest_seq


def _drain_prediction(
    writer: Any,
    payload: Dict[str, Any],
    *,
    pick_date: str,
    today_utc: str,
    predictions_path: Optional[str],
    shadow: bool,
) -> Dict[str, Any]:
    if _is_superseded(writer, pick_date, payload):
        return {"done": True, "reason": "superseded"}
    prediction = payload.get("prediction")
    if not isinstance(prediction, dict):
        return {"dead_letter": "missing_prediction_payload"}
    pred_id = str(prediction.get("id") or payload.get("prediction_id") or "")
    result = append_prediction_result(
        prediction, path=predictions_path, trigger="council_ledger_outbox"
    )
    opens_positions = not shadow and payload.get("open_positions")
    past_date = bool(pick_date) and pick_date < today_utc
    outcome = _persist_to_drain(
        result,
        pred_id=pred_id,
        opens_positions=opens_positions and not past_date,
        prediction=prediction,
    )
    if opens_positions and past_date and outcome.get("reason") in ("mirrored", "legacy_dedupe_skip"):
        return {"done": True, "reason": "past_date_positions_skipped"}
    return outcome


def _maybe_open_positions_from_drain(
    result: PersistResult,
    *,
    pred_id: str,
    opens_positions: Any,
) -> Optional[Dict[str, Any]]:
    if not (opens_positions and pred_id and pred_id not in _opened_positions):
        return None
    try:
        from internal.judges.portfolios import open_positions_for_prediction

        ledger = result.ledger or {}
        row = next(
            (
                r
                for r in (ledger.get("predictions") or [])
                if str(r.get("id")) == pred_id
            ),
            None,
        )
        if isinstance(row, dict):
            if row.get("shadow") or row.get("shadow_reason") == "retracted":
                return None
            stored = row.get("judge_scores_at_creation")
            if isinstance(stored, dict) and stored:
                judge_scores: Dict[str, Any] = stored
            else:
                try:
                    from internal.judges.tracker import evaluate_prediction

                    netuid = row.get("netuid")
                    stub = (
                        {"netuid": netuid, "name": row.get("name")}
                        if netuid is not None
                        else None
                    )
                    subnet = row.get("subnet_snapshot") or stub
                    if not isinstance(subnet, dict):
                        subnet = stub
                    judge_scores = (
                        evaluate_prediction(
                            row,
                            signal_impact=row.get("signal_impact"),
                            subnet=subnet,
                            expert_weights=row.get("weights_at_creation")
                            or row.get("expert_weights"),
                        )
                        or {}
                    )
                except Exception:
                    judge_scores = {}
            open_positions_for_prediction(row, judge_scores)
            _opened_positions.add(pred_id)
    except Exception as exc:
        logger.warning("outbox open_positions failed: %s", exc)
        return {"pending_reason": f"open_positions_failed:{type(exc).__name__}"}
    return None


def _persist_to_drain(
    result: PersistResult,
    *,
    pred_id: str,
    opens_positions: Any,
    prediction: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    if result.outcome is PersistOutcome.REFUSED:
        if result.reason is PersistReason.CONFLICT_ONLY:
            conflicts = result.conflicts or ()
            own_id = pred_id and any(
                c[0] == "id" and str(c[1]) == pred_id for c in conflicts if isinstance(c, tuple)
            )
            if own_id:
                return {"done": True, "reason": "resolved_own_id_conflict"}
            if any(c[0] == "unidentified" for c in conflicts if isinstance(c, tuple)):
                return {"pending_reason": f"refused:{result.reason}"}
            return {"dead_letter": PersistReason.CONFLICT_ONLY.value}
        return {"pending_reason": f"refused:{result.reason}"}
    if result.outcome is not PersistOutcome.APPLIED:
        return {"pending_reason": f"outcome:{result.outcome}"}
    if not result.committed_keys:
        ledger = result.ledger or {}
        preds = ledger.get("predictions") or []
        resolved = ledger.get("resolved") or []
        in_preds = bool(pred_id) and any(
            str(p.get("id")) == pred_id for p in preds if isinstance(p, dict)
        )
        in_resolved = bool(pred_id) and any(
            str(p.get("id")) == pred_id for p in resolved if isinstance(p, dict)
        )
        if in_preds or in_resolved:
            if in_preds and not in_resolved:
                open_fail = _maybe_open_positions_from_drain(
                    result, pred_id=pred_id, opens_positions=opens_positions
                )
                if open_fail:
                    return open_fail
            return {"done": True, "reason": "legacy_dedupe_skip"}
        if _legacy_day_duplicate(prediction, ledger):
            return {"done": True, "reason": "legacy_duplicate"}
        return {"dead_letter": "empty_committed_keys"}
    open_fail = _maybe_open_positions_from_drain(
        result, pred_id=pred_id, opens_positions=opens_positions
    )
    if open_fail:
        return open_fail
    return {"done": True, "reason": "mirrored"}


def _drain_decision(
    writer: Any,
    payload: Dict[str, Any],
    *,
    pick_date: str,
    today_utc: str,
) -> Dict[str, Any]:
    if _is_superseded(writer, pick_date, payload):
        return {"done": True, "reason": "superseded"}
    if pick_date and pick_date < today_utc:
        return {"done": True, "reason": "past_date_mirror_skipped"}
    row = payload.get("daily_pick_row")
    if not isinstance(row, dict):
        return {"dead_letter": "missing_daily_pick_row"}
    if payload.get("decision_seq") is not None:
        row = {**row, "decision_seq": payload["decision_seq"]}
    from internal.council import daily_pick_engine as dpe

    records = dpe._load()
    op_date = str(row.get("date") or pick_date)
    if row.get("scheduler_hold"):
        # A hold is a placeholder: it may replace only another hold or a data HOLD.
        current = dpe._find_today(records, op_date)
        if current is not None and dpe._is_real_row(current):
            return {"done": True, "reason": "hold_skipped_real_row"}
    records = dpe._upsert_today(records, row)
    if not dpe._save(records, target_date=op_date, source="ledger_outbox"):
        return {"pending_reason": "daily_pick_save_refused"}
    return {"done": True, "reason": "decision_mirrored"}


def _retire_prediction(data: Dict[str, Any], pred_id: str) -> bool:
    """Mark every row with ``pred_id`` retracted and ungraded, moving pending ones to resolved."""
    pending = data.get("predictions") or []
    resolved = data.get("resolved") or []
    matched = [row for row in [*pending, *resolved] if str(row.get("id")) == pred_id]
    if not matched:
        return False
    for row in matched:
        row.update(
            shadow=True,
            shadow_reason="retracted",
            status="retracted",
            outcome="retracted",
            correct=None,
            actual_pct=None,
            resolved_price=None,
        )
        row.pop("learning_effects", None)
    data["predictions"] = [row for row in pending if str(row.get("id")) != pred_id]
    data["resolved"] = resolved + [row for row in pending if str(row.get("id")) == pred_id]
    return True


def _drain_retraction(
    payload: Dict[str, Any],
    *,
    predictions_path: Optional[str],
    primary_still_pending: bool = False,
) -> Dict[str, Any]:
    pred_id = str(payload.get("prediction_id") or "")
    if not pred_id:
        return {"dead_letter": "missing_prediction_id"}

    def stamp(data, _raw):
        changed = _retire_prediction(data, pred_id)
        if changed:
            from internal.learning.predictions_store import update_stats

            update_stats(data)
        keys = [pred_id] if changed else []
        return data, keys, []

    from internal.learning.predictions_store import mutate_predictions

    result = mutate_predictions(
        stamp,
        path=predictions_path,
        caller="council_ledger_outbox",
        trigger="retraction_stamp",
    )
    if result.outcome is PersistOutcome.APPLIED:
        if not result.committed_keys:
            ledger = result.ledger or {}
            already = False
            for bucket in ("predictions", "resolved"):
                for row in ledger.get(bucket) or []:
                    if not isinstance(row, dict):
                        continue
                    if str(row.get("id")) != pred_id:
                        continue
                    if row.get("shadow_reason") == "retracted":
                        already = True
                        break
                if already:
                    break
            if not already and primary_still_pending:
                return {"pending_reason": "prediction_not_on_disk"}
        try:
            from internal.judges.portfolios import close_open_positions_for_retracted

            close_open_positions_for_retracted(
                pred_id,
                netuid=payload.get("netuid"),
            )
        except Exception as exc:
            logger.warning("outbox retract close_positions failed: %s", exc)
            return {"pending_reason": f"retract_close_failed:{type(exc).__name__}"}
        return {"done": True, "reason": "retraction_stamped"}
    return {"pending_reason": f"retraction:{result.reason}"}
