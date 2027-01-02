"""
Daily pick persistence engine for the Council.

Wraps ``select_daily_pick`` with date-based caching, regime classification,
and rotation summary so the daily pick is deterministic and auditable.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from internal.council.daily_pick import select_daily_pick
from internal.council.stage_trace import stage
from internal.file_utils import daily_picks_path, file_lock, safe_write_json
from internal.council.scenario_memory import classify_regime
from internal.council.rotation_tracker import get_rotation_summary
from internal.council.publish_gate import (
    hold_kind_for,
    hold_reason_for,
    is_live_feed,
    publish_blockers,
)
from internal.subnets.tradable import is_tradable_subnet, subnet_netuid, subnet_volume, tradable_subnets

logger = logging.getLogger(__name__)

DAILY_PICKS_PATH = os.path.join("data", "daily_picks.json")


_UNREADABLE_KINDS = ("unreadable", "transient")
_UNREADABLE_WARN_EVERY_SECONDS = 60.0
_unreadable_last_warned: Dict[str, float] = {}


def _load_checked(path: Optional[str] = None) -> Tuple[str, List[Dict[str, Any]], Optional[str]]:
    """Classify the on-disk picks list once at the file boundary.

    Returns ``(kind, records, error)``. ``missing`` means a legitimately fresh
    start. ``unreadable`` (bad bytes, empty, not a list) and ``transient`` (OS
    read error) both mean the history exists but cannot be trusted right now,
    so no write or decision may be built on ``records``.
    """
    path = daily_picks_path(path, DAILY_PICKS_PATH)
    try:
        with open(path, "r", encoding="utf-8") as handle:
            raw = handle.read()
    except FileNotFoundError:
        return "missing", [], None
    except UnicodeDecodeError:
        return "unreadable", [], "encoding"
    except Exception as exc:
        return "transient", [], str(exc)
    if not raw.strip():
        return "unreadable", [], "empty"
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return "unreadable", [], "parse"
    if not isinstance(data, list):
        return "unreadable", [], "not_list"
    return "loaded", data, None


def _load(path: Optional[str] = None) -> List[Dict[str, Any]]:
    """Read-only display paths: unreadable history shows as empty, never raises."""
    kind, records, error = _load_checked(path)
    if kind in _UNREADABLE_KINDS:
        key = f"{path}:{kind}"
        now = time.monotonic()
        last = _unreadable_last_warned.get(key)
        if last is None or now - last >= _UNREADABLE_WARN_EVERY_SECONDS:
            _unreadable_last_warned[key] = now
            logger.warning("daily_picks.json %s (%s); read paths see no history", kind, error)
    return records


def _parse_iso(raw: Any) -> Optional[datetime]:
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _row_stamp(row: Optional[Dict[str, Any]]) -> Optional[datetime]:
    """When this attempt started. Legacy rows only have timestamp_utc."""
    if not isinstance(row, dict):
        return None
    return _parse_iso(row.get("build_started_at")) or _parse_iso(row.get("timestamp_utc"))


def _row_seq(row: Optional[Dict[str, Any]]) -> Optional[int]:
    """Ledger decision_seq on a mirrored row; None for rows written without one."""
    seq = row.get("decision_seq") if isinstance(row, dict) else None
    return seq if isinstance(seq, int) and not isinstance(seq, bool) else None


def _now_stamp() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


_locked_daily_picks = file_lock


def _save(
    records: List[Dict[str, Any]],
    path: Optional[str] = None,
    target_date: Optional[str] = None,
    *,
    source: str = "unknown",
) -> bool:
    """Persist daily picks. Return False when today's incoming row is older.

    Reloads under the file lock so an abandoned worker cannot replace a row
    whose build_started_at is later, and cannot drop history loaded by the
    winner. Same check-then-write as score snapshot publish.

    ``target_date`` is the UTC day the caller built the row for. Only that row
    is merged into the on-disk history, and the save is refused once the UTC
    day has moved on, so a build that straddles midnight cannot touch Day 2.
    Records with no row for that day are refused and nothing is written.
    ``source`` names the caller and is only used to label the stale-day warning.
    """
    path = daily_picks_path(path, DAILY_PICKS_PATH)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    incoming_today = _find_today(records, target_date)
    with _locked_daily_picks(path):
        kind, disk, error = _load_checked(path)
        if kind in _UNREADABLE_KINDS:
            logger.error(
                "daily pick save refused: %s is %s (%s); leaving it untouched", path, kind, error
            )
            return False
        disk_today = _find_today(disk, target_date)
        incoming_hold = isinstance(incoming_today, dict) and bool(incoming_today.get("scheduler_hold"))
        disk_hold = isinstance(disk_today, dict) and bool(disk_today.get("scheduler_hold"))
        if incoming_hold and isinstance(disk_today, dict) and _is_real_row(disk_today):
            logger.info("daily pick hold skipped: a real row is already on disk")
            return False
        incoming_seq, disk_seq = _row_seq(incoming_today), _row_seq(disk_today)
        if source == "ledger_outbox" and incoming_seq is not None:
            # Per-day decision_seq is the ledger's order; accept over a seq-less disk row.
            is_older = disk_seq is not None and incoming_seq < disk_seq
        else:
            incoming_stamp, disk_stamp = _row_stamp(incoming_today), _row_stamp(disk_today)
            is_older = (
                incoming_stamp is not None
                and disk_stamp is not None
                and incoming_stamp < disk_stamp
                and not (source == "ledger_outbox" and disk_hold and not incoming_hold)
            )
        if is_older:
            logger.info(
                "daily pick publish skipped: incoming %s (seq %s) is older than on-disk %s (seq %s)",
                incoming_today.get("build_started_at") or incoming_today.get("timestamp_utc"),
                incoming_seq,
                (disk_today or {}).get("build_started_at") or (disk_today or {}).get("timestamp_utc"),
                disk_seq,
            )
            return False
        now_day = _today_str()
        if target_date is not None and target_date != now_day:
            logger.warning(
                "daily pick save refused: built for %s but the UTC day is now %s (source=%s)",
                target_date,
                now_day,
                source,
            )
            return False
        if incoming_today is None:
            logger.info("daily pick save refused: no row for %s in the incoming records", target_date or _today_str())
            return False
        safe_write_json(path, _upsert_today(disk, incoming_today), indent=2)
    return True


def _today_str() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def _terminal_pick_from_decision(pick_date: str, dec: Any) -> Optional[Dict[str, Any]]:
    if dec is None:
        return None
    kind = getattr(dec, "kind", None)
    netuid = getattr(dec, "netuid", None)
    if kind == "published_long" and netuid is not None:
        return {
            "status": "ok",
            "date": pick_date,
            "action": "LONG",
            "decision": kind,
            "netuid": netuid,
            "pick": {
                "netuid": netuid,
                "action": "LONG",
                "decision": kind,
            },
        }
    if kind == "model_hold":
        return {
            "status": "ok",
            "date": pick_date,
            "action": "HOLD",
            "decision": kind,
            "pick": None,
        }
    return None


def _hold_payload(pick_date: str, reason: str, **extra: Any) -> Dict[str, Any]:
    return {
        "status": "ok",
        "date": pick_date,
        "action": "HOLD",
        "reason": reason,
        "pick": None,
        "candidate": None,
        **extra,
    }


def _terminal_pick_from_ledger(pick_date: str) -> Optional[Dict[str, Any]]:
    """Serve an active ledger terminal instead of a stale scheduler_hold on disk."""
    from internal.council_ledger.paths import council_db_path, council_ledger_enabled

    if not council_ledger_enabled():
        return None
    try:
        from internal.council_ledger.store import CouncilLedgerReader

        dec = CouncilLedgerReader(council_db_path()).get_active_terminal(pick_date)
    except Exception:
        return None
    return _terminal_pick_from_decision(pick_date, dec)


# Public reads cannot wait out 5s, the writer's and the reader's default busy wait:
# PICK_READ_TIMEOUT defaults to 0.5s. One resolve opens one connection.
_LEDGER_SERVE_WAIT_S = 0.15


def _is_real_row(row: Dict[str, Any]) -> bool:
    """A row a scheduler hold must not replace."""
    if row.get("scheduler_hold"):
        return False
    if row.get("pick") or row.get("hold_kind") == "model":
        return True
    return row.get("hold_kind") != "data" and bool(
        row.get("epoch_reset_note")
        or row.get("decision") == "model_hold"
        or str(row.get("reason") or "").startswith("Epoch reset")
    )


_LEDGER_PASSTHROUGH = object()
_LEDGER_UNREADABLE = object()
# What a strict read reports as unreadable: a locked, busy or corrupt ledger (DatabaseError covers
# corruption), an OS error, or a ledger blob with a huge number (OverflowError).
_LEDGER_FAULTS = (sqlite3.DatabaseError, OSError, OverflowError)
# A subclass of DatabaseError, so it is a fault's class too: re-raised first as a bug in our own SQL use.
_LEDGER_BUGS = (sqlite3.ProgrammingError,)


def read_ledger_for_serve(
    op: Callable[[Any], Any],
    default: Any,
    warning: str,
    *,
    log: logging.Logger = logger,
    faults: Tuple[type, ...] = (Exception,),
    bugs: Tuple[type, ...] = (),
) -> Any:
    from internal.council_ledger.paths import council_db_path, council_ledger_enabled

    if not council_ledger_enabled():
        return default
    try:
        from internal.council_ledger.store import CouncilLedgerReader

        return op(CouncilLedgerReader(council_db_path(), timeout_s=_LEDGER_SERVE_WAIT_S))
    except faults as exc:
        if isinstance(exc, bugs):
            raise
        log.warning(warning, type(exc).__name__, exc)
        return default


def _unpersisted_hold(pick_date: str, reason: str, hold_kind: str, *, pending: bool = False) -> Dict[str, Any]:
    return _hold_payload(
        pick_date, reason, timestamp_utc=_now_stamp(), hold_kind=hold_kind, persisted=False, pending=pending
    )


class LedgerUnreadable(RuntimeError):
    """The enabled council ledger could not be read, so no served pick is trustworthy."""


def resolve_today_pick_row(
    row: Optional[Dict[str, Any]], pick_date: str, *, strict_ledger: bool = False
) -> Optional[Dict[str, Any]]:
    """Resolve ``pick_date``'s served row: council ledger wins over ``daily_picks.json``."""
    def _read(reader: Any) -> Any:
        snapshot = reader.get_day_snapshot(pick_date)
        decision = snapshot.decision
        if decision is None or (
            decision.kind == "scheduler_hold"
            and row is not None
            and _is_real_row(row)
            and _row_is_servable(row)
            and not snapshot.has_active_terminal
        ):
            return _LEDGER_PASSTHROUGH
        view = snapshot.served_view
        # Inside the try: the gate overflows on a ledger blob with a huge number.
        return view, view is not None and view["is_servable"] and _row_is_servable(view)

    result = read_ledger_for_serve(
        _read,
        _LEDGER_UNREADABLE,
        "ledger pick read failed (%s), serving daily_picks.json: %s",
        # A strict caller writes permanent records, so a bug must reach it as itself.
        faults=_LEDGER_FAULTS if strict_ledger else (Exception,),
        bugs=_LEDGER_BUGS if strict_ledger else (),
    )
    if result is _LEDGER_UNREADABLE:
        from internal.council_ledger.paths import council_ledger_enabled

        if strict_ledger and council_ledger_enabled():
            raise LedgerUnreadable(f"ledger unreadable for {pick_date}; refusing the daily_picks mirror")
        return row
    if result is _LEDGER_PASSTHROUGH:
        return row
    view, servable = result
    if view is None:
        return {**_unpersisted_hold(pick_date, "pick retracted", "model"), "retracted": True}
    if not servable:
        blockers = _row_blockers(view)
        return _unpersisted_hold(
            pick_date, hold_reason_for(view["pick"] or {}, blockers), hold_kind_for(blockers)
        )
    return view


