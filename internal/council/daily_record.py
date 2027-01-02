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
import threading
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Dict, Iterable, Iterator, List, NamedTuple, Optional, Tuple

from fetchers._sqlite import db_conn, ensure_schema, write_conn
from internal.council.grading import compute_actual_pct, direction_correct, is_price_unit_mismatch

logger = logging.getLogger(__name__)

# Bump when the capture or grade rule changes. Old rows keep the version that made them.
GRADER_VERSION = "price-v1"
JUDGE_GRADER_VERSION = "judge-v1"
# Captures happen only in this UTC window, so consecutive days sit about 24h apart.
# The day is captured at this fixed UTC anchor (19:45 Mountain, MST, no DST). Each row
# records its offset from it, so capture times stay comparable across days.
CAPTURE_ANCHOR = time(2, 45)
# The window runs from the anchor to here, so a tick skipped for a busy heavy slot is retried
# (the scheduler ticks every TICK_SECONDS). A day is sealed once, with whatever pick is known.
CAPTURE_UNTIL = time(4, 0)
# Every day waits (no judge pass either) until this time: a pick can be retracted or replaced
# until then. A ledger fault is retried longer, until PICK_FINAL_TICK. From here to CAPTURE_UNTIL is 30 minutes, and ticks are TICK_SECONDS (15 min)
# apart, so at least two ticks fall in it: one a busy heavy slot refuses still leaves another.
PICK_WAIT_UNTIL = time(3, 30)
# A pick missing from the universe seals as unknown only at the final tick of the window. The first
# tick at or after it falls in the last 15 minutes before CAPTURE_UNTIL, so a partial snapshot on an
# earlier tick can recover.
PICK_FINAL_TICK = time(3, 45)
MIN_PRICED_SHARE = 0.9
PICK_STATUSES = ("picked", "no_pick", "unknown")
TICK_SECONDS = 900

def _judge_calls_seconds_from_env() -> float:
    try:
        seconds = float(os.environ.get("JUDGE_CALLS_STUCK_SECONDS", "600"))
    except ValueError:
        seconds = 0.0
    if not seconds > 0:  # also catches nan
        logger.warning("JUDGE_CALLS_STUCK_SECONDS is not a positive number; using 600")
        return 600.0
    return min(seconds, 3600.0)


# How long a capture waits for the judges before it saves prices only.
JUDGE_CALLS_STUCK_SECONDS = _judge_calls_seconds_from_env()

_SCHEMA = """
CREATE TABLE IF NOT EXISTS days (
    day TEXT PRIMARY KEY, captured_at TEXT NOT NULL, grader_version TEXT NOT NULL,
    price_source TEXT NOT NULL, subnet_count INTEGER NOT NULL, priced_count INTEGER NOT NULL,
    pick_netuid INTEGER, pick_status TEXT NOT NULL,
    judge_pass_status TEXT NOT NULL DEFAULT 'not_run', judge_priced INTEGER, judge_failed INTEGER,
    anchor_offset_seconds INTEGER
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
CREATE TABLE IF NOT EXISTS judge_calls (
    day TEXT NOT NULL, netuid INTEGER NOT NULL, judge TEXT NOT NULL, score REAL NOT NULL,
    threshold REAL NOT NULL, passed INTEGER NOT NULL, direction TEXT NOT NULL,
    grader_version TEXT NOT NULL, PRIMARY KEY (day, netuid, judge)
);
CREATE TABLE IF NOT EXISTS judge_grades (
    day TEXT NOT NULL, netuid INTEGER NOT NULL, judge TEXT NOT NULL,
    status TEXT NOT NULL, hit INTEGER, -- "skipped" (no move to grade) carries no hit
    grader_version TEXT NOT NULL, graded_at TEXT NOT NULL, PRIMARY KEY (day, netuid, judge)
);
"""
# table -> (key match for an existing row, whether the days row seals the day against new rows)
_APPEND_ONLY = {
    "days": ("day = NEW.day", False),
    "subnets": ("day = NEW.day AND netuid = NEW.netuid", True),
    "grades": ("day = NEW.day AND netuid = NEW.netuid", False),
    "judge_calls": ("day = NEW.day AND netuid = NEW.netuid AND judge = NEW.judge", True),
    "judge_grades": ("day = NEW.day AND netuid = NEW.netuid AND judge = NEW.judge", False),
}


