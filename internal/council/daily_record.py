"""Clean daily price record: one frozen snapshot per UTC day, graded once a day later.

The first capture of a day wins and a grade is never rewritten. SQLite triggers
block SQL writes that would break either, ``INSERT OR REPLACE`` included. They
are a guard for the app, not tamper proofing: anyone with the file can DROP
TRIGGER. A ``days`` row seals its day, so it is written after that day's other
rows. Every ``now`` is timezone-aware UTC.
"""

from __future__ import annotations

import logging
import math
import os
import sqlite3
import statistics
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Dict, Iterator, List, Optional, Tuple

from fetchers._sqlite import db_conn, ensure_schema, write_conn
from internal.council.grading import compute_actual_pct, is_price_unit_mismatch

logger = logging.getLogger(__name__)

# Bump when the capture or grade rule changes. Old rows keep the version that made them.
GRADER_VERSION = "price-v1"
# Captures happen only in this UTC window, so consecutive days sit about 24h apart.
CAPTURE_FROM = time(0, 30)
CAPTURE_UNTIL = time(3, 0)
# A day is sealed once, so the capture waits for the pick decision. A readable pick seals at the first
# tick at or after this time, since a pick can still be retracted or replaced until then. From here
# to CAPTURE_UNTIL is 30 minutes, so two ticks fall in it, and one skipped or failed tick still leaves another.
PICK_WAIT_UNTIL = time(2, 30)
# An unreadable pick, or one missing from the universe, seals as unknown only at the final tick of the
# window. The first tick at or after it falls in the last 15 minutes before CAPTURE_UNTIL, so a ledger
# fault or a partial snapshot on an earlier tick can recover.
PICK_FINAL_TICK = time(2, 45)
MIN_PRICED_SHARE = 0.9
PICK_STATUSES = ("picked", "no_pick", "unknown")
TICK_SECONDS = 900

_SCHEMA = """
CREATE TABLE IF NOT EXISTS days (
    day TEXT PRIMARY KEY, captured_at TEXT NOT NULL, grader_version TEXT NOT NULL,
    price_source TEXT NOT NULL, subnet_count INTEGER NOT NULL, priced_count INTEGER NOT NULL,
    pick_netuid INTEGER, pick_status TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS subnets (
    day TEXT NOT NULL, netuid INTEGER NOT NULL, name TEXT, price REAL, price_source TEXT,
    registered_at INTEGER, grader_version TEXT NOT NULL, PRIMARY KEY (day, netuid)
);
CREATE TABLE IF NOT EXISTS grades (
    day TEXT NOT NULL, netuid INTEGER NOT NULL, status TEXT NOT NULL,
    start_price REAL, end_price REAL, move_pct REAL, median_pct REAL, excess_pct REAL,
    start_source TEXT, end_source TEXT, grader_version TEXT NOT NULL, graded_at TEXT NOT NULL,
    PRIMARY KEY (day, netuid)
);
"""
# table -> (key match for an existing row, whether the days row seals the day against new rows)
_APPEND_ONLY = {
    "days": ("day = NEW.day", False),
    "subnets": ("day = NEW.day AND netuid = NEW.netuid", True),
    "grades": ("day = NEW.day AND netuid = NEW.netuid", False),
}


def db_path() -> str:
    return os.environ.get("DAILY_RECORD_DB_PATH") or os.path.join(
        os.environ.get("DATA_DIR", "data"), "daily_record.db"
    )


def enabled() -> bool:
    return os.environ.get("DAILY_RECORD_ENABLED", "off").strip().lower() in ("1", "true", "yes", "on")


def _apply_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(_SCHEMA)
    for table, (key, sealed) in _APPEND_ONLY.items():
        exists = f"EXISTS (SELECT 1 FROM {table} WHERE {key})"
        if sealed:
            exists += " OR EXISTS (SELECT 1 FROM days WHERE day = NEW.day)"
        conn.executescript(
            f"CREATE TRIGGER IF NOT EXISTS {table}_keep_first BEFORE INSERT ON {table} "
            f"WHEN {exists} BEGIN SELECT RAISE(IGNORE); END;"
        )
        for verb in ("UPDATE", "DELETE"):
            conn.executescript(
                f"CREATE TRIGGER IF NOT EXISTS {table}_no_{verb.lower()} BEFORE {verb} ON {table} "
                f"BEGIN SELECT RAISE(ABORT, '{table} is append-only'); END;"
            )


def _ready(path: Optional[str]) -> str:
    path = path or db_path()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    ensure_schema(path, _apply_schema)
    return path


def rows(sql: str, args: tuple = (), *, path: Optional[str] = None) -> List[Dict[str, Any]]:
    with db_conn(_ready(path)) as conn:
        cursor = conn.execute(sql, args)
        names = [c[0] for c in cursor.description]
        return [dict(zip(names, values)) for values in cursor.fetchall()]


