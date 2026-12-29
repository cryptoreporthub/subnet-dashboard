"""Read/write helpers for ``data/predictions.json``."""

from __future__ import annotations

import contextlib
import copy
import fcntl
import hashlib
import json
import logging
import os
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

PREDICTIONS_PATH = os.path.join("data", "predictions.json")
PREDICTIONS_LOCK_PATH = os.path.join("data", "predictions.json.lock")


def _resolved_predictions_path(path: Optional[str] = None) -> str:
    return path or PREDICTIONS_PATH


def _predictions_lock_path(path: Optional[str] = None) -> str:
    ledger = _resolved_predictions_path(path)
    if path is None and ledger == PREDICTIONS_PATH:
        return PREDICTIONS_LOCK_PATH
    return ledger + ".lock"

_V1_TO_V2_PHASE = {
    "ACCUMULATION": "EARLY",
    "MARKUP": "EARLY",
    "PARABOLIC": "SELL",
    "DISTRIBUTION": "SELL",
    "DECLINE": "INACTIVE",
    "RE_ACCUMULATION": "CONSOLIDATING",
}


class FileLockTimeout(Exception):
    """Raised when file lock acquisition times out."""
    pass


class PredictionsLedgerUnreadable(Exception):
    """predictions.json could not be read for a write path."""

    def __init__(self, kind: str, *, error: str = "") -> None:
        super().__init__(f"{kind} predictions ledger: {error}")
        self.kind = kind
        self.error = error


class LedgerSchemaError(PredictionsLedgerUnreadable):
    def __init__(self, error: str) -> None:
        super().__init__("schema_invalid", error=error)


class PersistOutcome(Enum):
    APPLIED = "applied"
    SKIPPED_ABANDONED = "skipped_abandoned"
    REFUSED = "refused"
    FAILED = "failed"
    INDETERMINATE = "indeterminate"


class PersistReason(Enum):
    SCHEMA_INVALID = "schema_invalid"
    UNREADABLE = "unreadable"
    LOCK_TIMEOUT = "lock_timeout"
    IO_ERROR = "io_error"
    POST_REPLACE_ERROR = "post_replace_error"
    REVOKED = "revoked"
    CONFLICT_ONLY = "conflict_only"


@dataclass(frozen=True)
class PersistResult:
    outcome: PersistOutcome
    reason: Optional[PersistReason] = None
    committed_keys: tuple = ()
    conflicts: tuple = ()
    # Set by merge_ledger_changes: stats for the whole ledger, and on a conflict the committed
    # version of the rows the caller works on.
    ledger: Optional[Dict[str, Any]] = field(default=None, repr=False, compare=False)


