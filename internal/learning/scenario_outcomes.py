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
Stamp = Tuple[str, str, Dict[str, Any], str, Optional[str]]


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


# The fields this module reads. Bodies are large, and the backfill runs every minute.
_FIELDS = (
    "id", "status", "outcome", "correct", "actual_pct", "predicted_pct",
    "netuid", "horizon_type", "scenario_id", "name",
)


def _load_prediction_buckets() -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    from internal.learning.predictions_store import pending_rows, resolved_rows

    resolved: List[Dict[str, Any]] = []
    pending: List[Dict[str, Any]] = []
    seen = set()
    for bucket, rows in (("resolved", resolved_rows()), ("predictions", pending_rows())):
        for row in rows:
            pred = {field: row[field] for field in _FIELDS if field in row}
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


def _reserved_sids_from_pending(pending_preds: Optional[List[Dict[str, Any]]]) -> set:
    return {
        str(p["scenario_id"])
        for p in (pending_preds or [])
        if p.get("scenario_id") not in (None, "")
    }


def stamp_kind(
    prediction: Dict[str, Any],
    scenario: Dict[str, Any],
    rows: Optional[List[Dict[str, Any]]] = None,
    *,
    owner_by_pid: Optional[Dict[str, Dict[str, Any]]] = None,
    reserved_sids: Optional[set] = None,
) -> Optional[str]:
    """How this prediction would stamp this scenario. None if it must not."""
    if rows is None and owner_by_pid is None:
        rows = scenario_memory.list_scenarios()
    pid = scenario_memory._norm_pid(prediction.get("id"))
    if not scenario_memory.can_grade(
        rows or [], scenario, pid or None, record=False, owner_by_pid=owner_by_pid
    ):
        return None
    sid = prediction.get("scenario_id")
    if sid is not None and sid != "" and str(scenario.get("id")) == str(sid):
        return "exact"
    if pid and scenario_memory._row_pid(scenario) == pid:
        return "exact"
    existing_pid = scenario_memory._row_pid(scenario)
    if existing_pid:
        return None
    if sid is not None:
        return None
    if (
        reserved_sids
        and scenario.get("id") is not None
        and str(scenario.get("id")) in reserved_sids
    ):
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


def _name_only_refused(
    prediction: Dict[str, Any],
    scenario: Dict[str, Any],
    rows: Optional[List[Dict[str, Any]]] = None,
    *,
    owner_by_pid: Optional[Dict[str, Dict[str, Any]]] = None,
    reserved_sids: Optional[set] = None,
) -> bool:
    if (
        stamp_kind(
            prediction,
            scenario,
            rows=rows,
            owner_by_pid=owner_by_pid,
            reserved_sids=reserved_sids,
        )
        is not None
    ):
        return False
    if scenario_memory._row_pid(scenario):
        return False
    if prediction.get("scenario_id") is not None:
        return False
    if (
        reserved_sids
        and scenario.get("id") is not None
        and str(scenario.get("id")) in reserved_sids
    ):
        return False
    pid = scenario_memory._norm_pid(prediction.get("id"))
    if pid:
        if rows is None and owner_by_pid is None:
            rows = scenario_memory.list_scenarios()
        owner = (
            owner_by_pid.get(pid)
            if owner_by_pid is not None
            else scenario_memory.canonical_owner(rows or [], pid)
        )
        if owner is not None:
            return False
    name = scenario.get("name")
    if name is None or prediction.get("name") != name:
        return False
    netuid = prediction.get("netuid")
    scen_netuid = _netuid_of(scenario)
    return netuid is None or scen_netuid is None or scen_netuid != netuid


