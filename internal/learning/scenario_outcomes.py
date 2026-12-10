"""Wire scenario-memory outcomes from resolved predictions (Phase N2 / §16.1)."""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from internal.council import scenario_memory
from internal.job_scheduler import cancel_job, schedule_interval_seconds

logger = logging.getLogger(__name__)

_SKIP_OUTCOMES = frozenset({"duplicate", "expired", "ungradeable"})
JOB_ID = "scenario_outcomes_backfill"
_BACKFILL_LOCK = threading.Lock()
Stamp = Tuple[str, str, Dict[str, Any], str]


def _outcome_label(prediction: Dict[str, Any]) -> Optional[str]:
    if prediction.get("outcome") in _SKIP_OUTCOMES:
        return None
    correct = prediction.get("correct")
    if correct is True:
        return "correct"
    if correct is False:
        return "wrong"
    raw = str(prediction.get("outcome") or "").lower()
    if raw in {"hit", "correct", "win"}:
        return "correct"
    if raw in {"miss", "wrong", "loss"}:
        return "wrong"
    return None


def _load_prediction_buckets() -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    try:
        from internal.learning.predictions_store import load_predictions

        data = load_predictions()
    except Exception as exc:
        logger.warning("scenario outcome backfill: predictions load failed: %s", exc)
        return [], []

    resolved: List[Dict[str, Any]] = []
    pending: List[Dict[str, Any]] = []
    seen = set()
    for bucket in ("resolved", "predictions"):
        for pred in data.get(bucket, []) or []:
            if not isinstance(pred, dict):
                continue
            pid = pred.get("id")
            if pid and pid in seen:
                continue
            if pid:
                seen.add(pid)
            status = pred.get("status")
            if status == "resolved" or bucket == "resolved":
                resolved.append(pred)
            elif status in (None, "pending"):
                pending.append(pred)
    return resolved, pending


def _resolved_predictions() -> List[Dict[str, Any]]:
    resolved, _ = _load_prediction_buckets()
    return resolved


def _metadata_from_prediction(prediction: Dict[str, Any]) -> Dict[str, Any]:
    return {
        k: v
        for k, v in {
            "prediction_id": prediction.get("id"),
            "actual_pct": prediction.get("actual_pct"),
            "predicted_pct": prediction.get("predicted_pct"),
            "netuid": prediction.get("netuid"),
            "horizon_type": prediction.get("horizon_type"),
            "backfilled": True,
        }.items()
        if v is not None
    }


def _pending_scenarios() -> List[Dict[str, Any]]:
    snap = scenario_memory.get_memory_snapshot()
    return [s for s in (snap.get("scenarios") or []) if not s.get("outcome")]


def _netuid_of(scenario: Dict[str, Any]) -> Any:
    feats = scenario.get("features") or {}
    meta = scenario.get("metadata") or {}
    return feats.get("netuid", meta.get("netuid"))


def stamp_kind(
    prediction: Dict[str, Any],
    scenario: Dict[str, Any],
    rows: Optional[List[Dict[str, Any]]] = None,
) -> Optional[str]:
    """How this prediction would stamp this scenario. None if it must not."""
    rows = rows if rows is not None else scenario_memory.list_scenarios()
    pid = prediction.get("id")
    if not scenario_memory.can_grade(rows, scenario, pid, record=False):
        return None
    sid = prediction.get("scenario_id")
    if sid and str(scenario.get("id")) == str(sid):
        return "exact"
    if pid and (scenario.get("metadata") or {}).get("prediction_id") == pid:
        return "exact"
    existing_pid = (scenario.get("metadata") or {}).get("prediction_id")
    if existing_pid:
        return None
    if sid:
        return None
    name = prediction.get("name")
    netuid = prediction.get("netuid")
    scen_netuid = _netuid_of(scenario)
    if (
        name is not None
        and netuid is not None
        and scenario.get("name") == name
        and scen_netuid is not None
        and scen_netuid == netuid
    ):
        return "heuristic"
    return None


def _name_only_refused(prediction: Dict[str, Any], scenario: Dict[str, Any]) -> bool:
    if stamp_kind(prediction, scenario) is not None:
        return False
    name = scenario.get("name")
    return name is not None and prediction.get("name") == name