def _price(row: Dict[str, Any]) -> Optional[float]:
    """The row's price when it is current, else None."""
    if row.get("stale") or row.get("live") is False:
        return None
    if str(row.get("source") or "").lower() in ("registry", "none"):
        return None
    if isinstance(row.get("price"), bool):
        # bool is an int subclass: float(True) would record a price of 1.0.
        return None
    try:
        price = float(row.get("price") or 0)
    except (TypeError, ValueError):
        return None
    return price if math.isfinite(price) and price > 0 else None


def live_universe() -> List[Dict[str, Any]]:
    """Every tradable subnet of a healthy universe snapshot, unpriced ones included."""
    from internal.subnet_universe import get_snapshot
    from internal.subnets.tradable import tradable_subnets

    snap = get_snapshot()
    if snap.status != "ok" or snap.degraded:
        return []
    return tradable_subnets([dict(r) for r in snap.rows])


def _require_utc(now: datetime) -> None:
    if now.utcoffset() != timedelta(0):
        raise ValueError("now must be timezone-aware UTC")


def _todays_pick(day: str) -> Tuple[str, Optional[int]]:
    """``(pick_status, netuid)``.

    ``picked``, ``no_pick`` (a finished decision to pick nothing), ``unknown``
    (no decision), or ``unreadable`` (a ledger fault, never stored: it seals as
    ``unknown`` only from PICK_FINAL_TICK).
    """
    try:
        from internal.council.daily_pick_engine import LedgerUnreadable, pick_for_day

        row, netuid = pick_for_day(day, strict_ledger=True)
        if not isinstance(row, dict) or row.get("scheduler_hold") or row.get("hold_kind") == "data":
            return "unknown", None
        if row.get("retracted"):
            # A retraction is not a finished decision to pick nothing, and a sealed day cannot be refilled.
            return "unknown", None
        if not isinstance(row.get("pick"), dict):
            return "no_pick", None
        return ("unknown", None) if netuid is None else ("picked", netuid)
    except sqlite3.ProgrammingError:
        # DatabaseError covers ProgrammingError, so a bug must be let through before the fault clause.
        raise
    except (LedgerUnreadable, OSError, sqlite3.DatabaseError) as exc:
        # A ledger fault is retried until PICK_FINAL_TICK. Any other error is a bug: it propagates, so
        # the tick fails loudly and the day is not sealed as unknown by mistake.
        logger.warning("daily record: today's pick unreadable: %s", exc)
        return "unreadable", None


def save_day(
    subnets: List[Dict[str, Any]],
    *,
    now: datetime,
    pick_status: str,
    pick_netuid: Optional[int] = None,
    path: Optional[str] = None,
) -> bool:
    """Freeze ``now``'s day. False when the rows are not clean or the day already exists."""
    if pick_status not in PICK_STATUSES:
        raise ValueError(f"pick_status must be one of {PICK_STATUSES}, got {pick_status!r}")
    if (pick_status == "picked") != (pick_netuid is not None):
        raise ValueError("pick_netuid must be set exactly when pick_status is picked")
    # bool is an int subclass, so True would otherwise be stored as netuid 1. Refused first, so
    # a bool is named as a bool, not reported as a repeat of netuid 1.
    if any(isinstance(r.get("netuid"), bool) for r in subnets):
        raise ValueError("subnet netuids must not be booleans")
    netuids = [int(r["netuid"]) for r in subnets if r.get("netuid") is not None]
    if len(set(netuids)) != len(netuids):
        raise ValueError("subnets must not repeat a netuid")
    if pick_netuid is not None and (isinstance(pick_netuid, bool) or not isinstance(pick_netuid, int) or pick_netuid <= 0):
        raise ValueError(f"pick_netuid must be a positive int, got {pick_netuid!r}")
    _require_utc(now)
    priced = [(r, _price(r)) for r in subnets if r.get("netuid") is not None]
    priced_count = sum(1 for _, price in priced if price is not None)
    if not priced or priced_count < MIN_PRICED_SHARE * len(priced):
        logger.warning("daily record: %d of %d subnets priced, not clean", priced_count, len(priced))
        return False
    day = now.date().isoformat()
    records = []
    for row, price in priced:
        source = None if price is None else str(row.get("price_source") or row.get("source") or "unknown")
        records.append(
            (day, int(row["netuid"]), row.get("name"), price, source, row.get("registered_at"), GRADER_VERSION)
        )
    day_source = ",".join(sorted({r[4] for r in records if r[4]}))
    if pick_netuid is not None and pick_netuid not in {r[1] for r in records}:
        raise ValueError(f"pick_netuid {pick_netuid} is not one of the day's subnets")
    with write_conn(_ready(path)) as conn:
        conn.executemany("INSERT INTO subnets VALUES (?,?,?,?,?,?,?)", records)
        sealed = conn.execute(
            "INSERT INTO days VALUES (?,?,?,?,?,?,?,?)",
            (
                day, now.isoformat(), GRADER_VERSION, day_source, len(records), priced_count,
                pick_netuid, pick_status,
            ),
        )
        return sealed.rowcount == 1


