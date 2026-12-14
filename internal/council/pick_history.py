"""Pick-of-the-Hour outcome tracking + success metric."""

from __future__ import annotations

import functools
import json
import logging
import os
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from internal.file_utils import file_lock, safe_write_json
from internal.judges.postmortems import normalize_prediction_id

logger = logging.getLogger(__name__)

PICK_HISTORY_PATH = os.environ.get("PICK_HISTORY_PATH", os.path.join("data", "pick_history.json"))


def _serialized_writer(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Hold the pick-history file lock across a whole read-modify-write.

    Without it, the resolver thread and the scheduler thread each load the file,
    change it, and save it, so one save silently overwrites the other.
    """

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        with file_lock(PICK_HISTORY_PATH):
            return fn(*args, **kwargs)

    return wrapper


class PickHistoryUnreadable(Exception):
    """Raised when the pick-history file exists but cannot be read."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def observe_pick_history() -> Dict[str, Any]:
    try:
        with open(PICK_HISTORY_PATH, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return {"kind": "missing", "data": {"active": None, "history": []}, "error": "missing"}
    except Exception as exc:
        return {"kind": "unreadable", "data": {}, "error": f"{type(exc).__name__}: {exc}"}
    if not isinstance(data, dict):
        return {"kind": "unreadable", "data": {}, "error": "pick history root must be an object"}
    active = data.get("active", None)
    history = data.get("history", [])
    if active is not None and not isinstance(active, dict):
        return {"kind": "unreadable", "data": {}, "error": "pick history active must be an object or null"}
    if not isinstance(history, list):
        return {"kind": "unreadable", "data": {}, "error": "pick history history must be a list"}
    if "active" not in data or "history" not in data:
        data = dict(data)
        data.setdefault("active", None)
        data.setdefault("history", [])
    return {"kind": "readable", "data": data, "error": None}


def _load() -> Dict[str, Any]:
    """Degraded read for display: never raise, never rewrite a corrupt file."""
    obs = observe_pick_history()
    if obs.get("kind") == "readable":
        return obs["data"]
    return {"active": None, "history": []}


def _load_for_write() -> Dict[str, Any]:
    obs = observe_pick_history()
    if obs.get("kind") == "unreadable":
        raise PickHistoryUnreadable(obs.get("error") or "unreadable pick history")
    return obs.get("data") or {"active": None, "history": []}


def _save(data: Dict[str, Any]) -> None:
    safe_write_json(PICK_HISTORY_PATH, data, indent=2)


def _retire_active(store: Dict[str, Any], *, reason: str) -> None:
    active = store.get("active")
    if not isinstance(active, dict) or active.get("finalized"):
        return
    active = dict(active)
    active["finalized"] = True
    active["success"] = None
    active["outcome"] = reason
    active["resolved_at"] = _now_iso()
    store.setdefault("history", []).insert(0, active)
    store["active"] = None


@_serialized_writer
def record_hour_pick(
    pick: Dict[str, Any],
    subnet: Dict[str, Any],
    *,
    prediction_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Track the #1 hour pick entry price; links to learning-loop prediction id."""
    if not isinstance(pick, dict) or not isinstance(subnet, dict):
        return None
    netuid = subnet.get("netuid") or pick.get("netuid")
    if netuid is None:
        return None
    try:
        entry_price = float(subnet.get("price", 0) or 0)
    except (TypeError, ValueError):
        entry_price = 0.0
    if entry_price <= 0:
        return None

    norm_id = normalize_prediction_id(prediction_id)
    if norm_id is None:
        return None

    store = _load_for_write()
    # A stale call for an already finalized pick must not retire the live one or resurrect it.
    finalized = next(
        (
            row for row in store.get("history") or []
            if isinstance(row, dict) and normalize_prediction_id(row.get("prediction_id")) == norm_id
        ),
        None,
    )
    if finalized is not None:
        return finalized
    active = store.get("active")
    if (
        isinstance(active, dict)
        and not active.get("finalized")
        and normalize_prediction_id(active.get("prediction_id")) == norm_id
    ):
        return active
    _retire_active(store, reason="replaced")

    row = {
        "netuid": netuid,
        "name": pick.get("name") or subnet.get("name") or f"SN{netuid}",
        "entry_price": entry_price,
        "picked_at": _now_iso(),
        "prediction_id": prediction_id,
        "direction": pick.get("direction") or pick.get("action"),
        "confidence": pick.get("confidence", pick.get("final_confidence")),
        "finalized": False,
    }
    store["active"] = row
    _save(store)
    return row


def finalize_from_prediction(prediction: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Move active hour pick to history when its prediction resolves."""
    # Rows that are not hour picks have nothing to finalize, so they never take the lock.
    if not isinstance(prediction, dict):
        return None
    if str(prediction.get("horizon_type") or "") != "hour":
        return None
    return _finalize_hour_pick_locked(prediction)


@_serialized_writer
def _finalize_hour_pick_locked(prediction: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Read-modify-write for finalize. Callers hold the lock through the decorator."""
    store = _load_for_write()
    active = store.get("active")
    if not isinstance(active, dict) or active.get("finalized"):
        return None

    raw_pred_id, raw_active_id = prediction.get("id"), active.get("prediction_id")
    if raw_pred_id is not None or raw_active_id is not None:
        pred_id = normalize_prediction_id(raw_pred_id)
        active_id = normalize_prediction_id(raw_active_id)
        if pred_id is None or active_id is None or pred_id != active_id:
            return None
    elif active.get("netuid") != prediction.get("netuid"):
        return None

    row = dict(active)
    row["finalized"] = True
    row["resolved_at"] = prediction.get("resolved_at") or _now_iso()
    row["exit_price"] = prediction.get("resolved_price")
    row["actual_pct"] = prediction.get("actual_pct")
    correct = prediction.get("correct")
    row["success"] = bool(correct) if correct is not None else None
    row["outcome"] = prediction.get("outcome")

    store.setdefault("history", []).insert(0, row)
    store["active"] = None
    _save(store)
    return row


def has_prediction(prediction_id: Any) -> bool:
    """True when this prediction id is the active row or a finalized history row."""
    norm_id = normalize_prediction_id(prediction_id)
    if norm_id is None:
        return False
    obs = observe_pick_history()
    if obs.get("kind") == "unreadable":
        raise PickHistoryUnreadable(obs.get("error") or "unreadable pick history")
    store = obs.get("data") or {"active": None, "history": []}
    active = store.get("active")
    if isinstance(active, dict) and normalize_prediction_id(active.get("prediction_id")) == norm_id:
        return True
    for row in store.get("history") or []:
        if isinstance(row, dict) and normalize_prediction_id(row.get("prediction_id")) == norm_id:
            return True
    return False


def settle_hour_pick_history(stored: Any, pick: Dict[str, Any], subnet_row: Dict[str, Any]) -> str:
    """Make pick history agree with a ledger write; return the hour-pick outcome.

    `stored` is the PickRecord from record_pick. A duplicate repairs the history row from
    the stored prediction, since the first write of the hour may have failed after the
    ledger commit. Returns "indeterminate" when history cannot be shown to hold the pick,
    "committed_positions_pending" when ledger and history both hold a pick whose judge
    positions are still open to reconcile, otherwise the record kind.
    """
    stored_kind = getattr(stored.kind, "value", stored.kind)
    if stored_kind in ("skipped", "duplicate") and stored.reason == "duplicate":
        from internal.learning.predictions_store import pending_hour_prediction

        prediction = stored.prediction
        netuid = subnet_row.get("netuid") or pick.get("netuid")
        if netuid is None and isinstance(pick.get("subnet"), dict):
            netuid = pick["subnet"].get("netuid")
        prediction = prediction or pending_hour_prediction(netuid)
        pred_id = prediction.get("id") if isinstance(prediction, dict) else None
        try:
            if pred_id is not None and not has_prediction(pred_id):
                try:
                    stored_pick = {
                        "netuid": prediction.get("netuid"),
                        "name": prediction.get("name"),
                        "direction": prediction.get("direction"),
                        "confidence": prediction.get("pick_confidence"),
                    }
                    stored_subnet = {
                        "netuid": prediction.get("netuid"),
                        "name": prediction.get("name"),
                        "price": prediction.get("reference_price"),
                    }
                    written = record_hour_pick(stored_pick, stored_subnet, prediction_id=pred_id)
                except Exception as exc:
                    logger.warning("pick_history repair failed: %s", exc)
                    return "indeterminate"
                if written is None or not has_prediction(pred_id):
                    return "indeterminate"
            elif pred_id is not None and not has_prediction(pred_id):
                return "indeterminate"
            elif pred_id is None:
                return "indeterminate"
        except PickHistoryUnreadable as exc:
            logger.warning("pick_history unreadable: %s", exc)
            return "indeterminate"
        return stored_kind
    if stored.ledger_committed:
        pred_id = stored.prediction.get("id") if stored.prediction else None
        if pred_id is None:
            if stored_kind == "indeterminate":
                logger.warning("hour pick record indeterminate: %s", stored.reason)
            return stored_kind
        try:
            written = record_hour_pick(pick, subnet_row, prediction_id=pred_id)
            if written is None or not has_prediction(pred_id):
                return "indeterminate"
        except Exception as exc:
            logger.warning("pick_history record failed: %s", exc)
            return "indeterminate"
        if stored_kind == "indeterminate":
            logger.warning("hour pick committed with judge positions pending: %s", stored.reason)
            return "committed_positions_pending"
    if stored_kind == "indeterminate":
        logger.warning("hour pick record indeterminate: %s", stored.reason)
    if stored_kind == "skipped" and str(stored.reason).startswith("ledger_"):
        return "failed"
    return stored_kind


def get_history(limit: int = 20) -> Dict[str, Any]:
    """Return the active pick, recent finalized history, and aggregate stats."""
    store = _load()
    history: List[Dict[str, Any]] = list(store.get("history") or [])
    finalized = [row for row in history if isinstance(row, dict) and row.get("finalized")]
    graded = [row for row in finalized if row.get("success") is not None]
    total = len(graded)
    wins = sum(1 for row in graded if row.get("success"))
    success_rate = round(wins / total * 100.0, 1) if total else 0.0
    return {
        "active": store.get("active"),
        "history": finalized[:limit],
        "stats": {
            "total": total,
            "wins": wins,
            "losses": total - wins,
            "success_rate": success_rate,
        },
    }


if __name__ == "__main__":
    store_path = "/tmp/pick_history_selfcheck.json"
    os.environ["PICK_HISTORY_PATH"] = store_path
    rec = record_hour_pick(
        {"confidence": 0.8, "action": "long"},
        {"netuid": 1, "name": "Alpha", "price": 100.0},
        prediction_id="p1",
    )
    assert rec and rec["netuid"] == 1
    fin = finalize_from_prediction(
        {
            "id": "p1",
            "horizon_type": "hour",
            "netuid": 1,
            "correct": True,
            "outcome": "hit",
            "actual_pct": 2.0,
            "resolved_price": 102.0,
        }
    )
    assert fin and fin["success"] is True
    stats = get_history()
    assert stats["stats"]["wins"] == 1
    print("pick_history self-check ok")