def _find_today(records: Any, target_date: Optional[str] = None) -> Optional[Dict[str, Any]]:
    if not isinstance(records, list):
        return None
    today = target_date or _today_str()
    return next((r for r in reversed(records) if isinstance(r, dict) and r.get("date") == today), None)


def _bool_netuid(entry: Any) -> bool:
    # bool is an int subclass, so int(True) would quietly become netuid 1.
    return isinstance(entry, dict) and any(isinstance(entry.get(k), bool) for k in ("netuid", "id"))


def _served_pick_netuid(pick: Dict[str, Any]) -> Optional[int]:
    if _bool_netuid(pick) or _bool_netuid(pick.get("subnet")):
        return None
    n = subnet_netuid(pick)
    if n is None:
        nested = pick.get("subnet") if isinstance(pick.get("subnet"), dict) else {}
        n = subnet_netuid(nested)
    if n is None:
        raw = pick.get("netuid")
        if raw is None and isinstance(pick.get("subnet"), dict):
            raw = pick["subnet"].get("netuid")
        try:
            n = int(raw) if raw is not None and not isinstance(raw, bool) else None
        except (TypeError, ValueError):
            n = None
    return n


def pick_for_day(
    day: str, *, strict_ledger: bool = False
) -> Tuple[Optional[Dict[str, Any]], Optional[int]]:
    """``day``'s row as served, and the netuid it picked (None when it picked none).

    ``strict_ledger``: raise LedgerUnreadable instead of serving the mirror when the
    enabled ledger cannot be read.
    """
    row = resolve_today_pick_row(_find_today(_load(), day), day, strict_ledger=strict_ledger)
    pick = row.get("pick") if isinstance(row, dict) else None
    return row, _served_pick_netuid(pick) if isinstance(pick, dict) else None