def _grade(start: Dict[str, Any], end: Optional[Dict[str, Any]]) -> tuple:
    """(status, move_pct) for one subnet. Only "ok" carries a move. A subnet absent from the
    end-day snapshot is "missing_at_end": one snapshot can drop a live subnet, so absence is not
    proof of a delisting. It is never retried and carries no move."""
    if end is None:
        return "missing_at_end", None
    if start["registered_at"] is None or end["registered_at"] is None:
        return "unknown_registration", None
    if start["registered_at"] != end["registered_at"]:
        return "reregistered", None
    if start["price"] is None or end["price"] is None:
        return "unpriced", None
    if start["price_source"] != end["price_source"]:
        return "source_mismatch", None
    if is_price_unit_mismatch(start["price"], end["price"]):
        return "unit_mismatch", None
    return "ok", compute_actual_pct(start["price"], end["price"])


def _ungraded_pairs(path: Optional[str]) -> Iterator[tuple]:
    saved = {r["day"] for r in rows("SELECT day FROM days", path=path)}
    graded = {r["day"] for r in rows("SELECT DISTINCT day FROM grades", path=path)}
    for day in sorted(saved - graded):
        next_day = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
        if next_day in saved:
            yield day, next_day


def grade_due(*, now: datetime, path: Optional[str] = None) -> int:
    """Grade each saved day whose next day is saved. A gap leaves a day ungraded."""
    graded = 0
    for day, next_day in list(_ungraded_pairs(path)):
        sql = "SELECT * FROM subnets WHERE day = ?"
        starts = rows(sql, (day,), path=path)
        ends = {r["netuid"]: r for r in rows(sql, (next_day,), path=path)}
        results = [(s, ends.get(s["netuid"]), *_grade(s, ends.get(s["netuid"]))) for s in starts]
        moves = [move for *_, move in results if move is not None]
        median = round(statistics.median(moves), 4) if moves else None
        records = [
            (
                day, start["netuid"], status, start["price"], end["price"] if end else None,
                move, median, None if move is None else round(move - median, 4),
                start["price_source"], end["price_source"] if end else None,
                GRADER_VERSION, now.isoformat(),
            )
            for start, end, status, move in results
        ]
        with write_conn(_ready(path)) as conn:
            conn.executemany("INSERT INTO grades VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", records)
        graded += 1
    return graded


def first_clean_day(*, path: Optional[str] = None) -> Optional[str]:
    """The earliest sealed day. This branch has no judge pass, so it is not the exam start: the
    scorecard branch narrows it to days whose judge pass ran clean. None: nothing saved yet."""
    return rows("SELECT MIN(day) AS day FROM days", path=path)[0]["day"]


def run_once(*, now: Optional[datetime] = None, path: Optional[str] = None) -> Dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    _require_utc(now)
    day = now.date().isoformat()
    saved = False
    if CAPTURE_FROM <= now.time() < CAPTURE_UNTIL and not rows(
        "SELECT 1 FROM days WHERE day = ?", (day,), path=path
    ):
        pick_status, pick_netuid = _todays_pick(day)
        # Every status waits: a pick can still be retracted or replaced until the wait ends.
        # A fault says nothing about the pick, so it waits for the final tick.
        if now.time() >= (PICK_FINAL_TICK if pick_status == "unreadable" else PICK_WAIT_UNTIL):
            if pick_status == "unreadable":
                pick_status = "unknown"
            subnets = live_universe()
            if not subnets:
                logger.warning("daily record: the universe is empty or degraded, nothing saved this tick")
                return {"saved": False, "graded": grade_due(now=now, path=path)}
            if pick_status == "picked" and pick_netuid not in {
                int(r["netuid"]) for r in subnets if r.get("netuid") is not None
            }:
                # One tick's universe can be partial. A pick missing from it waits until the last
                # ticks; after them it cannot be graded, so the day seals without it.
                if now.time() < PICK_FINAL_TICK:
                    return {"saved": False, "graded": grade_due(now=now, path=path)}
                logger.warning("daily record: pick %s is not in today's universe, sealing as unknown", pick_netuid)
                pick_status, pick_netuid = "unknown", None
            saved = save_day(subnets, now=now, pick_netuid=pick_netuid, pick_status=pick_status, path=path)
    return {"saved": saved, "graded": grade_due(now=now, path=path)}