class JudgeCall(NamedTuple):
    """One judge's frozen verdict on one subnet."""

    netuid: int
    judge: str
    score: float
    threshold: float
    passed: int
    direction: str


def db_path() -> str:
    return os.environ.get("DAILY_RECORD_DB_PATH") or os.path.join(
        os.environ.get("DATA_DIR", "data"), "daily_record.db"
    )


def enabled() -> bool:
    return os.environ.get("DAILY_RECORD_ENABLED", "off").strip().lower() in ("1", "true", "yes", "on")


# Columns added after a record could already exist. CREATE TABLE IF NOT EXISTS does not add
# them, so each is added here when missing.
# An upgraded row gets no default: a day captured before the column existed has an unknown
# judge status (NULL), not a known "not_run".
_DAYS_ADDED_COLUMNS = (
    ("judge_pass_status", "TEXT"),
    ("judge_priced", "INTEGER"),
    ("judge_failed", "INTEGER"),
    ("anchor_offset_seconds", "INTEGER"),
)


def _apply_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(_SCHEMA)
    present = {row[1] for row in conn.execute("PRAGMA table_info(days)")}
    for name, decl in _DAYS_ADDED_COLUMNS:
        if name not in present:
            conn.execute(f"ALTER TABLE days ADD COLUMN {name} {decl}")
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


def current_price(row: Dict[str, Any]) -> Optional[float]:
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


