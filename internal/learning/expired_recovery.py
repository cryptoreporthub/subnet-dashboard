"""Recover expired/ungradeable predictions that can now be graded.

When predictions resolve while the price cache has no candle window (feed
outage, cold cache), resolver retires them as "expired"/"ungradeable" even
though the price may be recoverable later. With CALIBRATION_HYDRATE_ON_MISS
enabled, price_at_resolve_at now hydrates cold caches, so a recovery sweep can
re-run grading for rows that retired for data reasons — turning expired rows
back into graded outcomes instead of silently inflating expired_rate (this
was 90.5% on 2026-08-11, blocking the trust gate).

Runs inside the outcome snapshot scheduler tick (idempotent, small N; guarded
by hydrate memo so repeated sweeps are cheap).
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import threading
import time
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, List, Optional, Tuple

from internal.council.grading import is_pump_desk_claim
from internal.file_utils import safe_write_json

logger = logging.getLogger(__name__)

_RETIRED = frozenset({"expired", "ungradeable"})
_MAX_RECOVER = 20

# Per-effect receipts for expired-recovery learning. This is not the pump-desk
# learning: {key, kind, state, owner, done} schema in internal/council/learning_effects.py.
LEARNING_EFFECT_RECEIPTS_PATH = os.environ.get(
    "LEARNING_EFFECT_RECEIPTS_PATH",
    os.path.join("data", "learning_effect_receipts.json"),
)

_NORMAL_EFFECTS = ("expert", "impact", "finalize", "scenario", "signal")
_SKIP_EFFECTS = ("finalize", "pump")

_RECEIPTS_MUTEX = threading.RLock()
RECEIPTS_LOCK_TIMEOUT_SECONDS = 5.0
APPLY_LOCK_TIMEOUT_SECONDS = 5.0
_APPLY_MUTEX = threading.Lock()


class LearningEffectApplyLockTimeout(Exception):
    """Raised when the learning-effect apply lock deadline passes."""


def _apply_lock_path() -> str:
    return _receipts_path() + ".apply"


@contextmanager
def _apply_lock() -> Iterator[None]:
    # One deadline for mutex + flock. Path follows the isolated receipts journal.
    deadline = time.monotonic() + APPLY_LOCK_TIMEOUT_SECONDS
    acquired = _APPLY_MUTEX.acquire(timeout=max(0.0, deadline - time.monotonic()))
    try:
        if not acquired:
            raise LearningEffectApplyLockTimeout("timed out waiting for apply mutex")
        path = _apply_lock_path()
        parent = os.path.dirname(path) or "data"
        os.makedirs(parent, exist_ok=True)
        with open(path, "a+", encoding="utf-8") as lock:
            while time.monotonic() < deadline:
                try:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    time.sleep(0.05)
            else:
                raise LearningEffectApplyLockTimeout("timed out waiting for apply flock")
            try:
                yield
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
    finally:
        if acquired:
            _APPLY_MUTEX.release()


def _ledger_effect_state(key, effect) -> str:
    """Re-read durable effect state for one row/effect under the apply lock."""
    from internal.learning.predictions_store import load_predictions, _row_key

    data = load_predictions(fail_closed=True)
    for bucket in ("predictions", "resolved"):
        for row in data.get(bucket) or []:
            if not isinstance(row, dict):
                continue
            if _row_key(row) != key:
                continue
            effects = row.get("learning_effects") if isinstance(row.get("learning_effects"), dict) else {}
            if effect in (effects.get("indeterminate") or []):
                return "indeterminate"
            if effect in (effects.get("done") or []):
                return "done"
            if effect in (effects.get("pending") or []):
                return "pending"
            return "absent"
    return "absent"


def _ledger_effects(key) -> Optional[Dict[str, Any]]:
    """The marker the ledger holds for a row, or None when the ledger has no such row or marker."""
    from internal.learning.predictions_store import load_predictions, _row_key

    data = load_predictions(fail_closed=True)
    for row in _both_buckets(data):
        if isinstance(row, dict) and _row_key(row) == key:
            effects = row.get("learning_effects")
            return deepcopy(effects) if isinstance(effects, dict) else None
    return None


def adopt_ledger_effects(row: Dict[str, Any], fresh: Optional[Dict[str, Any]]) -> None:
    """Replace the row's in-memory marker with the ledger's, under the apply lock.

    A sweep or flush may have marked a sub-effect indeterminate since this row was loaded. An
    in-memory mark whose ledger write failed is memory-only, so it is kept. A row the ledger
    does not hold (an inline row, not persisted yet) keeps its own marker.
    """
    if not fresh:
        return
    memory = row.get("learning_effects")
    settled = fresh.get("done") or []
    kept = [n for n in (memory.get("indeterminate") or []) if n not in settled] if isinstance(memory, dict) else []
    merged = deepcopy(fresh)
    merged["indeterminate"] = list(dict.fromkeys(list(fresh.get("indeterminate") or []) + kept))
    row["learning_effects"] = merged


class LearningEffectReceiptsUnreadable(Exception):
    """Raised when the effect-receipt journal exists but cannot be read."""


class LearningEffectReceiptsLockTimeout(Exception):
    """Raised when the receipt journal lock cannot be acquired in time."""


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _prediction_still_open(
    pred_id: object,
    *,
    observation: Optional[dict] = None,
    netuid: object = None,
    row: Optional[dict] = None,
) -> bool:
    """True when a matching open position remains, or the book is unreadable."""
    if row:
        if pred_id is None:
            pred_id = row.get("id")
        if netuid is None:
            netuid = row.get("netuid")
    try:
        from internal.judges.portfolios import observe_portfolios, _position_matches

        obs = observation if observation is not None else observe_portfolios()
        kind = obs.get("kind")
        if kind == "missing":
            return False
        if kind != "readable":
            return True
        from internal.judges.portfolios import _idless_ambiguous

        data = obs.get("data") or {}
        for name in ("oracle", "echo", "pulse"):
            judge = data.get(name) or {}
            for pos in judge.get("open_positions") or []:
                if _position_matches(pos, pred_id, netuid, row=row):
                    return True
                if _idless_ambiguous(pos, pred_id, netuid, row=row):
                    return True
    except Exception:
        return True
    return False


def _receipts_path() -> str:
    return os.environ.get("LEARNING_EFFECT_RECEIPTS_PATH") or LEARNING_EFFECT_RECEIPTS_PATH


@contextmanager
def _receipts_lock(*, exclusive: bool = True) -> Iterator[None]:
    # _RECEIPTS_MUTEX still serializes in-process readers; LOCK_SH is for
    # cross-process overlap only.
    acquired = _RECEIPTS_MUTEX.acquire(timeout=RECEIPTS_LOCK_TIMEOUT_SECONDS)
    try:
        if not acquired:
            raise LearningEffectReceiptsLockTimeout("timed out waiting for receipts mutex")
        path = _receipts_path()
        parent = os.path.dirname(path) or "data"
        # A shared read may makedirs and create the .lock sibling so flock has a
        # path; this is an intentional tradeoff, not a silent write of receipt data.
        os.makedirs(parent, exist_ok=True)
        # Fresh flock budget, independent of how long the mutex wait already took.
        deadline = time.monotonic() + RECEIPTS_LOCK_TIMEOUT_SECONDS
        flag = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        with open(path + ".lock", "a+", encoding="utf-8") as lock:
            while time.monotonic() < deadline:
                try:
                    fcntl.flock(lock.fileno(), flag | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    time.sleep(0.05)
            else:
                raise LearningEffectReceiptsLockTimeout("timed out waiting for receipts flock")
            try:
                yield
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
    finally:
        if acquired:
            _RECEIPTS_MUTEX.release()


def _load_receipts() -> Dict[str, Any]:
    path = _receipts_path()
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return {}
    except Exception as exc:
        raise LearningEffectReceiptsUnreadable(f"{type(exc).__name__}: {exc}") from exc
    if not isinstance(data, dict):
        raise LearningEffectReceiptsUnreadable("receipts root must be an object")
    return data


def _receipt_token(row_key: Optional[Tuple[Any, ...]], effect: str) -> str:
    return json.dumps([list(row_key) if row_key is not None else None, effect], separators=(",", ":"))


def has_effect_receipt(row_key: Optional[Tuple[Any, ...]], effect: str) -> bool:
    with _receipts_lock(exclusive=False):
        return _receipt_token(row_key, effect) in _load_receipts()


def write_effect_receipt(row_key: Optional[Tuple[Any, ...]], effect: str) -> None:
    path = _receipts_path()
    with _receipts_lock(exclusive=True):
        data = _load_receipts()
        data[_receipt_token(row_key, effect)] = _utcnow_iso()
        safe_write_json(path, data, indent=2)


def _pending_list(row: Dict[str, Any]) -> List[str]:
    from internal.council import resolver

    if resolver._skip_council_learning(row):
        # Only a pump desk claim calibrates the pump. A HOLD shadow only finalizes.
        return list(_SKIP_EFFECTS) if is_pump_desk_claim(row) else ["finalize"]
    return list(_NORMAL_EFFECTS)


def _stamp_learning_effects_pending(
    row: Dict[str, Any],
    names: Optional[List[str]] = None,
    extras: Optional[Dict[str, Any]] = None,
) -> None:
    existing = row.get("learning_effects")
    # Every call is a new grade cycle: a prior cycle's pending, indeterminate and flags do not carry.
    # A same-cycle caller that must keep an indeterminate sub-effect passes it in ``extras``.
    raw_pending = list(names) if names is not None else _pending_list(row)
    # done is monotonic: it never shrinks, and a name already in it is never re-pended.
    done = list((existing or {}).get("done") or []) if isinstance(existing, dict) else []
    pending = [name for name in raw_pending if name not in done]
    row["learning_effects"] = {"pending": pending, "done": done, "indeterminate": [], **(extras or {})}


stamp_learning_effects_pending = _stamp_learning_effects_pending


def _both_buckets(data: Dict[str, Any]) -> List[Any]:
    """Rows of the pending and resolved buckets. A marker can sit in either."""
    return list(data.get("predictions") or []) + list(data.get("resolved") or [])


def move_effects_on_ledger(
    pairs: List[Tuple[Tuple[Any, ...], str]],
    warnings: Optional[Dict[Tuple[Any, ...], List[str]]] = None,
    caller: str = "resolver",
) -> None:
    """Mark (row_key, effect) pairs done in one ledger write. Their receipts already exist.

    ``warnings`` are side-effect warnings a row's finalize reported after the save. They are
    stamped on the row in the same write, as the immediate path always stamped them.
    """
    from internal.learning.predictions_store import (
        PersistOutcome,
        _row_key,
        load_predictions,
        merge_ledger_changes,
    )

    if not pairs and not warnings:
        return
    wanted: Dict[Tuple[Any, ...], List[str]] = {}
    for key, effect in pairs:
        wanted.setdefault(key, []).append(effect)
    before = load_predictions(fail_closed=True)
    after = deepcopy(before)
    wanted_keys = set(wanted) | set(warnings or {})
    matched: set = set()
    for bucket in ("predictions", "resolved"):
        for candidate in after.get(bucket) or []:
            if not isinstance(candidate, dict):
                continue
            key = _row_key(candidate)
            effects = candidate.get("learning_effects")
            names = wanted.get(key)
            # A row that must take an effect stamp counts as found only if it can hold one.
            if key in wanted_keys and (not names or isinstance(effects, dict)):
                matched.add(key)
            if warnings and key in warnings:
                if warnings[key]:
                    candidate["side_effect_warnings"] = list(warnings[key])
                else:
                    candidate.pop("side_effect_warnings", None)
            if not names or not isinstance(effects, dict):
                continue
            effects["pending"] = [n for n in (effects.get("pending") or []) if n not in names]
            effects["indeterminate"] = [n for n in (effects.get("indeterminate") or []) if n not in names]
            done = list(effects.get("done") or [])
            effects["done"] = done + [n for n in names if n not in done]
    if wanted_keys - matched:
        # Fail closed: a key the ledger no longer holds would otherwise stay pending silently.
        raise RuntimeError(f"learning effect ledger stamp found no row for {sorted(map(str, wanted_keys - matched))}")
    from internal.council.resolver import _compute_stats

    result = merge_ledger_changes(
        before, after, caller=caller, trigger="learning_effect_receipt", stats_fn=_compute_stats,
    )
    if result.outcome is not PersistOutcome.APPLIED:
        reason = result.reason.value if result.reason is not None else str(result.outcome)
        raise RuntimeError(f"learning effect ledger stamp not applied: {reason}")
    # A write that touches several rows is APPLIED when any of them commits. A row that
    # conflicted was not written, so raise and let the caller's retry reread the ledger.
    conflicted = {tuple(k) if isinstance(k, list) else k for k in (result.conflicts or ())}
    touched = set(wanted) | set(warnings or {})
    if conflicted & touched:
        raise RuntimeError(f"learning effect ledger stamp conflicted for {sorted(map(str, conflicted & touched))}")


def _move_effect_on_ledger(
    row: Dict[str, Any], effect: str, warnings: Optional[List[str]] = None
) -> None:
    from internal.learning.predictions_store import load_predictions, merge_ledger_changes, _row_key

    key = _row_key(row)
    before = load_predictions(fail_closed=True)
    after = deepcopy(before)
    target = None
    for bucket in ("predictions", "resolved"):
        for candidate in after.get(bucket) or []:
            if not isinstance(candidate, dict):
                continue
            if _row_key(candidate) == key:
                target = candidate
                break
        if target is not None:
            break
    if target is None:
        # Fail closed: the receipt is written, so a silent return would leave the marker pending.
        # Unlike _mark_effect_indeterminate, every caller here holds a row loaded from the ledger.
        raise RuntimeError(f"learning effect ledger stamp found no row for {key}")
    if warnings is not None:
        # A replayed finalize reports its own warnings. Replace what an earlier run stamped.
        if warnings:
            target["side_effect_warnings"] = list(warnings)
        else:
            target.pop("side_effect_warnings", None)
    effects = target.setdefault("learning_effects", {"pending": [], "done": [], "indeterminate": []})
    pending = [name for name in (effects.get("pending") or []) if name != effect]
    done = list(effects.get("done") or [])
    if effect not in done:
        done.append(effect)
    indeterminate = [name for name in (effects.get("indeterminate") or []) if name != effect]
    effects["pending"] = pending
    effects["done"] = done
    effects["indeterminate"] = indeterminate
    from internal.council.resolver import _compute_stats
    from internal.learning.predictions_store import PersistOutcome

    result = merge_ledger_changes(
        before, after, caller="expired_recovery", trigger="learning_effect_receipt", stats_fn=_compute_stats,
    )
    if result.outcome is not PersistOutcome.APPLIED:
        reason = result.reason.value if result.reason is not None else str(result.outcome)
        raise RuntimeError(f"learning effect ledger stamp not applied: {reason}")
    committed = set(result.committed_keys or ())
    if committed and key not in committed:
        raise RuntimeError("learning effect ledger stamp did not include the row key")
    adopt_ledger_effects(row, effects)


def _mark_effect_indeterminate(row: Dict[str, Any], effect: str, *, allow_missing: bool = False) -> None:
    from internal.learning.predictions_store import load_predictions, merge_ledger_changes, _row_key, PersistOutcome
    from internal.council.resolver import _compute_stats

    key = _row_key(row)
    before = load_predictions(fail_closed=True)
    after = deepcopy(before)
    target = None
    for bucket in ("predictions", "resolved"):
        for candidate in after.get(bucket) or []:
            if not isinstance(candidate, dict):
                continue
            if _row_key(candidate) == key:
                target = candidate
                break
        if target is not None:
            break
    if target is None:
        if allow_missing:
            # An unpersisted inline row: the caller keeps the mark in memory.
            return
        raise RuntimeError(f"learning effect indeterminate stamp found no row for {key}")
    effects = target.setdefault("learning_effects", {"pending": [], "done": [], "indeterminate": []})
    pending = [name for name in (effects.get("pending") or []) if name != effect]
    indeterminate = list(effects.get("indeterminate") or [])
    if effect not in indeterminate:
        indeterminate.append(effect)
    effects["pending"] = pending
    effects["indeterminate"] = indeterminate
    result = merge_ledger_changes(
        before, after, caller="expired_recovery", trigger="learning_effect_receipt", stats_fn=_compute_stats,
    )
    if result.outcome is not PersistOutcome.APPLIED:
        reason = result.reason.value if result.reason is not None else str(result.outcome)
        raise RuntimeError(f"learning effect indeterminate stamp not applied: {reason}")
    committed = set(result.committed_keys or ())
    if committed and key not in committed:
        raise RuntimeError("learning effect indeterminate stamp did not include the row key")
    adopt_ledger_effects(row, effects)


def effect_is_indeterminate(row: Dict[str, Any], effect: str) -> bool:
    """True when the row's marker says ``effect`` ran but its receipt is not settled yet."""
    effects = row.get("learning_effects")
    return isinstance(effects, dict) and effect in (effects.get("indeterminate") or [])