class _PendingIndex:
    def __init__(self, scenarios: List[Dict[str, Any]]) -> None:
        self._rows = scenarios
        self._by_id: Dict[Any, Dict[str, Any]] = {}
        self._by_pid: Dict[Any, List[Dict[str, Any]]] = {}
        self._by_name_netuid: Dict[Any, List[Dict[str, Any]]] = {}
        self._claimed: Dict[Any, Dict[str, Any]] = {}
        self._stamped: set = set()
        for s in scenarios:
            self._by_id.setdefault(s.get("id"), s)
            pid = (s.get("metadata") or {}).get("prediction_id")
            if pid and pid not in self._claimed:
                self._claimed[pid] = s
            if s.get("outcome"):
                continue
            if pid:
                self._by_pid.setdefault(pid, []).append(s)
            name = s.get("name")
            netuid = _netuid_of(s)
            if name is not None and netuid is not None and not pid:
                self._by_name_netuid.setdefault((name, netuid), []).append(s)

    def _latest_pending(self, bucket: Optional[List[Dict[str, Any]]]) -> Optional[Dict[str, Any]]:
        for s in reversed(bucket or []):
            if id(s) not in self._stamped and not s.get("outcome"):
                return s
        return None

    def stamp(self, pred: Dict[str, Any], label: str) -> Optional[Stamp]:
        """Stamp an existing blank scenario; never mint a new row during backfill."""
        meta = _metadata_from_prediction(pred)
        sid = pred.get("scenario_id")
        pid = pred.get("id")
        if sid:
            linked = self._by_id.get(str(sid)) or self._by_id.get(sid)
            if linked is None:
                return None
            if not scenario_memory.can_grade(self._rows, linked, pid):
                return None
            if linked.get("outcome") or id(linked) in self._stamped:
                return None
            return self._record(linked, label, meta, "exact")

        name = pred.get("name")
        netuid = pred.get("netuid")
        target = None
        match = "exact"
        if pid:
            if pid in self._claimed:
                claimed = self._claimed[pid]
                if not scenario_memory.can_grade(self._rows, claimed, pid):
                    return None
                target = self._latest_pending(self._by_pid.get(pid))
                if target is None:
                    return None
            else:
                target = self._latest_pending(self._by_pid.get(pid))
        if target is None and name is not None and netuid is not None:
            if pid and pid in self._claimed:
                return None
            target = self._latest_pending(self._by_name_netuid.get((name, netuid)))
            match = "heuristic"
        if target is None:
            return None
        if not scenario_memory.can_grade(self._rows, target, pid):
            return None
        return self._record(target, label, meta, match)

    def _record(
        self, scenario: Dict[str, Any], label: str, meta: Dict[str, Any], match: str
    ) -> Optional[Stamp]:
        scenario_memory.stamp_outcome(scenario, label, meta)
        self._stamped.add(id(scenario))
        scenario_id = scenario.get("id")
        if scenario_id is None:
            return None
        return str(scenario_id), label, meta, match