def _listed(subnets: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The rows a day freezes, and the one set the clean check counts."""
    return [r for r in subnets if r.get("netuid") is not None]


def _clean(listed: List[Dict[str, Any]]) -> bool:
    priced = sum(1 for r in listed if current_price(r) is not None)
    return bool(listed) and priced >= MIN_PRICED_SHARE * len(listed)


def save_day(
    subnets: List[Dict[str, Any]],
    *,
    now: datetime,
    pick_status: str,
    pick_netuid: Optional[int] = None,
    judge_calls: Iterable[JudgeCall] = (),
    judge_status: str = "not_run",
    judge_priced: Optional[int] = None,
    judge_failed: Optional[int] = None,
    path: Optional[str] = None,
) -> bool:
    """Freeze ``now``'s day. False when the rows are not clean or the day already exists."""
    if judge_status not in JUDGE_PASS_STATUSES:
        raise ValueError(f"judge_status must be one of {JUDGE_PASS_STATUSES}, got {judge_status!r}")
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
    listed = _listed(subnets)
    priced = [(r, current_price(r)) for r in listed]
    priced_count = sum(1 for _, price in priced if price is not None)
    if not _clean(listed):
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
    # SQLite stores NaN as NULL, which the table refuses, and that would roll back the prices too.
    calls = [
        {**call._asdict(), "day": day, "grader_version": JUDGE_GRADER_VERSION}
        for call in judge_calls
    ]
    finite = [c for c in calls if math.isfinite(c["score"])]
    if len(finite) < len(calls):
        logger.warning("daily record: skipped %d judge calls with a non-finite score", len(calls) - len(finite))
        # A dropped call is a gap in the pass, so the day is not recorded as a clean pass.
        if judge_status == "ok":
            judge_status = "partial"
    if pick_netuid is not None and pick_netuid not in {r[1] for r in records}:
        raise ValueError(f"pick_netuid {pick_netuid} is not one of the day's subnets")
    with write_conn(_ready(path)) as conn:
        conn.executemany("INSERT INTO subnets VALUES (?,?,?,?,?,?,?)", records)
        conn.executemany(
            "INSERT INTO judge_calls (day, netuid, judge, score, threshold, passed, direction, grader_version) "
            "VALUES (:day, :netuid, :judge, :score, :threshold, :passed, :direction, :grader_version)",
            finite,
        )
        sealed = conn.execute(
            "INSERT INTO days (day, captured_at, grader_version, price_source, subnet_count,"
            " priced_count, pick_netuid, pick_status, judge_pass_status, judge_priced, judge_failed,"
            " anchor_offset_seconds) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                day, now.isoformat(), GRADER_VERSION, day_source, len(records), priced_count,
                pick_netuid, pick_status, judge_status, judge_priced, judge_failed,
                int((now - _anchor_at(now)).total_seconds()),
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


def _judge_grade(call: Dict[str, Any], move: Optional[float]) -> Tuple[str, Optional[int]]:
    if move is None:
        return "skipped", None
    return "graded", int(direction_correct(call, move) == bool(call["passed"]))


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
        moved = {r[1]: r[5] for r in records if r[5] is not None}
        verdicts = [
            (day, call["netuid"], call["judge"], *_judge_grade(call, moved.get(call["netuid"])),
             JUDGE_GRADER_VERSION, now.isoformat())
            for call in rows("SELECT * FROM judge_calls WHERE day = ?", (day,), path=path)
        ]
        with write_conn(_ready(path)) as conn:
            conn.executemany("INSERT INTO grades VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", records)
            conn.executemany("INSERT INTO judge_grades VALUES (?,?,?,?,?,?,?)", verdicts)
        graded += 1
    return graded


def first_clean_day(*, path: Optional[str] = None) -> Optional[str]:
    """The earliest day whose judge pass ran clean (status "ok"): the scorecard's first day with
    every judge's call. A day sealed without that pass (not_run, error, timeout, partial) is not
    clean, so it never starts the exam. None: no clean day yet."""
    return rows(
        "SELECT MIN(day) AS day FROM days WHERE judge_pass_status = 'ok'", path=path
    )[0]["day"]


# Outcome of the day's judge pass, stored on the day row in the same transaction.
# "partial": the pass ran but some subnets had no call. Its calls are not recovered once sealed.
JUDGE_PASS_STATUSES = (
    "ok", "partial", "error", "timeout", "skipped_previous_running", "not_run",
)
_JUDGE_PASS_LOCK = threading.Lock()
_JUDGE_PASS_THREAD: Optional[threading.Thread] = None
# In-process only: the last judge pass's outcome. Not stored in the DB (schema change deferred).
_JUDGE_PASS_STATE: Dict[str, Any] = {
    "status": "none", "at": None, "priced": None, "failed": None, "consecutive_skipped": 0,
}


def judge_pass_state() -> Dict[str, Any]:
    with _JUDGE_PASS_LOCK:
        return dict(_JUDGE_PASS_STATE)


def _judge_calls_bounded(subnets: List[Dict[str, Any]]) -> List[JudgeCall]:
    """The judges' calls, or none when they raise, outlast JUDGE_CALLS_STUCK_SECONDS,
    or a previous pass is still running. The status lands in judge_pass_state()."""
    global _JUDGE_PASS_THREAD
    from internal.judges.scorecard import judge_calls

    outcome: Dict[str, Any] = {}  # one key, written once: the worker's (calls, error, stats)
    stats: Dict[str, Any] = {}

    def _score() -> None:
        try:
            calls = judge_calls(subnets, stats=stats)
            outcome["result"] = (calls, False)
        except Exception:
            logger.exception("daily record: judge calls failed, saving prices only")
            outcome["result"] = ([], True)

    with _JUDGE_PASS_LOCK:
        previous = _JUDGE_PASS_THREAD
        if previous is not None and previous.is_alive():
            _JUDGE_PASS_STATE.update(
                status="skipped_previous_running",
                at=_now_iso(),
                priced=None,
                failed=None,
                consecutive_skipped=_JUDGE_PASS_STATE["consecutive_skipped"] + 1,
            )
            logger.warning("daily record: previous judge pass still running, skipping this one")
            return []
        # A thread cannot be killed: a hung pass lives on, and its result is dropped.
        worker = threading.Thread(target=_score, daemon=True, name="daily-record-judges")
        _JUDGE_PASS_THREAD = worker
        _JUDGE_PASS_STATE["consecutive_skipped"] = 0
        try:
            worker.start()
        except Exception:
            # The judges never ran: the day saves its prices without them, and the pass says why.
            logger.exception("daily record: judge thread could not start, saving prices only")
            _JUDGE_PASS_THREAD = None
            _JUDGE_PASS_STATE.update(status="error", at=_now_iso(), priced=None, failed=None)
            return []
    worker.join(JUDGE_CALLS_STUCK_SECONDS)
    # Read the outcome once, so the decision and the returned calls cannot disagree.
    finished = outcome.get("result")
    with _JUDGE_PASS_LOCK:
        if finished is None:
            _JUDGE_PASS_STATE.update(status="timeout", at=_now_iso(), priced=None, failed=None)
        else:
            calls, errored = finished
            failed = stats.get("failed") or 0
            # Every subnet failing leaves no calls at all: that is an error, not a partial day.
            status = "error" if errored or (failed and not calls) else ("partial" if failed else "ok")
            _JUDGE_PASS_STATE.update(
                status=status,
                at=_now_iso(),
                priced=stats.get("priced"),
                failed=stats.get("failed"),
            )
    if finished is None:
        logger.warning(
            "daily record: judge calls gave no result within %.0fs, saving prices only",
            JUDGE_CALLS_STUCK_SECONDS,
        )
        return []
    return finished[0]


def _record_no_judge_pass() -> None:
    with _JUDGE_PASS_LOCK:
        _JUDGE_PASS_STATE.update(status="not_run", at=_now_iso(), priced=None, failed=None)


def _anchor_at(now: datetime) -> datetime:
    return datetime.combine(now.date(), CAPTURE_ANCHOR, tzinfo=timezone.utc)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _capture(now: datetime, pick: Tuple[str, Optional[int]], path: Optional[str]) -> Tuple[bool, bool]:
    """Save today with the judges' calls. Returns (saved, judged): judged is True when this tick
    reached the judge pass or recorded a skipped one. Skips this tick while another heavy job runs."""
    from internal.heavy_job_gate import heavy_job_slot

    # A fault says nothing about the pick, so it waits for the final tick.
    if pick[0] == "unreadable" and now.time() < PICK_FINAL_TICK:
        return False, False
    with heavy_job_slot("daily_record") as acquired:
        if not acquired:
            with _JUDGE_PASS_LOCK:
                _JUDGE_PASS_STATE.update(status="skipped_heavy_slot", at=_now_iso(), priced=None, failed=None)
            return False, True
        subnets = _listed(live_universe())
    if not subnets:
        logger.warning("daily record: the universe is empty or degraded, nothing saved this tick")
        return False, False
    pick_status, pick_netuid = pick
    if pick_status == "unreadable":
        pick_status = "unknown"
    if pick_status == "picked" and pick_netuid not in {
        int(s["netuid"]) for s in subnets if s.get("netuid") is not None
    }:
        # One tick's universe can be partial or momentarily filtered. Until PICK_FINAL_TICK, the
        # pick waits; after them, a pick still outside it cannot be graded, so seal without it.
        if now.time() < PICK_FINAL_TICK:
            return False, False
        logger.warning("daily record: pick %s is not in today's universe, sealing as unknown", pick_netuid)
        pick_status, pick_netuid = "unknown", None
    # Judged outside the slot, so a hung judge cannot refuse the pick or other heavy jobs.
    # Scoring is wasted work on a snapshot that save_day will refuse.
    if _clean(subnets):
        calls = _judge_calls_bounded(subnets)
    else:
        calls = []
        _record_no_judge_pass()
    state = judge_pass_state()
    saved = save_day(
        subnets, now=now, pick_status=pick_status, pick_netuid=pick_netuid, judge_calls=calls,
        judge_status=state["status"], judge_priced=state["priced"], judge_failed=state["failed"],
        path=path,
    )
    return saved, True


def run_once(*, now: Optional[datetime] = None, path: Optional[str] = None) -> Dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    _require_utc(now)
    day = now.date().isoformat()
    saved = judged = False
    if CAPTURE_ANCHOR <= now.time() < CAPTURE_UNTIL and not rows(
        "SELECT 1 FROM days WHERE day = ?", (day,), path=path
    ):
        pick = _todays_pick(day)
        # Every status waits (no judge pass either): a pick can be retracted or replaced until then.
        if now.time() >= PICK_WAIT_UNTIL:
            saved, judged = _capture(now, pick, path)
            if not judged:
                # A deferred capture ran no judge pass, so the state must not repeat an older one.
                _record_no_judge_pass()
    result: Dict[str, Any] = {"saved": saved, "graded": grade_due(now=now, path=path)}
    if judged:
        # Reported on the tick, so a skipped pass (or a timed-out one) is visible there too.
        result["judge_pass"] = judge_pass_state()["status"]
    return result