def parse_predictions_ledger(data: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(data, dict):
        raise LedgerSchemaError("ledger must be an object")
    result = dict(data)
    for bucket in ("predictions", "resolved"):
        rows = result.get(bucket, [])
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise LedgerSchemaError(f"{bucket} must be a list of objects")
        result[bucket] = rows
    stats = result.get("stats", _default_data()["stats"])
    if not isinstance(stats, dict):
        raise LedgerSchemaError("stats must be an object")
    result["stats"] = stats
    return result


@contextlib.contextmanager
def locked_predictions_file(timeout_seconds: float = 5.0, *, path: Optional[str] = None):
    """Cross-process advisory lock with bounded wait.

    Uses fcntl.flock for cross-process safety between web and worker processes.
    Waits up to timeout_seconds (default 5s) before raising FileLockTimeout.
    """
    lock_path = _predictions_lock_path(path)
    os.makedirs(os.path.dirname(lock_path) or ".", exist_ok=True)
    with open(lock_path, "a+", encoding="utf-8") as lock_file:
        deadline = time.monotonic() + timeout_seconds
        acquired = False
        while time.monotonic() < deadline:
            try:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                time.sleep(0.05)
        if not acquired:
            raise FileLockTimeout(
                f"Timed out after {timeout_seconds}s waiting for {lock_path}"
            )
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _default_data() -> Dict[str, Any]:
    return {
        "predictions": [],
        "resolved": [],
        "stats": {"correct": 0, "wrong": 0, "pending": 0, "total": 0, "accuracy": 0.0},
    }


def _normalize_prediction_timestamps(prediction: Dict[str, Any]) -> None:
    """Store prediction timestamps in one canonical UTC ISO-8601 format.

    Some older pick payloads contain ``...+00:00Z``.  It is readable once the
    trailing marker is handled correctly, but is not valid input for parsers
    that blindly replace ``Z`` with another offset.
    """
    for key in ("created_at", "resolve_at"):
        value = prediction.get(key)
        if value is None:
            continue
        raw = str(value).strip()
        if raw[-1:].upper() == "Z":
            raw = raw[:-1]
        try:
            parsed = datetime.fromisoformat(raw)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            prediction[key] = parsed.astimezone(timezone.utc).isoformat().replace(
                "+00:00", "Z"
            )
        except (TypeError, ValueError):
            # Preserve genuinely corrupt values so the resolver can retire
            # them explicitly instead of silently changing their meaning.
            continue


def _day_pick_date(row: Dict[str, Any]) -> Optional[str]:
    """The day-pick key for a row: ``pick_date`` if set, else the UTC date of ``created_at``.

    Hour rows have no day key: return None if the row is not a day row.
    """
    if (row or {}).get("horizon_type", "hour") != "day":
        return None
    pick_date = row.get("pick_date")
    if isinstance(pick_date, str) and pick_date:
        return pick_date[:10]
    created = row.get("created_at")
    if created is None:
        return None
    try:
        dt = datetime.fromisoformat(str(created).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).date().isoformat()
    except (TypeError, ValueError):
        return None


def _migrate_expert_labels(data: Dict[str, Any]) -> bool:
    """Rename legacy contrarian expert labels to dark_horse."""
    changed = False
    for bucket in ("predictions", "resolved"):
        for pred in data.get(bucket, []) or []:
            expert = pred.get("expert")
            if isinstance(expert, str) and expert.lower().strip() == "contrarian":
                pred["expert"] = "dark_horse"
                changed = True
    return changed


def _migrate_phases(data: Dict[str, Any]) -> bool:
    changed = False
    for bucket in ("predictions", "resolved"):
        for pred in data.get(bucket, []) or []:
            phase = pred.get("phase_at_prediction")
            if phase in _V1_TO_V2_PHASE:
                pred["phase_at_prediction"] = _V1_TO_V2_PHASE[phase]
                changed = True
    return changed


def _migrate_evidence(data: Dict[str, Any]) -> bool:
    from internal.learning.evidence import stamp_evidence

    changed = False
    for bucket in ("predictions", "resolved"):
        for pred in data.get(bucket, []) or []:
            changed = stamp_evidence(pred) or changed
    return changed


def canonicalize_ledger(data: Dict[str, Any]) -> bool:
    changed = _migrate_phases(data)
    changed = _migrate_expert_labels(data) or changed
    return _migrate_evidence(data) or changed


def load_predictions(
    *,
    fail_closed: bool = False,
    path: Optional[str] = None,
    where: str = "1",
    args: tuple = (),
) -> Dict[str, Any]:
    """Load the ledger, or only the rows that match. Read-only callers may degrade; writers use ``fail_closed=True``."""
    from internal.learning import predictions_db

    try:
        data = predictions_db.load(_resolved_predictions_path(path), where, args)
    except (sqlite3.DatabaseError, OSError, ValueError) as exc:
        if fail_closed:
            raise PredictionsLedgerUnreadable("unreadable", error=str(exc)) from exc
        logger.warning("predictions ledger degraded read error=%s", exc)
        return _default_data()
    if fail_closed:
        data = parse_predictions_ledger(data)
    else:
        data.setdefault("predictions", [])
        data.setdefault("resolved", [])
        data.setdefault("stats", _default_data()["stats"])
    canonicalize_ledger(data)
    return data


def _committed(fn, *, path, caller="predictions_store", trigger=None) -> PersistResult:
    """Run ``fn(conn) -> (keys, conflicts[, ledger])`` as one saved change.

    The predictions file lock stays the outer lock: the epoch archive and the weight rebalance
    hold it to keep every ledger write out while they work.
    """
    from internal.learning import predictions_db
    from internal.ops.mutation_log import log_mutation

    ledger_path = _resolved_predictions_path(path)

    def log(operation):
        log_mutation(operation=operation, path=ledger_path, writer_function=caller, trigger=trigger)

    try:
        with locked_predictions_file(timeout_seconds=5.0, path=ledger_path):
            with predictions_db.write(ledger_path) as conn:
                keys, conflicts, *ledger = fn(conn)
                if keys:
                    log("start")
    except FileLockTimeout:
        return PersistResult(PersistOutcome.FAILED, PersistReason.LOCK_TIMEOUT)
    except LedgerSchemaError:
        return PersistResult(PersistOutcome.REFUSED, PersistReason.SCHEMA_INVALID)
    except predictions_db.CommitFailedAfterSwap as exc:
        log("failed")
        logger.error("predictions saved to the file but not to the store: %s", exc)
        return PersistResult(PersistOutcome.INDETERMINATE, PersistReason.POST_REPLACE_ERROR)
    except (sqlite3.OperationalError, OSError) as exc:
        log("failed")
        logger.error("predictions save failed: %s", exc)
        locked = isinstance(exc, sqlite3.OperationalError) and "locked" in str(exc)
        return PersistResult(PersistOutcome.FAILED, PersistReason.LOCK_TIMEOUT if locked else PersistReason.IO_ERROR)
    except sqlite3.DatabaseError as exc:
        logger.error("predictions store unreadable: %s", exc)
        return PersistResult(PersistOutcome.REFUSED, PersistReason.UNREADABLE)
    if conflicts and not keys:
        return PersistResult(PersistOutcome.REFUSED, PersistReason.CONFLICT_ONLY, (), tuple(conflicts))
    if keys:
        log("completed")
    return PersistResult(PersistOutcome.APPLIED, None, tuple(keys), tuple(conflicts), *ledger)


def mutate_predictions(fn, *, path=None, caller, trigger) -> PersistResult:
    """Change the whole ledger at once. Only the epoch reset, retraction and backfills need this."""
    from internal.learning import predictions_db

    def apply(conn):
        data = {**_default_data(), **predictions_db.meta(conn)}
        for bucket in predictions_db.BUCKETS:
            data[bucket] = list(predictions_db.rows_in(conn, "bucket=?", (bucket,)))
        try:
            with open(_resolved_predictions_path(path), "rb") as handle:
                raw = handle.read()
        except FileNotFoundError:
            raw = b""
        unnamed = {
            bucket: [copy.deepcopy(row) for row in data[bucket] if _row_key(row) is None]
            for bucket in predictions_db.BUCKETS
        }
        updated, keys, conflicts = fn(data, raw)
        if not keys:
            return keys, conflicts
        updated = parse_predictions_ledger(updated)
        for bucket, rows in unnamed.items():
            left = [row for row in updated[bucket] if _row_key(row) is None]
            for row in rows:
                if row not in left:
                    return [], [("unidentified", bucket)]
                left.remove(row)
        predictions_db.replace_all(conn, updated)
        return keys, conflicts

    return _committed(apply, path=path, caller=caller, trigger=trigger)


def _row_key(row):
    if row.get("id") is not None:
        return ("id", str(row["id"]))
    values = (row.get("netuid"), row.get("created_at"), row.get("horizon_type"))
    return ("legacy", *values) if all(value is not None for value in values) else None


def _fingerprint(row):
    return hashlib.sha256(json.dumps(row, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def merge_ledger_changes(
    before, after, *, path=None, caller, trigger, commit=None, stats_fn=None,
):
    """Write the rows that differ between ``before`` and ``after``, one row at a time.

    Both sides may hold only part of the ledger. A row missing from both is untouched.
    """
    from internal.learning import predictions_db

    before = parse_predictions_ledger(copy.deepcopy(before))
    canonicalize_ledger(before)
    after = parse_predictions_ledger(copy.deepcopy(after))
    canonicalize_ledger(after)

    def indexed(data):
        result = {}
        for bucket in ("predictions", "resolved"):
            for row in data.get(bucket, []):
                key = _row_key(row)
                if key is not None:
                    result.setdefault(key, []).append((bucket, row))
        return result

    original, desired = indexed(before), indexed(after)

    def apply(conn):
        keys, conflicts = [], []
        for bucket in ("predictions", "resolved"):
            if [r for r in before[bucket] if _row_key(r) is None] != [r for r in after[bucket] if _row_key(r) is None]:
                conflicts.append(("unidentified", bucket))
        for key in dict.fromkeys([*original, *desired]):
            old, new = original.get(key, []), desired.get(key, [])
            if old == new:
                continue
            live = predictions_db.find(conn, key)
            if len(old) > 1 or len(new) > 1 or len(live) > 1:
                conflicts.append(key)
                continue
            if bool(old) != bool(live) or (
                old and _fingerprint(old[0][1]) != _fingerprint(json.loads(live[0][2]))
            ):
                conflicts.append(key)
                continue
            if live and new and live[0][1] == new[0][0]:
                predictions_db.replace_at(conn, live[0][0], *new[0])
            else:
                if live:
                    conn.execute("DELETE FROM ledger_rows WHERE seq=?", (live[0][0],))
                if new:
                    predictions_db.insert(conn, *new[0])
            keys.append(key)
        fresh = predictions_db.meta(conn)
        for name in after.keys() - {"predictions", "resolved", "stats"}:
            if before.get(name) == after[name]:
                continue
            if fresh.get(name) != before.get(name):
                conflicts.append(("metadata", name))
                continue
            predictions_db.set_meta(conn, name, after[name])
            keys.append(("metadata", name))
        stats = ledger_stats(conn, stats_fn)
        if keys:
            predictions_db.set_meta(conn, "stats", stats)
        ledger = {"stats": stats}
        if conflicts:
            ours = json.dumps([predictions_db.key_text(key) for key in {**original, **desired}])
            for bucket in predictions_db.BUCKETS:
                ledger[bucket] = list(predictions_db.rows_in(
                    conn, f"bucket=? AND ({_OPEN_WORK} OR row_key IN (SELECT value FROM json_each(?)))", (bucket, ours),
                ))
        return keys, conflicts, ledger

    return (commit or _committed)(apply, path=path, caller=caller, trigger=trigger)


def save_predictions(
    data: Dict[str, Any],
    *,
    trigger: str = "save_predictions",
    path: Optional[str] = None,
) -> None:
    """Write predictions.json atomically with cross-process file locking.

    Uses fcntl.flock to prevent race conditions between web and worker processes.
    Lock acquisition times out after 5 seconds to avoid hanging request handlers.
    """
    result = mutate_predictions(
        lambda _fresh, _raw: (data, ["replacement"], []),
        path=path, caller="save_predictions", trigger=trigger,
    )
    if result.outcome is not PersistOutcome.APPLIED:
        from internal.ops.mutation_log import log_mutation

        log_mutation(
            operation="failed",
            path=_resolved_predictions_path(path),
            writer_function="save_predictions",
            trigger=trigger,
        )
        logger.error(
            "Failed to persist predictions.json (%s): %s",
            result.outcome.value, result.reason,
        )
    if result.reason is PersistReason.LOCK_TIMEOUT:
        raise FileLockTimeout("Timed out waiting for predictions ledger")
    if result.outcome is not PersistOutcome.APPLIED:
        raise PredictionsLedgerUnreadable("persist_refused", error=str(result.reason))


def prediction_is_terminal(pred_id: Any, *, path: Optional[str] = None) -> bool:
    """True when a prediction id is already graded or retracted on the ledger.

    Fail-open: an unreadable ledger does not block a new open.
    """
    if pred_id is None:
        return False
    try:
        data = load_rows([("id", str(pred_id))], path=path)
    except Exception:
        return False
    # A graded resolution or a retraction blocks a late live open. Expired/ungradeable
    # rows may still have (or need) open paper positions for recovery to close.
    return any(
        str(row.get("status") or "") in ("resolved", "retracted")
        or str(row.get("outcome") or "") in ("hit", "miss")
        for row in data["predictions"] + data["resolved"]
    )


def pending_hour_prediction(
    netuid: Any,
    *,
    shadow: bool = False,
    path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Return the pending hour-horizon ledger row for this netuid, if any."""
    if netuid is None:
        return None
    want_shadow = bool(shadow)
    for existing in pending_rows("netuid=?", (netuid,), path=path):
        if (
            existing.get("horizon_type", "hour") == "hour"
            and existing.get("status") == "pending"
            and bool(existing.get("shadow") or existing.get("counterfactual")) == want_shadow
        ):
            return existing
    return None


def has_pending_duplicate(
    netuid: Any,
    horizon_type: str = "hour",
    *,
    shadow: bool = False,
    path: Optional[str] = None,
    pick_date: Optional[str] = None,
) -> bool:
    """True when a pending row already exists for netuid + horizon (+ shadow flag).

    For ``horizon_type == "day"``, dedupe requires the same ``pick_date`` as well:
    an older pending day row for the subnet must not hide today's published pick.
    Hour rows keep today's key exactly (netuid + horizon + shadow).
    """
    # P2 on #1748: normalize to the same date-only key that _day_pick_date()/the
    # write path use (pick_date[:10]), so a caller passing a full ISO timestamp
    # dedupes against the row instead of silently missing it.
    if isinstance(pick_date, str):
        pick_date = (pick_date[:10] if pick_date.strip() else None)
    if netuid is None:
        return False
    want_shadow = bool(shadow)
    for existing in pending_rows("netuid=?", (netuid,), path=path):
        if (
            existing.get("horizon_type", "hour") != horizon_type
            or existing.get("status") != "pending"
            or bool(existing.get("shadow") or existing.get("counterfactual")) != want_shadow
        ):
            continue
        if horizon_type == "day":
            # Day rows duplicate only on the same day key. When no pick date is
            # given, fall back to the conservative same-netuid rule.
            if pick_date is None or _day_pick_date(existing) == pick_date:
                return True
            continue
        return True
    return False


def append_prediction_result(
    prediction: Dict[str, Any],
    *,
    trigger: str = "append_prediction",
    path: Optional[str] = None,
) -> PersistResult:
    """Append a pending prediction if no duplicate is already pending.

    Duplicate key: same ``netuid`` + ``horizon_type`` + shadow flag while pending.
    Returns True when the prediction was stored.
    Uses cross-process file locking to prevent concurrent write races.
    """
    if not isinstance(prediction, dict):
        return PersistResult(PersistOutcome.APPLIED)
    from internal.learning.evidence import stamp_evidence

    _normalize_prediction_timestamps(prediction)
    stamp_evidence(prediction)
    netuid = prediction.get("netuid")
    horizon_type = prediction.get("horizon_type", "hour")
    if netuid is None:
        return PersistResult(PersistOutcome.APPLIED)
    shadow = bool(prediction.get("shadow") or prediction.get("counterfactual"))

    pred_id = prediction.get("id")
    candidate_day = _day_pick_date(prediction)

    def append(conn):
        from internal.learning import predictions_db

        for existing in predictions_db.rows_in(conn, "bucket='predictions' AND netuid=?", (netuid,)):
            if (
                existing.get("horizon_type", "hour") == horizon_type
                and existing.get("status") == "pending"
                and bool(existing.get("shadow") or existing.get("counterfactual")) == shadow
            ):
                # Day rows dedupe only on the same day key (an older pending day
                # row must not hide today's published pick). Other rows: any match
                # is a duplicate, exactly as before.
                if horizon_type == "day" and candidate_day is not None:
                    if _day_pick_date(existing) != candidate_day:
                        continue
                return [], []
        if pred_id and predictions_db.find(conn, _row_key(prediction)):
            # An id is the key every later update matches on, so a second row
            # with the same id would make those updates ambiguous.
            return [], [("id", pred_id)]
        predictions_db.insert(conn, "predictions", prediction)
        predictions_db.set_meta(conn, "stats", ledger_stats(conn))
        return [str(pred_id or netuid)], []

    return _committed(append, path=path, caller="append_prediction", trigger=trigger)


def append_prediction(
    prediction: Dict[str, Any], *, trigger: str = "append_prediction", path: Optional[str] = None,
) -> bool:
    result = append_prediction_result(prediction, trigger=trigger, path=path)
    if result.reason is PersistReason.LOCK_TIMEOUT:
        raise FileLockTimeout("Timed out waiting for predictions ledger")
    if result.outcome is not PersistOutcome.APPLIED:
        raise PredictionsLedgerUnreadable("persist_refused", error=str(result.reason))
    return bool(result.committed_keys)


def update_stats(data: Dict[str, Any]) -> None:
    preds: List[Dict[str, Any]] = data.get("predictions", [])
    resolved: List[Dict[str, Any]] = data.get("resolved", [])

    def _primary(row: Dict[str, Any]) -> bool:
        return not bool(row.get("shadow") or row.get("counterfactual"))

    primary_resolved = [row for row in resolved if _primary(row)]
    primary_pending = [row for row in preds if _primary(row)]
    correct = sum(1 for row in primary_resolved if row.get("correct") is True)
    wrong = sum(1 for row in primary_resolved if row.get("correct") is False)
    stats = {
        "correct": correct,
        "wrong": wrong,
        "pending": len(primary_pending),
        "total": len(primary_pending) + len(primary_resolved),
    }
    if correct + wrong > 0:
        stats["accuracy"] = round(correct / (correct + wrong), 3)
    else:
        stats["accuracy"] = 0.0
    data["stats"] = stats


STATS_FIELDS = (
    "outcome", "correct", "pick_source", "shadow", "counterfactual", "retirement_reason",
    "reference_price", "resolved_price", "historical_hydration_attempted", "expert",
    "signal_source", "price_source", "created_at", "resolved_at",
)


def ledger_stats(conn, stats_fn=None) -> Dict[str, Any]:
    """Stats over every stored row, keeping only the fields the stats functions read."""
    from internal.learning import predictions_db

    data: Dict[str, Any] = {
        bucket: [
            {k: row[k] for k in STATS_FIELDS if k in row}
            for row in predictions_db.rows_in(conn, "bucket=?", (bucket,))
        ]
        for bucket in predictions_db.BUCKETS
    }
    data["stats"] = predictions_db.meta(conn).get("stats")
    if stats_fn is not None:
        return stats_fn(data)
    update_stats(data)
    return data["stats"]


def load_where(where: str, args: tuple = (), *, path: Optional[str] = None) -> Dict[str, Any]:
    return load_predictions(fail_closed=True, path=path, where=where, args=args)


def load_rows(keys, *, path: Optional[str] = None) -> Dict[str, Any]:
    """The rows with these ``_row_key`` keys, in the usual dict shape."""
    from internal.learning.predictions_db import key_text

    marks = json.dumps([key_text(key) for key in keys])
    return load_where("row_key IN (SELECT value FROM json_each(?))", (marks,), path=path)


# Pending rows plus the expired ones the resolver may still restore or regrade.
_OPEN_WORK = "bucket='predictions' OR outcome='expired'"


def load_open_work(path: Optional[str] = None) -> Dict[str, Any]:
    return load_where(_OPEN_WORK, path=path)


def load_open_work_for_pump(horizons, *, path: Optional[str] = None) -> Dict[str, Any]:
    """Pending rows plus the pump claims that still miss a graded horizon."""
    ungraded = " OR ".join(
        f"""json_extract(body, '$.horizon_outcomes."{label}".status') IS NOT 'graded'""" for label in horizons
    )
    return load_where(
        f"bucket='predictions' OR (pick_source IN ('pump_lead','pump_combined_exp') AND ({ungraded}))",
        path=path,
    )


def load_ledger_meta(path: Optional[str] = None) -> Dict[str, Any]:
    """The ledger's top-level fields, such as ``epoch_history``, without any row."""
    return load_where("0", path=path)


def distinct_netuids(*, path: Optional[str] = None) -> List[Any]:
    from fetchers._sqlite import db_conn
    from internal.learning import predictions_db

    try:
        with db_conn(predictions_db.ready(_resolved_predictions_path(path))) as conn:
            return [uid for (uid,) in conn.execute(
                "SELECT DISTINCT json_extract(body, '$.netuid') FROM ledger_rows"
            ) if uid is not None]
    except (sqlite3.DatabaseError, OSError) as exc:
        raise PredictionsLedgerUnreadable("unreadable", error=str(exc)) from exc


def _stream(bucket: str, where: str, args: tuple, path: Optional[str], fail_closed: bool):
    from internal.learning import predictions_db

    try:
        yield from predictions_db.iter_rows(
            _resolved_predictions_path(path), f"bucket='{bucket}' AND ({where})", args
        )
    except (sqlite3.DatabaseError, OSError, ValueError) as exc:
        if fail_closed:
            raise PredictionsLedgerUnreadable("unreadable", error=str(exc)) from exc
        logger.warning("predictions ledger degraded read error=%s", exc)


def pending_rows(where: str = "1", args: tuple = (), *, path: Optional[str] = None, fail_closed: bool = False):
    """Pending rows, one at a time. Never reads a resolved row."""
    return _stream("predictions", where, args, path, fail_closed)


def resolved_rows(where: str = "1", args: tuple = (), *, path: Optional[str] = None, fail_closed: bool = False):
    """Resolved rows, one at a time."""
    return _stream("resolved", where, args, path, fail_closed)


def count_unclassified(data: Optional[Dict[str, Any]] = None) -> int:
    """Count ledger rows tagged expert=unclassified (pending + resolved)."""
    if data is None:
        data = load_predictions()
    if not isinstance(data, dict):
        return 0
    n = 0
    for bucket in ("predictions", "resolved"):
        for row in data.get(bucket) or []:
            if isinstance(row, dict) and str(row.get("expert") or "").lower() == "unclassified":
                n += 1
    return n