def _preds_link_scenario(
    scenario: Dict[str, Any],
    preds: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    linked: List[Dict[str, Any]] = []
    for p in preds:
        if stamp_kind(p, scenario) is not None:
            linked.append(p)
    return linked


def _classify_unresolvable(
    scenario: Dict[str, Any],
    resolved: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Caller already excluded scenarios still awaiting an open prediction."""
    sid = scenario.get("id")
    name = scenario.get("name")
    resolved_ids = {p.get("id") for p in resolved if p.get("id") is not None}
    row_pid = (scenario.get("metadata") or {}).get("prediction_id")
    if row_pid and row_pid in resolved_ids and not _preds_link_scenario(scenario, resolved):
        return {
            "scenario_id": sid,
            "name": name,
            "reason": "prediction_already_graded",
        }
    if any(_name_only_refused(p, scenario) for p in resolved):
        if not _preds_link_scenario(scenario, resolved):
            return {
                "scenario_id": sid,
                "name": name,
                "reason": "name_only_refused",
            }
    linked = _preds_link_scenario(scenario, resolved)
    if not linked:
        return {
            "scenario_id": sid,
            "name": name,
            "reason": "no_matching_prediction",
        }

    ungradeable = None
    missing = None
    for p in linked:
        if _outcome_label(p):
            continue
        if p.get("outcome") in _SKIP_OUTCOMES:
            ungradeable = p
            continue
        if missing is None:
            missing = p
    if ungradeable is not None and missing is None and not any(_outcome_label(p) for p in linked):
        return {
            "scenario_id": sid,
            "name": name,
            "reason": "prediction_ungradeable",
            "prediction_id": ungradeable.get("id"),
            "outcome": ungradeable.get("outcome"),
        }
    if any(_outcome_label(p) for p in linked):
        graded = next(p for p in linked if _outcome_label(p))
        return {
            "scenario_id": sid,
            "name": name,
            "reason": "match_failed",
            "prediction_id": graded.get("id"),
        }
    if missing is not None:
        return {
            "scenario_id": sid,
            "name": name,
            "reason": "prediction_missing_grade",
            "prediction_id": missing.get("id"),
        }
    return {
        "scenario_id": sid,
        "name": name,
        "reason": "no_matching_prediction",
    }


def _scenario_awaiting_prediction(
    scenario: Dict[str, Any],
    pending_preds: List[Dict[str, Any]],
) -> bool:
    return bool(_preds_link_scenario(scenario, pending_preds))


def _scenario_awaiting_backfill(
    scenario: Dict[str, Any],
    resolved: List[Dict[str, Any]],
) -> bool:
    if scenario.get("id") is None:
        return False
    return any(
        stamp_kind(p, scenario) is not None and _outcome_label(p) for p in resolved
    )


def list_unresolvable_scenarios() -> List[Dict[str, Any]]:
    """Pending scenarios that cannot be stamped from current prediction store."""
    resolved, pending_preds = _load_prediction_buckets()
    out: List[Dict[str, Any]] = []
    for s in _pending_scenarios():
        if _scenario_awaiting_prediction(s, pending_preds):
            continue
        if _scenario_awaiting_backfill(s, resolved):
            continue
        out.append(_classify_unresolvable(s, resolved))
    return out


def backfill_scenario_outcomes_from_predictions() -> Dict[str, Any]:
    """Stamp scenario rows from resolved predictions (idempotent).

    Updates existing rows only and never mints duplicate outcome rows.
    """
    pending_before = _pending_scenario_count()
    if pending_before == 0:
        return {
            "updated": 0,
            "pending_before": 0,
            "pending_after": 0,
            "unresolvable_count": 0,
        }

    labelled = [
        (pred, label)
        for pred in _resolved_predictions()
        for label in (_outcome_label(pred),)
        if label
    ]

    index = _PendingIndex(scenario_memory.list_scenarios())
    stamps = [
        stamp
        for pred, label in labelled
        for stamp in (index.stamp(pred, label),)
        if stamp is not None
    ]
    if not stamps:
        updated = 0
    else:
        updated = scenario_memory.apply_stamps(stamps)

    pending_after = _pending_scenario_count()
    unresolvable = list_unresolvable_scenarios()
    return {
        "updated": updated,
        "pending_before": pending_before,
        "pending_after": pending_after,
        "unresolvable_count": len(unresolvable),
        "unresolvable": unresolvable[:50],
    }


def _pending_scenario_count() -> int:
    return len(_pending_scenarios())


def backfill_interval_seconds() -> float:
    try:
        return max(15.0, float(os.environ.get("SCENARIO_BACKFILL_INTERVAL_SECONDS", "60")))
    except (TypeError, ValueError):
        return 60.0


def tick_marker_path() -> str:
    base = os.path.dirname(scenario_memory.SCENARIO_MEMORY_PATH) or "."
    return os.path.join(base, "scenario_backfill_tick.json")


def _write_tick_marker() -> None:
    path = tick_marker_path()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    payload = {
        "at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "interval_seconds": backfill_interval_seconds(),
    }
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(payload, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def read_tick_marker() -> Optional[Dict[str, Any]]:
    try:
        with open(tick_marker_path(), "r") as handle:
            data = json.load(handle)
        if isinstance(data, dict):
            return data
    except Exception:
        return None
    return None


def _marker_is_stale(marker: Optional[Dict[str, Any]]) -> bool:
    if not marker or not marker.get("at"):
        return True
    try:
        raw = str(marker["at"]).replace("Z", "+00:00")
        stamped = datetime.fromisoformat(raw)
        if stamped.tzinfo is None:
            stamped = stamped.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - stamped).total_seconds()
    except (TypeError, ValueError):
        return True
    return age > 3 * backfill_interval_seconds()


def _backfill_tick() -> None:
    if not _BACKFILL_LOCK.acquire(blocking=False):
        return
    try:
        backfill_scenario_outcomes_from_predictions()
        _write_tick_marker()
    except Exception:
        logger.exception("scenario outcomes backfill tick failed")
    finally:
        _BACKFILL_LOCK.release()


def start_scenario_outcomes_backfill_scheduler(*, start_delay_seconds: float = 0) -> None:
    schedule_interval_seconds(
        JOB_ID,
        _backfill_tick,
        backfill_interval_seconds(),
        start_delay_seconds=start_delay_seconds,
    )


def stop_scenario_outcomes_backfill_scheduler() -> None:
    cancel_job(JOB_ID)


def scenario_outcome_stats() -> Dict[str, Any]:
    """Summary for learning stats / API consumers. Pure read."""
    snap = scenario_memory.get_memory_snapshot()
    scenarios = snap.get("scenarios", []) or []
    pending_scenarios = [s for s in scenarios if not s.get("outcome")]
    resolved = len(scenarios) - len(pending_scenarios)
    unresolvable: List[Dict[str, Any]] = []
    if pending_scenarios:
        resolved_preds, pending_preds = _load_prediction_buckets()
        for s in pending_scenarios:
            if _scenario_awaiting_prediction(s, pending_preds):
                continue
            if _scenario_awaiting_backfill(s, resolved_preds):
                continue
            unresolvable.append(_classify_unresolvable(s, resolved_preds))
    marker = read_tick_marker()
    return {
        "scenario_count": len(scenarios),
        "outcomes_resolved": resolved,
        "outcomes_pending": len(pending_scenarios),
        "unresolvable_count": len(unresolvable),
        "unresolvable": unresolvable[:50],
        "last_scenario": scenarios[-1].get("name") if scenarios else None,
        "last_outcome": scenarios[-1].get("outcome") if scenarios else None,
        "last_updated": (snap.get("meta") or {}).get("last_updated"),
        "stats": snap.get("stats") or {},
        "backfill_last_tick": marker,
        "backfill_stale": _marker_is_stale(marker),
        "refused_grades": scenario_memory.refused_grades(),
    }