def mark_applied_effect_indeterminate(row: Dict[str, Any], effect: str) -> None:
    """Record that ``effect`` ran and its receipt write failed. Never raises.

    Call it while the apply lock is still held, so no replay sees the effect without the mark.
    The ledger write is tried twice. The row also carries the mark in memory, which is the only
    record on an inline row that is not persisted yet, and the only one left if both writes fail.
    In that last case a later sweep that reloads the row from the ledger can apply the effect again.
    """
    for attempt in (1, 2):
        try:
            _mark_effect_indeterminate(row, effect, allow_missing=True)
            break
        except Exception:
            logger.exception("indeterminate mark failed attempt=%s effect=%s id=%s", attempt, effect, row.get("id"))
    else:
        logger.error("effect applied but neither its receipt nor its indeterminate mark landed effect=%s id=%s", effect, row.get("id"))
    effects = row.get("learning_effects")
    if not isinstance(effects, dict):
        effects = row["learning_effects"] = {"pending": [], "done": [], "indeterminate": []}
    marked = list(effects.get("indeterminate") or [])
    if effect not in marked:
        marked.append(effect)
    effects["indeterminate"] = marked


def recover_expired_predictions(
    *,
    dry_run: bool = False,
    max_rows: int = _MAX_RECOVER,
) -> Dict[str, Any]:
    """Re-resolve retired rows whose price may now be available. Idempotent."""
    from internal.learning.predictions_store import (
        PersistOutcome,
        PredictionsLedgerUnreadable,
        _row_key,
        load_predictions,
        merge_ledger_changes,
    )
    from internal.council.price_reference import price_at_resolve_at
    from internal.council import resolver
    from internal.council.grading import compute_actual_pct, grade_prediction, is_price_unit_mismatch
    from internal.judges.portfolios import observe_portfolios

    recovered, skipped = 0, 0
    details: List[Dict[str, Any]] = []
    incomplete: List[Any] = []
    close_incomplete: List[Any] = []
    effect_incomplete: List[Any] = []
    receipts_lock_timed_out: List[Any] = []
    receipts_write_failed: List[Any] = []
    apply_lock_timed_out: List[Any] = []

    def _fail(reason: str, *, error: str = "", recovered: int = 0, **extra: Any) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "ok": False,
            "reason": reason,
            "error": error or reason,
            "dry_run": dry_run,
            "recovered": recovered,
            "skipped": skipped,
            "details": details[:10],
        }
        payload.update(extra)
        return payload

    try:
        data = load_predictions(fail_closed=True)
    except PredictionsLedgerUnreadable as exc:
        return _fail("ledger_unreadable", error=str(exc) or exc.kind)
    except OSError as exc:
        return _fail("ledger_unreadable", error=str(exc))

    observation = observe_portfolios()
    retryable_pending: List[Dict[str, Any]] = []
    retryable_indeterminate: List[Dict[str, Any]] = []
    for row in _both_buckets(data):
        if not isinstance(row, dict):
            continue
        effects = row.get("learning_effects") if isinstance(row.get("learning_effects"), dict) else {}
        pending = effects.get("pending") or []
        indeterminate = effects.get("indeterminate") or []
        outcome = str(row.get("outcome") or "").lower()
        if pending and outcome not in _RETIRED:
            retryable_pending.append(row)
        if indeterminate and outcome not in _RETIRED:
            retryable_indeterminate.append(row)

    if not dry_run and observation.get("kind") == "unreadable":
        return _fail(
            "portfolio_unobservable",
            error=str(observation.get("error") or observation.get("kind") or "unobservable"),
        )

    before = deepcopy(data)
    resolved = data.get("resolved", []) or []
    recovered_rows: List[Dict[str, Any]] = []
    applied_rows: List[Dict[str, Any]] = []

    for row in resolved:
        if recovered >= max_rows:
            break
        if not isinstance(row, dict):
            continue
        outcome = str(row.get("outcome") or "").lower()
        if outcome not in _RETIRED:
            continue

        resolve_at_raw = row.get("resolve_at") or row.get("resolved_at") or row.get("horizon_end")
        if not resolve_at_raw:
            skipped += 1
            continue
        try:
            resolve_at = datetime.fromisoformat(str(resolve_at_raw).replace("Z", "+00:00"))
            if resolve_at.tzinfo is None:
                resolve_at = resolve_at.replace(tzinfo=timezone.utc)
            resolve_at = resolve_at.astimezone(timezone.utc)
        except Exception:
            skipped += 1
            continue

        netuid = row.get("netuid")
        if netuid is None:
            skipped += 1
            continue

        try:
            status, price, meta = price_at_resolve_at(netuid, resolve_at)
        except Exception:
            skipped += 1
            continue
        if status != "ok" or price <= 0:
            skipped += 1
            continue

        try:
            reference = float(
                row.get("reference_price")
                or (row.get("subnet_snapshot") or {}).get("price")
                or 0
            )
        except (TypeError, ValueError):
            reference = 0.0
        if reference <= 0:
            skipped += 1
            continue
        if is_price_unit_mismatch(reference, price):
            skipped += 1
            continue

        actual_pct = compute_actual_pct(reference, price)
        correct, new_outcome = grade_prediction(row, actual_pct)

        if dry_run:
            details.append({
                "netuid": netuid,
                "id": row.get("id"),
                "would_grade": new_outcome,
                "price": price,
            })
            recovered += 1
            continue

        from internal.council.capture import stamp_capture_fields

        capture = stamp_capture_fields(row, actual_pct)
        expert, _source = resolver._stamp_expert_attribution(row)
        resolver._ensure_subnet_snapshot(row)
        row["actual_pct"] = actual_pct
        row["outcome"] = new_outcome
        row["correct"] = bool(correct)
        row["status"] = "resolved"
        row["resolved_price"] = price
        row["resolved_at"] = resolve_at.isoformat().replace("+00:00", "Z")
        row["recovered_at"] = _utcnow_iso()
        row["recovery"] = {"from": outcome, "price_source": meta.get("price_source")}
        _stamp_learning_effects_pending(row)
        recovered_rows.append({
            "row": row,
            "actual_pct": actual_pct,
            "new_outcome": new_outcome,
            "correct": bool(correct),
            "price": price,
            "resolve_at": resolve_at,
            "meta": meta,
            "capture": capture,
            "expert": expert,
            "prior_outcome": outcome,
        })
        recovered += 1

    # One timeout per sweep, not _MAX_RECOVER × effects × deadline (default 20×5×5s).
    apply_lock_gave_up = False
    receipts_lock_gave_up = False

    def _settled_warnings(row: Dict[str, Any], effect: str) -> Optional[List[str]]:
        # A finalize receipt is written only after a clean finalize, so a retryable stamp
        # (judge_nudge_failed, portfolios_unobservable) left on the row is stale once finalize
        # settles without a replay. Best-effort sink warnings are real and stay.
        stamped = row.get("side_effect_warnings")
        if effect != "finalize" or not stamped:
            return None
        from internal.council.resolver import _JUDGE_NUDGE_FAILED, _RETRYABLE_FINALIZE_WARNINGS

        return [
            w for w in stamped
            if not (w in _RETRYABLE_FINALIZE_WARNINGS or str(w).startswith(_JUDGE_NUDGE_FAILED))
        ]

    def _note_lock_timeout(row, *, apply_timeout: bool = False, receipts_timeout: bool = False) -> None:
        nonlocal apply_lock_gave_up, receipts_lock_gave_up
        effect_incomplete.append(row.get("id"))
        incomplete.append(row.get("id"))
        if apply_timeout:
            apply_lock_gave_up = True
            apply_lock_timed_out.append(row.get("id"))
        if receipts_timeout:
            receipts_lock_gave_up = True
            receipts_lock_timed_out.append(row.get("id"))

    def _run_effects(items: List[Dict[str, Any]]) -> None:
        nonlocal apply_lock_gave_up, receipts_lock_gave_up
        for item in items:
            row = item["row"]
            key = _row_key(row)
            effects_row = row.get("learning_effects")
            if isinstance(effects_row, dict):
                pending = list(effects_row.get("pending") or [])
                indeterminate = list(effects_row.get("indeterminate") or [])
            else:
                pending = _pending_list(row)
                indeterminate = []
            # Read once, before any effect runs. Settling an effect rewrites the in-memory
            # marker without these keys. Only the resolver stamps them, so a row recovered
            # from expired keeps the old replay: no judge nudge, no prediction for pump.
            live_marker = isinstance(effects_row, dict) and bool(effects_row.get("live"))
            replay_judge_nudge = live_marker and bool(effects_row.get("judge_nudge"))
            scenario_signals = (
                (effects_row.get("scenario_signals") or {}) if isinstance(effects_row, dict) else {}
            )
            # Dedup: an effect is processed once. Indeterminate names take the receipt-only
            # branch even if they also appear in pending, and they go first, so a judge or signal
            # sub-effect is settled before finalize or signal replays and sees its receipt.
            indeterminate_set = set(indeterminate)
            work = indeterminate + [name for name in pending if name not in indeterminate_set]
            for effect in list(work):
                replay_warnings = None
                # Fail-closed: a None key collides in has_effect_receipt and
                # _ledger_effect_state, so do not consult either.
                if key is None:
                    effect_incomplete.append(row.get("id"))
                    incomplete.append(row.get("id"))
                    continue
                if apply_lock_gave_up:
                    _note_lock_timeout(row, apply_timeout=True)
                    continue
                if receipts_lock_gave_up:
                    _note_lock_timeout(row, receipts_timeout=True)
                    continue
                try:
                    already = has_effect_receipt(key, effect)
                except LearningEffectReceiptsUnreadable:
                    logger.exception("expired recovery receipts unreadable")
                    effect_incomplete.append(row.get("id"))
                    incomplete.append(row.get("id"))
                    continue
                except LearningEffectReceiptsLockTimeout:
                    logger.exception("expired recovery receipts lock timeout")
                    _note_lock_timeout(row, receipts_timeout=True)
                    continue
                if already or effect in indeterminate_set:
                    if not already:
                        try:
                            write_effect_receipt(key, effect)
                        except LearningEffectReceiptsLockTimeout:
                            logger.exception("expired recovery indeterminate receipt rewrite timed out")
                            _note_lock_timeout(row, receipts_timeout=True)
                            continue
                        except Exception:
                            logger.exception("expired recovery indeterminate receipt rewrite failed")
                            effect_incomplete.append(row.get("id"))
                            incomplete.append(row.get("id"))
                            receipts_write_failed.append(row.get("id"))
                            continue
                    try:
                        _move_effect_on_ledger(row, effect, warnings=_settled_warnings(row, effect))
                    except Exception:
                        logger.exception("expired recovery receipt stamp failed")
                        effect_incomplete.append(row.get("id"))
                        incomplete.append(row.get("id"))
                        raise
                    continue
                try:
                    with _apply_lock():
                        try:
                            if has_effect_receipt(key, effect):
                                state = "receipted"
                            else:
                                state = _ledger_effect_state(key, effect)
                                if state == "pending":
                                    adopt_ledger_effects(row, _ledger_effects(key))
                        except LearningEffectReceiptsLockTimeout:
                            logger.exception("expired recovery under-lock recheck lock timeout")
                            _note_lock_timeout(row, receipts_timeout=True)
                            continue
                        except LearningEffectReceiptsUnreadable:
                            # Existing unreadable path surfaces as effects_incomplete.
                            logger.exception("expired recovery under-lock recheck unreadable")
                            effect_incomplete.append(row.get("id"))
                            incomplete.append(row.get("id"))
                            continue
                        except Exception:
                            logger.exception("expired recovery under-lock recheck failed")
                            effect_incomplete.append(row.get("id"))
                            incomplete.append(row.get("id"))
                            continue
                        if state in ("receipted", "indeterminate", "done"):
                            if state == "indeterminate":
                                try:
                                    write_effect_receipt(key, effect)
                                except LearningEffectReceiptsLockTimeout:
                                    _note_lock_timeout(row, receipts_timeout=True)
                                    continue
                                except Exception:
                                    effect_incomplete.append(row.get("id"))
                                    incomplete.append(row.get("id"))
                                    receipts_write_failed.append(row.get("id"))
                                    continue
                            try:
                                _move_effect_on_ledger(row, effect, warnings=_settled_warnings(row, effect))
                            except Exception:
                                effect_incomplete.append(row.get("id"))
                                incomplete.append(row.get("id"))
                                raise
                            continue
                        if state == "absent":
                            effect_incomplete.append(row.get("id"))
                            incomplete.append(row.get("id"))
                            continue
                        result = resolver.EffectResult.APPLIED
                        if effect == "expert":
                            if not resolver._skip_council_learning(row):
                                result = resolver._effect_result(
                                    resolver._nudge_attributed_expert(
                                        row,
                                        correct=item.get("correct"),
                                        capture=item.get("capture"),
                                        stamped_expert=item.get("expert"),
                                    )
                                )
                        elif effect == "impact":
                            if not resolver._skip_council_learning(row):
                                result = resolver._effect_result(
                                    resolver._apply_impact_guarded(row, bool(item.get("correct")))
                                )
                        elif effect == "finalize":
                            from internal.council.capture import stamp_capture_fields as _stamp
                            from internal.judges.portfolios import observe_portfolios

                            capture = item.get("capture") or _stamp(row, float(row.get("actual_pct") or 0))
                            resolve_at = item.get("resolve_at") or row.get("resolved_at")
                            if hasattr(resolve_at, "isoformat"):
                                resolved_at = resolve_at.isoformat().replace("+00:00", "Z")
                            else:
                                resolved_at = str(resolve_at or row.get("resolved_at") or _utcnow_iso())
                            # The flush may have stamped warnings from its own run. Judge this replay
                            # only by what it reports, then record exactly that on the row.
                            # atomic_finalize_resolution clears the old stamp itself, after reading
                            # which judges still owe a nudge from it.
                            resolver.atomic_finalize_resolution(
                                row,
                                actual_pct=float(item.get("actual_pct") if item.get("actual_pct") is not None else row.get("actual_pct") or 0),
                                outcome=str(item.get("new_outcome") or row.get("outcome") or ""),
                                correct=item.get("correct") if item.get("correct") is not None else row.get("correct"),
                                resolved_price=float(item.get("price") if item.get("price") is not None else row.get("resolved_price") or 0),
                                resolved_at=resolved_at,
                                price_meta=item.get("meta"),
                                apply_judge_nudge=replay_judge_nudge,
                                allow_no_stamp_fallback=replay_judge_nudge,
                            )
                            warnings_after = list(row.get("side_effect_warnings") or [])
                            # A replay under a revoke ran no finalize sink, so it has no evidence to
                            # replace the stamp with. Leave what an earlier run recorded.
                            # A revoke skips the finalize sinks that come after it, and it is one-way, so
                            # one seen after the replay may have cut it short. Silence is then not
                            # evidence, and the earlier stamp stays.
                            result = resolver._finalize_result(warnings_after)
                            replay_warnings = None if resolver._cycle_writes_revoked_safe() else warnings_after
                            if result is not resolver.EffectResult.APPLIED:
                                # Revoked or a judge nudge failed: no sink evidence, so no receipt.
                                logger.warning("expired recovery finalize %s, left pending id=%s", result.value, row.get("id"))
                                if replay_warnings:
                                    # The next sweep reads this stamp to learn which judges still owe a nudge.
                                    try:
                                        move_effects_on_ledger([], warnings={key: replay_warnings}, caller="expired_recovery")
                                    except Exception:
                                        logger.exception("expired recovery could not stamp finalize warnings id=%s", row.get("id"))
                                close_incomplete.append(row.get("id"))
                                incomplete.append(row.get("id"))
                                continue
                            obs = observe_portfolios()
                            still_open = False
                            if obs.get("kind") == "unreadable":
                                still_open = True
                            elif obs.get("kind") != "missing":
                                still_open = _prediction_still_open(row.get("id"), row=row, observation=obs)
                            if still_open:
                                close_incomplete.append(row.get("id"))
                                incomplete.append(row.get("id"))
                                continue
                        elif effect == "scenario":
                            if not resolver._skip_council_learning(row):
                                result = resolver._effect_result(
                                    resolver._record_scenario_outcome(
                                        row,
                                        item.get("actual_pct", row.get("actual_pct")),
                                        item.get("new_outcome", row.get("outcome")),
                                        item.get("correct", row.get("correct")),
                                        item.get("expert", row.get("expert")),
                                        rsi_signal=scenario_signals.get("rsi"),
                                        volume_signal=scenario_signals.get("volume"),
                                    )
                                )
                        elif effect == "signal":
                            if not resolver._skip_council_learning(row):
                                result = resolver._effect_result(
                                    resolver._nudge_signal_weights(
                                        row, item.get("correct", row.get("correct")), capture=item.get("capture")
                                    )
                                )
                        elif effect == "pump":
                            try:
                                result = resolver._effect_result(
                                    resolver._adapt_pump_calibration(row if live_marker else None)
                                )
                            except Exception:
                                logger.exception("expired recovery pump calibration raised id=%s", row.get("id"))
                                result = resolver.EffectResult.FAILED
                        if result is not resolver.EffectResult.APPLIED:
                            logger.warning("expired recovery effect %s %s, left pending id=%s", effect, result.value, row.get("id"))
                            effect_incomplete.append(row.get("id"))
                            incomplete.append(row.get("id"))
                            continue
                        # Crash window: if we die after the effect applies and before this
                        # receipt or indeterminate marker lands, retry can double-apply.
                        # If the receipt write fails, retry the indeterminate merge once
                        # before giving up. If both mark attempts fail, the effect stays
                        # pending (accepted residual). Do not add a pre-effect claim.
                        try:
                            write_effect_receipt(key, effect)
                        except Exception as write_exc:
                            logger.exception("expired recovery effect applied but receipt write failed")
                            mark_failed = False
                            try:
                                _mark_effect_indeterminate(row, effect)
                            except Exception:
                                logger.exception("expired recovery indeterminate mark failed; retrying once")
                                try:
                                    _mark_effect_indeterminate(row, effect)
                                except Exception:
                                    logger.exception("expired recovery indeterminate mark failed twice")
                                    mark_failed = True
                            # A post-effect receipts-lock timeout still arms the
                            # per-sweep latch so later effects do not wait N×deadline.
                            # This row may already be indeterminate; later rows must
                            # not run. The held-lock tests assert zero effect calls;
                            # this path does not.
                            if isinstance(write_exc, LearningEffectReceiptsLockTimeout):
                                _note_lock_timeout(row, receipts_timeout=True)
                            else:
                                effect_incomplete.append(row.get("id"))
                                incomplete.append(row.get("id"))
                                receipts_write_failed.append(row.get("id"))
                            continue
                        _move_effect_on_ledger(row, effect, warnings=replay_warnings)
                except LearningEffectApplyLockTimeout:
                    logger.exception("expired recovery apply lock timeout")
                    _note_lock_timeout(row, apply_timeout=True)
                    continue
                except LearningEffectReceiptsLockTimeout:
                    logger.exception("expired recovery receipts lock timeout")
                    _note_lock_timeout(row, receipts_timeout=True)
                    continue
                except Exception:
                    logger.exception("expired recovery post-commit effects failed")
                    effect_incomplete.append(row.get("id"))
                    incomplete.append(row.get("id"))
                    raise

    if not dry_run and recovered:
        try:
            result = merge_ledger_changes(
                before, data, caller="expired_recovery", trigger="expired_recovery",
                stats_fn=resolver._compute_stats,
            )
        except Exception as exc:
            return _fail(
                "persist_failed",
                error=str(exc),
                incomplete_ids=incomplete or None,
            )
        if result.outcome is not PersistOutcome.APPLIED:
            reason = result.reason.value if result.reason is not None else "persist_refused"
            return _fail(
                reason,
                error=reason,
                recovered=0,
                incomplete_ids=incomplete or None,
            )
        committed = set(result.committed_keys or ())
        applied_rows = [item for item in recovered_rows if _row_key(item["row"]) in committed]
        recovered = len(applied_rows)
        conflict_keys = tuple(result.conflicts or ())
        try:
            _run_effects(applied_rows)
        except Exception as exc:
            return _fail(
                "effects_incomplete",
                error=str(exc),
                recovered=recovered,
                incomplete_ids=incomplete or None,
            )
        if conflict_keys:
            return _fail(
                "persist_conflict",
                error="persist_conflict",
                recovered=recovered,
                conflicts=[list(k) if isinstance(k, tuple) else k for k in conflict_keys],
                incomplete_ids=incomplete or None,
            )

    if not dry_run and (retryable_pending or retryable_indeterminate):
        # Reload so receipt stamps from a preceding grade pass are visible.
        try:
            fresh = load_predictions(fail_closed=True)
        except Exception as exc:
            return _fail("ledger_unreadable", error=str(exc), recovered=recovered)
        from internal.council.capture import capture_from_row
        # Rows recovered above already had their effects tried in this sweep.
        tried_this_sweep = {_row_key(item["row"]) for item in applied_rows}
        pending_items = []
        for row in _both_buckets(fresh):
            if not isinstance(row, dict) or _row_key(row) in tried_this_sweep:
                continue
            effects = row.get("learning_effects") if isinstance(row.get("learning_effects"), dict) else {}
            pending = effects.get("pending") or []
            indeterminate = effects.get("indeterminate") or []
            if (pending or indeterminate) and str(row.get("outcome") or "").lower() not in _RETIRED:
                pending_items.append({
                    "row": row,
                    "actual_pct": row.get("actual_pct"),
                    "new_outcome": row.get("outcome"),
                    "correct": row.get("correct"),
                    "price": row.get("resolved_price"),
                    "resolve_at": row.get("resolved_at"),
                    "meta": {"price_source": row.get("price_source")},
                    "capture": capture_from_row(row),
                    "expert": row.get("expert"),
                })
        if pending_items:
            try:
                _run_effects(pending_items)
            except Exception as exc:
                return _fail(
                    "effects_incomplete",
                    error=str(exc),
                    recovered=recovered,
                    incomplete_ids=incomplete or None,
                )

    if incomplete:
        if apply_lock_timed_out:
            reason = "effect_apply_lock_timeout"
        elif receipts_lock_timed_out:
            reason = "receipts_lock_timeout"
        elif receipts_write_failed:
            reason = "receipts_write_failed"
        elif effect_incomplete:
            reason = "effects_incomplete"
        else:
            reason = "judge_close_incomplete"
        return _fail(
            reason,
            error=reason,
            recovered=recovered,
            incomplete_ids=incomplete,
        )

    logger.info("expired recovery: recovered=%s skipped=%s", recovered, skipped)
    return {
        "ok": True,
        "dry_run": dry_run,
        "recovered": recovered,
        "skipped": skipped,
        "details": details[:10],
    }