class _PendingIndex:
    def __init__(
        self,
        scenarios: List[Dict[str, Any]],
        pending_preds: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        self._rows = scenarios
        self._owners = scenario_memory.build_owner_map(scenarios)
        self._reserved = _reserved_sids_from_pending(pending_preds)
        self._by_id: Dict[Any, Dict[str, Any]] = {}
        self._by_name_netuid: Dict[Any, List[Dict[str, Any]]] = {}
        self._stamped: set = set()
        for s in scenarios:
            sid = s.get("id")
            if sid is not None:
                self._by_id.setdefault(str(sid), s)
                self._by_id.setdefault(sid, s)
            if s.get("outcome"):
                continue
            pid = scenario_memory._row_pid(s)
            name = s.get("name")
            netuid = _netuid_of(s)
            reserved = sid is not None and str(sid) in self._reserved
            if name is not None and netuid is not None and not pid and not reserved:
                self._by_name_netuid.setdefault((name, netuid), []).append(s)

    def owns_pid(self, pid: Any) -> bool:
        norm = scenario_memory._norm_pid(pid)
        return bool(norm and norm in self._owners)

    def _latest_pending(self, bucket: Optional[List[Dict[str, Any]]]) -> Optional[Dict[str, Any]]:
        for s in reversed(bucket or []):
            if id(s) not in self._stamped and not s.get("outcome"):
                return s
        return None

    def stamp(self, pred: Dict[str, Any], label: str) -> Optional[Stamp]:
        """Stamp an existing blank scenario; never mint a new row during backfill."""
        meta = _metadata_from_prediction(pred)
        sid = pred.get("scenario_id")
        pid = scenario_memory._norm_pid(pred.get("id"))
        if sid is not None:
            linked = (self._by_id.get(str(sid)) or self._by_id.get(sid)) if sid != "" else None
            if linked is not None:
                if linked.get("outcome") is not None and pid and self._owners.get(pid) is linked:
                    return None
                if scenario_memory.can_grade(
                    self._rows, linked, pid or None, record=True, owner_by_pid=self._owners
                ):
                    if linked.get("outcome") is None and id(linked) not in self._stamped:
                        return self._record(linked, label, meta, "exact", pid)
                    return None
            # Refused or missing sid: redirect only to pending canonical pid owner, never heuristic.
            if pid and pid in self._owners:
                owner = self._owners[pid]
                if (
                    owner is not linked
                    and owner.get("outcome") is None
                    and id(owner) not in self._stamped
                    and scenario_memory.can_grade(
                        self._rows, owner, pid, record=True, owner_by_pid=self._owners
                    )
                ):
                    return self._record(owner, label, meta, "exact", pid)
            return None

        if pid and pid in self._owners:
            owner = self._owners[pid]
            if owner.get("outcome") is not None or id(owner) in self._stamped:
                return None
            if not scenario_memory.can_grade(
                self._rows, owner, pid, record=True, owner_by_pid=self._owners
            ):
                return None
            return self._record(owner, label, meta, "exact", pid)

        name = pred.get("name")
        netuid = pred.get("netuid")
        if name is None or netuid is None:
            return None
        target = self._latest_pending(self._by_name_netuid.get((name, netuid)))
        if target is None:
            return None
        if not scenario_memory.can_grade(
            self._rows, target, pid or None, record=True, owner_by_pid=self._owners
        ):
            return None
        return self._record(target, label, meta, "heuristic", pid)

    def _record(
        self,
        scenario: Dict[str, Any],
        label: str,
        meta: Dict[str, Any],
        match: str,
        pid: str = "",
    ) -> Optional[Stamp]:
        scenario_id = scenario.get("id")
        if scenario_id is None:
            return None
        scenario_memory.stamp_outcome(scenario, label, meta)
        self._stamped.add(id(scenario))
        if pid and pid not in self._owners:
            self._owners[pid] = scenario
        return str(scenario_id), label, meta, match, None


def _preds_link_scenario(
    scenario: Dict[str, Any],
    preds: List[Dict[str, Any]],
    rows: Optional[List[Dict[str, Any]]] = None,
    *,
    owner_by_pid: Optional[Dict[str, Dict[str, Any]]] = None,
    reserved_sids: Optional[set] = None,
) -> List[Dict[str, Any]]:
    linked: List[Dict[str, Any]] = []
    for p in preds:
        if (
            stamp_kind(
                p,
                scenario,
                rows=rows,
                owner_by_pid=owner_by_pid,
                reserved_sids=reserved_sids,
            )
            is not None
        ):
            linked.append(p)
    return linked


def _classify_unresolvable(
    scenario: Dict[str, Any],
    resolved: List[Dict[str, Any]],
    rows: Optional[List[Dict[str, Any]]] = None,
    *,
    owner_by_pid: Optional[Dict[str, Dict[str, Any]]] = None,
    reserved_sids: Optional[set] = None,
) -> Dict[str, Any]:
    """Caller already excluded scenarios still awaiting an open prediction."""
    sid = scenario.get("id")
    name = scenario.get("name")
    if rows is None and owner_by_pid is None:
        rows = scenario_memory.list_scenarios()
    if owner_by_pid is None and rows is not None:
        owner_by_pid = scenario_memory.build_owner_map(rows)
    linked = _preds_link_scenario(
        scenario,
        resolved,
        rows=rows,
        owner_by_pid=owner_by_pid,
        reserved_sids=reserved_sids,
    )
    resolved_ids = {
        pid
        for pid in (scenario_memory._norm_pid(p.get("id")) for p in resolved)
        if pid
    }
    row_pid = scenario_memory._row_pid(scenario)
    owner = (
        owner_by_pid.get(row_pid)
        if (row_pid and owner_by_pid is not None)
        else (scenario_memory.canonical_owner(rows or [], row_pid) if row_pid else None)
    )
    if (
        row_pid
        and row_pid in resolved_ids
        and owner is not None
        and owner.get("outcome") is not None
        and not linked
    ):
        return {
            "scenario_id": sid,
            "name": name,
            "reason": "prediction_already_graded",
        }
    if not linked and any(
        _name_only_refused(
            p,
            scenario,
            rows=rows,
            owner_by_pid=owner_by_pid,
            reserved_sids=reserved_sids,
        )
        for p in resolved
    ):
        return {
            "scenario_id": sid,
            "name": name,
            "reason": "name_only_refused",
        }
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
    rows: Optional[List[Dict[str, Any]]] = None,
    *,
    owner_by_pid: Optional[Dict[str, Dict[str, Any]]] = None,
    reserved_sids: Optional[set] = None,
) -> bool:
    return bool(
        _preds_link_scenario(
            scenario,
            pending_preds,
            rows=rows,
            owner_by_pid=owner_by_pid,
            reserved_sids=reserved_sids,
        )
    )