def _disk_agrees_with_held_decision(served: Dict[str, Any], decision: Any) -> bool:
    kind = getattr(decision, "kind", None)
    action = str(served.get("action") or "").upper()
    if kind == "model_hold":
        return (
            action == "HOLD"
            and not served.get("pick")
            and served.get("hold_kind") != "data"
        )
    if kind == "published_long":
        pick = served.get("pick") if isinstance(served.get("pick"), dict) else {}
        held = getattr(decision, "netuid", None)
        try:
            held_n = int(held) if held is not None else None
        except (TypeError, ValueError):
            held_n = None
        return action in ("LONG", "BUY") and _served_pick_netuid(pick) == held_n
    return False


def _upsert_today(records: List[Dict[str, Any]], payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Replace the row for the payload's own date so regen does not duplicate dates."""
    day = payload.get("date") or _today_str()
    kept = [r for r in records if isinstance(r, dict) and r.get("date") != day]
    kept.append(payload)
    return kept


def _subnets_have_prices(subnets: List[Dict[str, Any]]) -> bool:
    for sn in subnets:
        try:
            if float(sn.get("price") or 0) > 0:
                return True
        except (TypeError, ValueError):
            continue
    return False


def _hold_from_stale_boot_data(
    existing: Dict[str, Any],
    subnets: List[Dict[str, Any]],
) -> bool:
    """HOLD scored before subnet hydrate (missing price/volume) should regen once live."""
    if str(existing.get("action", "")).upper() != "HOLD":
        return False
    if not _subnets_have_prices(subnets):
        return False
    cand = existing.get("candidate")
    if not isinstance(cand, dict):
        return False
    sn_block = cand.get("subnet") if isinstance(cand.get("subnet"), dict) else {}
    netuid = sn_block.get("netuid") or cand.get("netuid")
    audit = cand.get("audit") if isinstance(cand.get("audit"), dict) else {}
    concerns = audit.get("concerns") or []
    if any("Missing critical field" in str(c) for c in concerns):
        return True
    try:
        cand_price = float(sn_block.get("price") or cand.get("price") or 0)
    except (TypeError, ValueError):
        cand_price = 0.0
    if cand_price <= 0 and subnet_volume(sn_block) <= 0:
        if netuid is not None:
            live = next((s for s in subnets if s.get("netuid") == netuid), None)
            if isinstance(live, dict):
                try:
                    live_price = float(live.get("price") or 0)
                except (TypeError, ValueError):
                    live_price = 0.0
                if live_price > 0 or subnet_volume(live) > 0:
                    return True
        return True
    return False


def _published_pick_fails_gate(payload: Dict[str, Any]) -> bool:
    """True when a cached LONG would not pass today's publish or directional gates."""
    if str(payload.get("action", "")).upper() not in ("LONG", "BUY"):
        return False
    return bool(_row_blockers(payload))


def _row_blockers(payload: Dict[str, Any]) -> List[str]:
    """Publish blockers of a stored LONG row. A row with no feed_source is not live."""
    pick = payload.get("pick")
    return publish_blockers(pick if isinstance(pick, dict) else {}, feed_source=payload.get("feed_source"))


def _row_is_servable(row: Dict[str, Any]) -> bool:
    """True when a stored LONG still passes today's publish gate."""
    return not _published_pick_fails_gate(row)


def is_servable_today_pick(payload: Dict[str, Any]) -> bool:
    """True when ``payload`` is today's row and still passes the publish gate."""
    return payload.get("date") == _today_str() and _row_is_servable(payload)


def _payload_uses_root(payload: Dict[str, Any]) -> bool:
    """True if cached pick/candidate points at Root or a missing netuid."""
    for key in ("pick", "candidate"):
        block = payload.get(key)
        if not isinstance(block, dict):
            continue
        sn = block.get("subnet") if isinstance(block.get("subnet"), dict) else block
        if isinstance(sn, dict) and not is_tradable_subnet(sn):
            n = subnet_netuid(sn)
            if n is None or n <= 0:
                return True
    return False


def _unreadable_hold(kind: str, error: Optional[str]) -> Dict[str, Any]:
    """Honest, non-persisted HOLD returned when the on-disk history cannot be trusted."""
    logger.error("daily pick decision refused: daily_picks.json is %s (%s)", kind, error)
    return {
        "status": "ok",
        "date": _today_str(),
        "timestamp_utc": _now_stamp(),
        "action": "HOLD",
        "reason": f"daily picks history is {kind}; no pick decided until it is readable",
        "pick": None,
        "candidate": None,
        "persisted": False,
        "daily_picks_unreadable": True,
    }


def _save_refused_hold() -> Dict[str, Any]:
    """Non-persisted HOLD for a refused save that left no row for today on disk."""
    logger.error("daily pick save refused and no row for today is on disk")
    return {
        "status": "ok",
        "date": _today_str(),
        "timestamp_utc": _now_stamp(),
        "action": "HOLD",
        "reason": "save_refused",
        "pick": None,
        "candidate": None,
        "persisted": False,
        "daily_picks_unreadable": False,
    }


def _after_refused_save() -> Dict[str, Any]:
    """What to return once ``_save`` refused: what is on disk, never the unsaved row."""
    kind, records, error = _load_checked()
    if kind in _UNREADABLE_KINDS:
        return _unreadable_hold(kind, error)
    try:
        row = _find_today(records)
    except Exception as exc:
        return _unreadable_hold("unreadable", str(exc))
    return row if row is not None else _save_refused_hold()


def _scheduler_hold_row(reason: str, pick_date: str, started: str) -> Dict[str, Any]:
    return {
        "status": "ok",
        "date": pick_date,
        "timestamp_utc": started,
        "action": "HOLD",
        "reason": reason,
        "pick": None,
        "candidate": None,
        "scheduler_hold": True,
        "regime": "unknown",
        "rotation_summary": {},
        "market_context": {},
        "build_started_at": started,
    }


def write_scheduler_hold(reason: str) -> Dict[str, Any]:
    """Persist an honest HOLD when the background tick cannot finish scoring."""
    reason = (reason or "daily pick scheduler failed").strip() or "daily pick scheduler failed"
    from internal.council_ledger.paths import council_db_path, council_ledger_enabled

    if council_ledger_enabled():
        pick_date = _today_str()
        from internal.council_ledger.outbox import drain_outbox_events
        from internal.council_ledger.store import CouncilLedgerWriter, LedgerWriteRefused

        try:
            with CouncilLedgerWriter(council_db_path()) as writer:
                held = writer.record_scheduler_hold(
                    pick_date_utc=pick_date,
                    reason=reason,
                    outbox_decision_row=_scheduler_hold_row(reason, pick_date, _now_stamp()),
                )
                # A failed tick never reaches its own drain, even when a terminal already won.
                try:
                    drain_outbox_events(writer)
                except Exception as exc:
                    logger.warning("scheduler hold mirror drain failed: %s", exc)
            if held.recorded:
                return _hold_payload(
                    pick_date, held.reason or reason, scheduler_hold=True, persisted=True
                )
            if held.decision is None:
                return _hold_payload(
                    pick_date, held.reason or "scheduler_hold_not_recorded", persisted=False
                )
            kind_loaded, records, _err = _load_checked()
            if kind_loaded not in _UNREADABLE_KINDS:
                served = _find_today(records, pick_date)
                if (
                    served is not None
                    and not served.get("scheduler_hold")
                    and _disk_agrees_with_held_decision(served, held.decision)
                ):
                    return served
            terminal_row = _terminal_pick_from_decision(pick_date, held.decision)
            return terminal_row or _hold_payload(
                pick_date, "ledger_terminal_unreadable", persisted=False
            )
        except Exception as exc:
            refused = isinstance(exc, LedgerWriteRefused)
            (logger.debug if refused else logger.warning)(
                "ledger record_scheduler_hold %s: %s",
                "refused" if refused else "failed",
                exc,
            )
            pick_date = _today_str()
            terminal = _terminal_pick_from_ledger(pick_date)
            if terminal is not None:
                return terminal
            extra = {"ledger_write_refused": True} if refused else {}
            return _hold_payload(
                pick_date,
                "ledger_write_refused" if refused else "ledger_write_failed",
                scheduler_hold=True,
                persisted=False,
                **extra,
            )
    kind, records, error = _load_checked()
    if kind in _UNREADABLE_KINDS:
        return _unreadable_hold(kind, error)
    started = _now_stamp()
    op_date = started[:10]
    payload = _scheduler_hold_row(reason, op_date, started)
    existing = _find_today(records, op_date)
    if isinstance(existing, dict) and _is_real_row(existing):
        return existing
    records = _upsert_today(records, payload)
    if not _save(records, target_date=op_date, source="scheduler_hold"):
        return _after_refused_save()
    return payload


def get_or_create_today_pick(
    subnets: List[Dict[str, Any]],
    market_context: Optional[Dict[str, Any]] = None,
    force: bool = False,
    is_cancelled: Optional[Callable[[], bool]] = None,
    feed_source: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """
    Return today's daily pick, creating it if necessary.

    If ``force`` is False and a record already exists for today, the stored
    record is returned. Otherwise a new pick is generated via
    ``select_daily_pick``, optionally downgraded to HOLD when confidence is
    low, and persisted.
    """
    market_context = market_context or {}
    normalized_source = str(feed_source or "").strip().lower() or None
    started = _now_stamp()
    op_date = started[:10]
    subnets = tradable_subnets(subnets)
    kind, records, error = _load_checked()
    if kind in _UNREADABLE_KINDS:
        return _unreadable_hold(kind, error)

    if not force:
        existing = _find_today(records, op_date)
        if existing is not None and not _payload_uses_root(existing):
            # Scheduler timeout/failure HOLD — keep retrying a real score this UTC day.
            if existing.get("scheduler_hold"):
                logger.info("daily pick: regen scheduler_hold")
            # Data HOLD (feed, price, audit): final only until a live feed arrives.
            elif existing.get("hold_kind") == "data":
                if not is_live_feed(feed_source):
                    return existing
                logger.info("daily pick: regen data HOLD now that a live feed arrived")
            # HOLD with no audited pick: attach a live candidate for display only
            # (does not change the persisted HOLD decision or invent a BUY).
            elif (
                existing.get("pick") is None
                and str(existing.get("action", "")).upper() == "HOLD"
                and subnets
                and existing.get("candidate") is None
            ):
                # ponytail: never run select_daily_pick on the read path — it wedges
                # single-worker Fly (/api/daily-pick 0-byte timeouts). Candidate is
                # optional display sugar; dossier hydrates without it.
                return existing
            elif _hold_from_stale_boot_data(existing, subnets):
                logger.info("daily pick: regen stale boot HOLD once subnets hydrated")
            elif _published_pick_fails_gate(existing):
                logger.info("daily pick: regen stale published LONG that fails publish gates")
            else:
                return existing
        # Stale Root-era cache: fall through and regenerate.

    if not subnets:
        payload: Dict[str, Any] = {
            "status": "ok",
            "date": op_date,
            "timestamp_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "action": "HOLD",
            "reason": "No subnets available",
            "pick": None,
            "candidate": None,
            "regime": classify_regime(market_context),
            "rotation_summary": get_rotation_summary(subnets),
            "market_context": market_context,
            "feed_source": normalized_source,
            "hold_kind": "data",
            "build_started_at": started,
        }
        records = _upsert_today(records, payload)
        if is_cancelled is not None and is_cancelled():
            logger.warning("daily pick aborted before save: worker was cancelled or timed out")
            return None
        if not _save(records, target_date=op_date, source="no_subnets_hold"):
            return _after_refused_save()
        try:
            from internal.learning.prediction_loop import record_hold_decision

            record_hold_decision(
                reason="No subnets available",
                horizon_type="day",
                record_shadow=False,
                pick_date=op_date,
            )
        except Exception as exc:
            logger.warning("record_hold_decision failed (no subnets): %s", exc)
        return payload

    pick = select_daily_pick(subnets, market_context, feed_source=feed_source)
    blockers = publish_blockers(pick, feed_source=feed_source)

    hold_kind: Optional[str] = None
    if blockers:
        action = "HOLD"
        stored_pick: Optional[Dict[str, Any]] = None
        hold_kind = hold_kind_for(blockers)
        reason = hold_reason_for(pick, blockers)
        candidate: Optional[Dict[str, Any]] = pick if is_live_feed(feed_source) else None
    else:
        action = pick.get("action", "long")
        stored_pick = pick
        reason = None
        candidate = None

    payload = {
        "status": "ok",
        "date": op_date,
        "timestamp_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "regime": classify_regime(market_context),
        "rotation_summary": get_rotation_summary(subnets),
        "action": action,
        "pick": stored_pick,
        "candidate": candidate,
        "reason": reason,
        "hold_kind": hold_kind,
        "feed_source": normalized_source,
        "market_context": market_context,
        "build_started_at": started,
    }

    records = _upsert_today(records, payload)
    if is_cancelled is not None and is_cancelled():
        logger.warning("daily pick aborted before save: worker was cancelled or timed out")
        return None
    with stage("save"):
        saved = _save(records, target_date=op_date, source="scored")
    if not saved:
        return _after_refused_save()

    if stored_pick is not None:
        try:
            sn = stored_pick.get("subnet") if isinstance(stored_pick.get("subnet"), dict) else {}
            netuid = sn.get("netuid")
            subnet_row = next((s for s in subnets if s.get("netuid") == netuid), None)
            if subnet_row and float(subnet_row.get("price", 0) or 0) > 0:
                with stage("record_prediction"):
                    from internal.learning.prediction_loop import record_pick_prediction as _record_pick

                    pick_record = _record_pick(
                        stored_pick,
                        subnet_row,
                        horizon_type="day",
                        market_context=market_context,
                        # P2 on #1748: pass the operation date explicitly instead of
                        # relying on record_pick's UTC-today default (matches
                        # ledger_heal.py:165 and _save's target_date).
                        pick_date=op_date,
                        return_record=True,
                    )
                if isinstance(pick_record, dict):
                    # Stub/fixture compatibility: some tests replace
                    # record_pick_prediction with a plain-dict lambda.
                    uncommitted = False
                else:
                    uncommitted = pick_record is None or not pick_record.ledger_committed
                # F5 / 0b: a published LONG whose ledger write is skipped or
                # uncommitted must be visible. The PickRecord used to be
                # discarded silently here (ledger-0 draft:5).
                if uncommitted:
                    logger.warning(
                        "daily_pick.prediction_missing netuid=%s reason=%s",
                        (stored_pick.get("subnet") or {}).get("netuid")
                        if isinstance(stored_pick, dict) else None,
                        (pick_record.reason if not isinstance(pick_record, dict) and pick_record is not None else "uncommitted"),
                    )
        except Exception as exc:
            logger.warning(
                "record_pick_prediction failed for daily pick netuid=%s: %s",
                (stored_pick.get("subnet") or {}).get("netuid") if isinstance(stored_pick, dict) else None,
                exc,
            )
    elif action == "HOLD":
        try:
            from internal.learning.prediction_loop import record_hold_decision

            # Prefer live subnet row for shadow price when candidate has netuid.
            subnet_row = None
            if isinstance(candidate, dict):
                sn = candidate.get("subnet") if isinstance(candidate.get("subnet"), dict) else {}
                netuid = sn.get("netuid") or candidate.get("netuid")
                if netuid is not None:
                    subnet_row = next((s for s in subnets if s.get("netuid") == netuid), None)
            with stage("record_prediction"):
                record_hold_decision(
                    candidate=candidate,
                    reason=reason,
                    horizon_type="day",
                    subnet=subnet_row,
                    market_context=market_context,
                    record_shadow=hold_kind != "data",
                    pick_date=op_date,
                )
        except Exception as exc:
            logger.warning("record_hold_decision failed: %s", exc)

    return payload


def strip_nested_pick_unless_published_action(row: Dict[str, Any]) -> Dict[str, Any]:
    """Shallow copy for serve paths: nested ``pick`` only when parent action is LONG/BUY."""
    out = dict(row)
    if str(row.get("action", "")).upper() not in ("LONG", "BUY"):
        out["pick"] = None
    return out


def get_today_pick_readonly() -> Dict[str, Any]:
    """Today's pick for display paths. Never creates or persists a row.

    A published LONG that fails the publish gate, or no row at all, comes back
    as a non-persisted HOLD.
    """
    today = _today_str()
    row = resolve_today_pick_row(_find_today(_load()), today)
    if row is not None and _row_is_servable(row):
        return strip_nested_pick_unless_published_action(row)
    blockers = _row_blockers(row) if row is not None else []
    return _unpersisted_hold(
        today,
        hold_reason_for(row.get("pick") or {}, blockers) if blockers else "no pick published today",
        hold_kind_for(blockers) if blockers else "data",
        pending=row is None,
    )