def _scenario_awaiting_backfill(
    scenario: Dict[str, Any],
    resolved: List[Dict[str, Any]],
    rows: Optional[List[Dict[str, Any]]] = None,
    *,
    owner_by_pid: Optional[Dict[str, Dict[str, Any]]] = None,
    reserved_sids: Optional[set] = None,
) -> bool:
    if scenario.get("id") is None:
        return False
    return any(
        stamp_kind(
            p,
            scenario,
            rows=rows,
            owner_by_pid=owner_by_pid,
            reserved_sids=reserved_sids,
        )
        is not None
        and _outcome_label(p)
        for p in resolved
    )


def list_unresolvable_scenarios(
    scenarios: Optional[List[Dict[str, Any]]] = None,
    resolved: Optional[List[Dict[str, Any]]] = None,
    pending_preds: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Pending scenarios that cannot be stamped from current prediction store."""
    if scenarios is None:
        scenarios = scenario_memory.list_scenarios()
    if resolved is None or pending_preds is None:
        resolved, pending_preds = _load_prediction_buckets()
    owners = scenario_memory.build_owner_map(scenarios)
    reserved_sids = _reserved_sids_from_pending(pending_preds)
    out: List[Dict[str, Any]] = []
    for s in scenarios:
        if s.get("outcome"):
            continue
        if _scenario_awaiting_prediction(
            s, pending_preds, rows=scenarios, owner_by_pid=owners, reserved_sids=reserved_sids
        ):
            continue
        if _scenario_awaiting_backfill(
            s, resolved, rows=scenarios, owner_by_pid=owners, reserved_sids=reserved_sids
        ):
            continue
        out.append(
            _classify_unresolvable(
                s, resolved, rows=scenarios, owner_by_pid=owners, reserved_sids=reserved_sids
            )
        )
    return out


def backfill_scenario_outcomes_from_predictions() -> Dict[str, Any]:
    """Stamp scenario rows from resolved predictions (idempotent).

    Updates existing rows only and never mints duplicate outcome rows.
    """
    rows = scenario_memory.list_scenarios()
    pending_before = sum(1 for s in rows if not s.get("outcome"))
    if pending_before == 0:
        return {
            "updated": 0,
            "pending_before": 0,
            "pending_after": 0,
            "unresolvable_count": 0,
        }

    resolved_preds, pending_preds = _load_prediction_buckets()
    labelled = [
        (pred, label)
        for pred in resolved_preds
        for label in (_outcome_label(pred),)
        if label
    ]

    index = _PendingIndex(rows, pending_preds=pending_preds)
    ordered = sorted(
        labelled,
        key=lambda item: 0
        if (item[0].get("scenario_id") is not None or index.owns_pid(item[0].get("id")))
        else 1,
    )
    stamps = [
        stamp
        for pred, label in ordered
        for stamp in (index.stamp(pred, label),)
        if stamp is not None
    ]
    if not stamps:
        updated = 0
        after_rows = rows
    else:
        updated = scenario_memory.apply_stamps(stamps)
        after_rows = scenario_memory.list_scenarios()

    pending_after = sum(1 for s in after_rows if not s.get("outcome"))
    unresolvable = list_unresolvable_scenarios(
        scenarios=after_rows, resolved=resolved_preds, pending_preds=pending_preds
    )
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
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(tmp, "w") as f:
            json.dump(payload, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        raise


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
        owners = scenario_memory.build_owner_map(scenarios)
        reserved_sids = _reserved_sids_from_pending(pending_preds)
        for s in pending_scenarios:
            if _scenario_awaiting_prediction(
                s, pending_preds, rows=scenarios, owner_by_pid=owners, reserved_sids=reserved_sids
            ):
                continue
            if _scenario_awaiting_backfill(
                s, resolved_preds, rows=scenarios, owner_by_pid=owners, reserved_sids=reserved_sids
            ):
                continue
            unresolvable.append(
                _classify_unresolvable(
                    s,
                    resolved_preds,
                    rows=scenarios,
                    owner_by_pid=owners,
                    reserved_sids=reserved_sids,
                )
            )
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
