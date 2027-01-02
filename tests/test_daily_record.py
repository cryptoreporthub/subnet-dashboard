"""Clean daily price record: frozen snapshot, append-only rows, one grade per key."""

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from internal.council import daily_pick_engine
from internal.council import daily_record as rec
from internal.council import pick_scheduler
from internal.subnet_universe import UniverseSnapshot

DAY1 = datetime(2027, 1, 2, 0, 45, tzinfo=timezone.utc)
DAY2 = datetime(2027, 1, 3, 0, 45, tzinfo=timezone.utc)
DAY3 = datetime(2027, 1, 4, 0, 45, tzinfo=timezone.utc)


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = str(tmp_path / "daily_record.db")
    monkeypatch.setenv("DAILY_RECORD_DB_PATH", path)
    return path


def subnet(netuid, price, **extra):
    return {"netuid": netuid, "name": f"sn{netuid}", "price": price,
            "source": "taomarketcap", "registered_at": 100, **extra}


PICKED = {"action": "LONG", "pick": {"netuid": 7}}


def todays_row(monkeypatch, row):
    """The day's pick as the engine would serve it; ``row`` may raise."""
    monkeypatch.setattr(daily_pick_engine, "_load", lambda *_a: [])
    monkeypatch.setattr(daily_pick_engine, "resolve_today_pick_row",
                        lambda *_a, **_k: row() if callable(row) else row)


def sealed_pick():
    return rec.rows("SELECT pick_netuid, pick_status FROM days")


def universe(*prices, **extra):
    return [subnet(n, p, **extra) for n, p in enumerate(prices, start=1)]


def test_first_snapshot_of_a_day_is_frozen_with_version_and_source(db):
    first = universe(1.0, 2.0)
    first[1]["price_source"] = "blockmachine"
    assert rec.save_day(first, now=DAY1, pick_status="picked", pick_netuid=2) is True
    assert rec.save_day(universe(9.0, 9.0, 9.0), now=DAY1, pick_status="picked", pick_netuid=1) is False

    assert rec.rows("SELECT netuid, price, price_source, grader_version FROM subnets ORDER BY netuid") == [
        {"netuid": 1, "price": 1.0, "price_source": "taomarketcap", "grader_version": rec.GRADER_VERSION},
        {"netuid": 2, "price": 2.0, "price_source": "blockmachine", "grader_version": rec.GRADER_VERSION},
    ]
    day = rec.rows("SELECT price_source, subnet_count, pick_netuid, grader_version FROM days")
    assert day == [{"price_source": "blockmachine,taomarketcap", "subnet_count": 2,
                    "pick_netuid": 2, "grader_version": rec.GRADER_VERSION}]


def test_no_writer_can_change_a_saved_row(db):
    rec.save_day(universe(1.0), now=DAY1, pick_status="no_pick")
    rec.save_day(universe(1.1), now=DAY2, pick_status="no_pick")
    rec.grade_due(now=DAY2)
    import sqlite3

    conn = sqlite3.connect(db)
    for table, column in (("days", "price_source"), ("subnets", "name"), ("grades", "status")):
        before = conn.execute(f"SELECT * FROM {table}").fetchall()
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute(f"UPDATE {table} SET {column} = 'x'")
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute(f"DELETE FROM {table}")
        placeholders = ",".join("?" * len(before[0]))
        changed = list(before[0])
        changed[2] = "x"
        conn.execute(f"INSERT OR REPLACE INTO {table} VALUES ({placeholders})", changed)
        assert conn.execute(f"SELECT * FROM {table}").fetchall() == before
    conn.close()


def test_grade_is_written_once_against_the_median(db):
    rec.save_day(universe(1.0, 2.0, 4.0), now=DAY1, pick_status="no_pick")
    assert rec.grade_due(now=DAY1) == 0
    rec.save_day(universe(1.1, 2.0, 3.6), now=DAY2, pick_status="no_pick")
    assert rec.grade_due(now=DAY2) == 1
    first = rec.rows("SELECT * FROM grades ORDER BY netuid")
    assert [(g["move_pct"], g["median_pct"], g["excess_pct"]) for g in first] == [
        (10.0, 0.0, 10.0), (0.0, 0.0, 0.0), (-10.0, 0.0, -10.0)]
    assert {g["grader_version"] for g in first} == {rec.GRADER_VERSION}
    assert {g["start_source"] for g in first} == {"taomarketcap"}

    rec.save_day(universe(5.0, 5.0, 5.0), now=DAY3, pick_status="no_pick")
    assert rec.grade_due(now=DAY3) == 1
    assert rec.rows("SELECT * FROM grades WHERE day = '2027-01-02' ORDER BY netuid") == first


def test_unpriced_delisted_reregistered_and_unit_mismatch_carry_no_move(db):
    start = universe(*[1.0] * 20)
    start[1]["registered_at"] = 100
    end = universe(*[1.0] * 20)
    end[0]["stale"] = True
    end[1]["registered_at"] = 200
    end[2]["price"] = 500.0
    del end[3]
    assert rec.save_day(start, now=DAY1, pick_status="no_pick") and rec.save_day(end, now=DAY2, pick_status="no_pick")
    rec.grade_due(now=DAY2)
    got = {g["netuid"]: (g["status"], g["move_pct"]) for g in rec.rows("SELECT * FROM grades")}
    assert [got[n] for n in (1, 2, 3, 4, 5)] == [
        ("unpriced", None), ("reregistered", None), ("unit_mismatch", None),
        ("missing_at_end", None), ("ok", 0.0)]


def test_a_missed_day_stays_ungraded(db):
    rec.save_day(universe(1.0), now=DAY1, pick_status="no_pick")
    rec.save_day(universe(2.0), now=DAY3, pick_status="no_pick")
    assert rec.grade_due(now=DAY3) == 0
    assert rec.rows("SELECT * FROM grades") == []


@pytest.mark.parametrize("rows", [
    [],
    universe(1.0, 2.0, source="registry"),
    universe(1.0, 2.0, stale=True),
    [subnet(1, 1.0), subnet(2, None)],
])
def test_unclean_prices_save_nothing_and_start_no_exam(db, rows):
    assert rec.save_day(rows, now=DAY1, pick_status="no_pick") is False
    assert rec.first_clean_day() is None
    assert rec.rows("SELECT * FROM subnets") == []


def test_a_day_cannot_be_sealed_without_saying_what_the_pick_was(db):
    with pytest.raises(TypeError, match="pick_status"):
        rec.save_day(universe(1.0), now=DAY1)
    assert rec.first_clean_day() is None


@pytest.mark.parametrize("status, netuid", [("picked", None), ("no_pick", 7), ("unknown", 7)])
def test_a_pick_netuid_must_agree_with_pick_status(db, status, netuid):
    with pytest.raises(ValueError, match="pick_netuid"):
        rec.save_day(universe(1.0), now=DAY1, pick_status=status, pick_netuid=netuid)
    assert rec.rows("SELECT * FROM subnets") == []


def test_an_unreadable_ledger_never_seals_the_daily_picks_mirror_as_a_pick(db, monkeypatch):
    # The mirror still shows a pick for today, but the ledger that could retract it is unreadable.
    def ledger_busy(*_a, **_k):
        raise OSError("ledger busy")

    mirror = {"date": "2027-01-02", "action": "LONG", "pick": {"netuid": 7}}
    monkeypatch.setattr(rec, "live_universe", lambda: universe(1.0))
    monkeypatch.setattr(daily_pick_engine, "_load", lambda *_a: [mirror])
    monkeypatch.setattr("internal.council_ledger.paths.council_ledger_enabled", lambda: True)
    monkeypatch.setattr("internal.council_ledger.store.CouncilLedgerReader", ledger_busy)
    assert rec.run_once(now=DAY1.replace(hour=2, minute=15))["saved"] is False
    assert sealed_pick() == []


@pytest.mark.parametrize("bad", ["", " ", "bogus", "Picked", "NO_PICK", "Unknown", 123, None, ["picked"]])
def test_only_the_three_pick_states_can_seal_a_day(db, bad):
    with pytest.raises(ValueError, match="pick_status"):
        rec.save_day(universe(1.0), now=DAY1, pick_status=bad)
    assert sealed_pick() == []
    assert rec.rows("SELECT * FROM subnets") == []


def test_exam_start_is_the_first_clean_day(db):
    rec.save_day(universe(1.0), now=DAY2, pick_status="no_pick", judge_status="ok", judge_priced=1, judge_failed=0)
    assert rec.first_clean_day() == "2027-01-03"


def test_a_day_without_a_clean_judge_pass_does_not_start_the_exam(db):
    rec.save_day(universe(1.0), now=DAY1, pick_status="unknown", judge_status="not_run")
    assert rec.first_clean_day() is None
    rec.save_day(universe(1.0), now=DAY2, pick_status="no_pick", judge_status="ok", judge_priced=1, judge_failed=0)
    assert rec.first_clean_day() == "2027-01-03"


def test_run_once_reads_the_universe_only_inside_the_window(db, monkeypatch):
    status = {"value": "degraded"}
    todays_row(monkeypatch, PICKED)
    monkeypatch.setattr(
        "internal.subnet_universe.get_snapshot",
        lambda: UniverseSnapshot(netuids=tuple(range(1, 8)), resolved_at=None, rows=tuple(universe(*[1.0] * 7)),
                                 status=status["value"],
                                 degraded=status["value"] != "ok"),
    )
    assert rec.run_once(now=DAY1.replace(hour=3, minute=30))["saved"] is False
    status["value"] = "ok"
    assert rec.run_once(now=DAY1.replace(hour=12))["saved"] is False
    assert rec.run_once(now=DAY1.replace(hour=3, minute=45))["saved"] is True


def test_an_undecided_day_waits_past_the_anchor_then_seals_as_unknown(db, monkeypatch):
    # The anchor (02:45 UTC) is the first capture tick. An undecided day waits until PICK_WAIT_UNTIL.
    monkeypatch.setattr(rec, "live_universe", lambda: universe(1.0))
    todays_row(monkeypatch, None)
    assert rec.run_once(now=DAY1.replace(hour=2, minute=15))["saved"] is False
    assert rec.run_once(now=DAY1.replace(hour=2, minute=45))["saved"] is False
    assert rec.run_once(now=DAY1.replace(hour=3, minute=30))["saved"] is True
    assert sealed_pick() == [{"pick_netuid": None, "pick_status": "unknown"}]


def test_a_retracted_pick_does_not_seal_the_day_as_no_pick(db, monkeypatch):
    # A retraction is not a finished decision to pick nothing. It must wait like an unknown.
    monkeypatch.setattr(rec, "live_universe", lambda: universe(1.0))
    todays_row(monkeypatch, {"pick": None, "hold_kind": "model", "retracted": True})
    assert rec.run_once(now=DAY1.replace(hour=2, minute=15))["saved"] is False
    assert sealed_pick() == []


def test_a_non_finite_price_is_not_a_clean_price(db):
    assert rec.save_day(universe(float("inf")), now=DAY1, pick_status="no_pick") is False
    assert rec.rows("SELECT * FROM subnets") == []


def test_a_transient_ledger_read_failure_seals_unknown_never_no_pick(db, monkeypatch):
    # Production path: the ledger read fails inside read_ledger_for_serve, which falls back
    # to daily_picks.json. The day seals as unknown, never as no_pick.
    reads = []

    def ledger_busy(*_a, **_k):
        reads.append(True)
        raise OSError("ledger busy")

    monkeypatch.setattr(rec, "live_universe", lambda: universe(*[1.0] * 7))
    monkeypatch.setattr("internal.council_ledger.paths.council_ledger_enabled", lambda: True)
    monkeypatch.setattr("internal.council_ledger.store.CouncilLedgerReader", ledger_busy)
    assert rec.run_once(now=DAY1.replace(hour=2, minute=45))["saved"] is False
    assert reads, "the test must reach the ledger read, or it proves nothing"
    assert sealed_pick() == []
    # The failure persists to the last tick, then seals as unknown, never as a stale mirror
    # pick or a finished no_pick.
    assert rec.run_once(now=DAY1.replace(hour=3, minute=45))["saved"] is True
    assert sealed_pick() == [{"pick_netuid": None, "pick_status": "unknown"}]


@pytest.mark.parametrize("row,status", [
    ({"action": "HOLD", "pick": None, "hold_kind": "model"}, "no_pick"),
    ({"action": "HOLD", "pick": None, "hold_kind": "data"}, "unknown"),
    ({"action": "HOLD", "pick": None, "scheduler_hold": True}, "unknown"),
])
def test_only_a_finished_decision_to_pick_nothing_is_no_pick_at_the_last_tick(db, monkeypatch, row, status):
    monkeypatch.setattr(rec, "live_universe", lambda: universe(1.0))
    todays_row(monkeypatch, row)
    assert rec.run_once(now=DAY1.replace(hour=3, minute=45))["saved"] is True
    assert sealed_pick() == [{"pick_netuid": None, "pick_status": status}]


def test_prices_from_different_feeds_are_not_graded(db):
    end = universe(1.5, 1.1)
    end[0]["price_source"] = "blockmachine"
    rec.save_day(universe(1.0, 1.0), now=DAY1, pick_status="no_pick")
    rec.save_day(end, now=DAY2, pick_status="no_pick")
    rec.grade_due(now=DAY2)
    got = rec.rows("SELECT status, move_pct, median_pct FROM grades ORDER BY netuid")
    assert got == [{"status": "source_mismatch", "move_pct": None, "median_pct": 10.0},
                   {"status": "ok", "move_pct": 10.0, "median_pct": 10.0}]


@pytest.mark.parametrize("missing_side", [0, 1])
def test_a_missing_registration_time_is_not_graded(db, missing_side):
    days = [universe(1.0), universe(1.1)]
    del days[missing_side][0]["registered_at"]
    rec.save_day(days[0], now=DAY1, pick_status="no_pick")
    rec.save_day(days[1], now=DAY2, pick_status="no_pick")
    rec.grade_due(now=DAY2)
    assert rec.rows("SELECT status, move_pct FROM grades") == [
        {"status": "unknown_registration", "move_pct": None}]


@pytest.mark.parametrize("now", [
    DAY1.replace(tzinfo=None),
    DAY1.astimezone(timezone(timedelta(hours=2))),
])
def test_only_utc_times_are_accepted(db, now):
    with pytest.raises(ValueError, match="UTC"):
        rec.save_day(universe(1.0), now=now, pick_status="no_pick")
    with pytest.raises(ValueError, match="UTC"):
        rec.run_once(now=now)
    assert rec.first_clean_day() is None


def test_the_record_does_not_start_while_the_pick_scheduler_is_off(monkeypatch):
    # Without the scheduler there is no pick, so every day would seal as unknown.
    started = []
    monkeypatch.setattr(pick_scheduler, "schedule_interval_seconds",
                        lambda job_id, *a, **k: started.append(job_id))
    monkeypatch.setenv("PICK_SCHEDULER_ENABLED", "off")
    monkeypatch.setenv("DAILY_RECORD_ENABLED", "on")
    assert pick_scheduler.start_pick_schedulers()["reason"] == "disabled"
    assert started == []


def test_job_starts_only_when_switched_on(monkeypatch):
    started = []
    monkeypatch.setattr(pick_scheduler, "schedule_interval_seconds",
                        lambda job_id, *a, **k: started.append(job_id))
    monkeypatch.delenv("DAILY_RECORD_ENABLED", raising=False)
    pick_scheduler._start_daily_record()
    assert started == []
    monkeypatch.setenv("DAILY_RECORD_ENABLED", "on")
    monkeypatch.setenv("PICK_SCHEDULER_ENABLED", "off")
    pick_scheduler._start_daily_record()
    assert started == []
    monkeypatch.setenv("PICK_SCHEDULER_ENABLED", "on")
    pick_scheduler._start_daily_record()
    assert started == ["daily-record"]


def test_a_bool_netuid_is_refused_before_any_write(db):
    with pytest.raises(ValueError):
        rec.save_day(universe(1.0), now=DAY1, pick_status="picked", pick_netuid=True)
    with pytest.raises(ValueError):
        rec.save_day([{**subnet(1, 1.0), "netuid": True}], now=DAY1, pick_status="no_pick")
    assert rec.rows("SELECT * FROM subnets") == []
    assert rec.rows("SELECT * FROM days") == []


def test_a_json_boolean_pick_from_the_mirror_is_not_a_netuid(monkeypatch):
    from internal.council import daily_pick_engine

    assert daily_pick_engine._served_pick_netuid({"netuid": True}) is None
    assert daily_pick_engine._served_pick_netuid({"subnet": {"netuid": False}}) is None
    assert daily_pick_engine._served_pick_netuid({"netuid": 7}) == 7


def test_a_non_finite_netuid_is_not_a_netuid():
    from internal.council import daily_pick_engine
    from internal.subnets.tradable import subnet_netuid

    assert subnet_netuid({"netuid": float("inf")}) is None
    assert subnet_netuid({"netuid": float("nan")}) is None
    assert subnet_netuid({"netuid": 7.0}) == 7
    assert daily_pick_engine._served_pick_netuid({"netuid": float("inf")}) is None
    assert daily_pick_engine._served_pick_netuid({"subnet": {"netuid": float("inf")}}) is None


def test_an_unknown_pick_waits_for_the_last_tick_of_the_window(db, monkeypatch):
    monkeypatch.setattr(rec, "live_universe", lambda: universe(1.0, 2.0))
    todays_row(monkeypatch, None)
    assert rec.run_once(now=DAY1.replace(hour=2, minute=45))["saved"] is False
    assert rec.run_once(now=DAY1.replace(hour=3, minute=15))["saved"] is False
    assert rec.run_once(now=DAY1.replace(hour=3, minute=30))["saved"] is True
    assert sealed_pick() == [{"pick_netuid": None, "pick_status": "unknown"}]


def test_an_unknown_pick_still_seals_when_the_heavy_slot_is_busy_at_the_first_tick_after_the_wait(
    db, monkeypatch
):
    import contextlib

    import internal.heavy_job_gate as gate

    monkeypatch.setattr(rec, "live_universe", lambda: universe(1.0, 2.0))
    todays_row(monkeypatch, None)
    busy = iter([False, True])

    @contextlib.contextmanager
    def slot(name):
        yield next(busy)

    monkeypatch.setattr(gate, "heavy_job_slot", slot)
    assert rec.run_once(now=DAY1.replace(hour=3, minute=30))["saved"] is False
    assert rec.run_once(now=DAY1.replace(hour=3, minute=45))["saved"] is True
    assert sealed_pick() == [{"pick_netuid": None, "pick_status": "unknown"}]


def test_a_picked_netuid_must_be_one_of_the_saved_subnets(db):
    with pytest.raises(ValueError):
        rec.save_day(universe(1.0, 2.0), now=DAY1, pick_status="picked", pick_netuid=9)
    assert rec.rows("SELECT * FROM days") == []


def test_a_duplicate_netuid_is_refused_before_any_write(db):
    with pytest.raises(ValueError):
        rec.save_day([subnet(1, 1.0), subnet(1, 2.0)], now=DAY1, pick_status="no_pick")
    assert rec.rows("SELECT * FROM subnets") == []
    assert rec.rows("SELECT * FROM days") == []


def test_a_bool_netuid_is_not_a_netuid_anywhere(monkeypatch):
    from internal.subnets.tradable import subnet_netuid

    assert subnet_netuid({"netuid": True}) is None
    assert subnet_netuid({"netuid": 7}) == 7


def test_a_pick_outside_todays_universe_seals_the_day_as_unknown(db, monkeypatch):
    monkeypatch.setattr(rec, "live_universe", lambda: universe(1.0, 2.0))
    todays_row(monkeypatch, PICKED)
    assert rec.run_once(now=DAY1.replace(hour=3, minute=45))["saved"] is True
    assert sealed_pick() == [{"pick_netuid": None, "pick_status": "unknown"}]


def test_a_boolean_netuid_inside_a_served_pick_is_refused_in_every_position():
    from internal.council.daily_pick_engine import _served_pick_netuid

    assert _served_pick_netuid({"netuid": 7, "subnet": {"netuid": True}}) is None
    assert _served_pick_netuid({"netuid": True, "subnet": {"netuid": 7}}) is None
    assert _served_pick_netuid({"subnet": {"id": False}, "netuid": 7}) is None
    assert _served_pick_netuid({"netuid": 7}) == 7


def test_a_bool_netuid_is_named_as_a_bool_not_a_repeat(db):
    # int(True) == 1, so a bool beside netuid 1 must be refused as a bool, before the repeat check.
    with pytest.raises(ValueError, match="boolean"):
        rec.save_day([{**subnet(1, 1.0), "netuid": True}, subnet(1, 2.0)], now=DAY1, pick_status="no_pick")
    assert rec.rows("SELECT * FROM subnets") == []


def test_a_pick_missing_from_one_ticks_universe_waits_for_the_last_ticks(db, monkeypatch):
    universes = iter([universe(1.0), universe(1.0, 2.0)])
    monkeypatch.setattr(rec, "live_universe", lambda: next(universes))
    monkeypatch.setattr(rec, "_todays_pick", lambda day: ("picked", 2))
    assert rec.run_once(now=DAY1.replace(hour=3, minute=15))["saved"] is False
    assert rec.run_once(now=DAY1.replace(hour=3, minute=30))["saved"] is False
    assert rec.run_once(now=DAY1.replace(hour=3, minute=45))["saved"] is True
    assert sealed_pick() == [{"pick_netuid": 2, "pick_status": "picked"}]


def test_a_no_pick_waits_for_the_last_ticks_before_it_seals(db, monkeypatch):
    monkeypatch.setattr(rec, "live_universe", lambda: universe(1.0, 2.0))
    todays_row(monkeypatch, {"action": "HOLD", "pick": None, "hold_kind": "model"})
    assert rec.run_once(now=DAY1.replace(hour=3, minute=15))["saved"] is False
    assert rec.run_once(now=DAY1.replace(hour=3, minute=30))["saved"] is True
    assert sealed_pick() == [{"pick_netuid": None, "pick_status": "no_pick"}]


def test_a_judge_thread_that_cannot_start_still_seals_the_prices(db, monkeypatch):
    import threading

    def cannot_start(self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", cannot_start)
    monkeypatch.setattr(rec, "_todays_pick", lambda _day: ("no_pick", None))
    monkeypatch.setattr(rec, "live_universe", lambda: universe(1.0, 2.0))
    monkeypatch.setattr(rec, "_clean", lambda _subnets: True)
    assert rec.run_once(now=DAY1.replace(hour=3, minute=30))["saved"] is True
    assert rec.rows("SELECT judge_pass_status FROM days") == [{"judge_pass_status": "error"}]
    assert sealed_pick() == [{"pick_netuid": None, "pick_status": "no_pick"}]


def ledger_read_raising(monkeypatch, error):
    """An enabled ledger whose read raises ``error`` inside read_ledger_for_serve."""

    class Reader:
        def __init__(self, *_a, **_k):
            pass

        def get_day_snapshot(self, _day):
            raise error

    monkeypatch.setattr(daily_pick_engine, "_load", lambda *_a: [])
    monkeypatch.setattr("internal.council_ledger.paths.council_ledger_enabled", lambda: True)
    monkeypatch.setattr("internal.council_ledger.store.CouncilLedgerReader", Reader)


LEDGER_FAULTS = [
    sqlite3.OperationalError("database is locked"),
    sqlite3.DatabaseError("file is not a database"),
    OSError("ledger busy"),
    OverflowError("huge blob"),
]


@pytest.mark.parametrize("fault", LEDGER_FAULTS, ids=lambda e: type(e).__name__)
def test_a_ledger_fault_before_the_final_tick_does_not_seal_the_day(db, monkeypatch, fault):
    monkeypatch.setattr(rec, "live_universe", lambda: [subnet(7, 1.0), subnet(2, 2.0)])
    ledger_read_raising(monkeypatch, fault)
    assert rec.run_once(now=DAY1.replace(hour=3, minute=30))["saved"] is False
    assert sealed_pick() == []
    todays_row(monkeypatch, PICKED)
    assert rec.run_once(now=DAY1.replace(hour=3, minute=45))["saved"] is True
    assert sealed_pick() == [{"pick_netuid": 7, "pick_status": "picked"}]


@pytest.mark.parametrize("fault", LEDGER_FAULTS, ids=lambda e: type(e).__name__)
def test_a_ledger_fault_at_the_final_tick_seals_the_day_as_unknown(db, monkeypatch, fault):
    monkeypatch.setattr(rec, "live_universe", lambda: universe(1.0, 2.0))
    ledger_read_raising(monkeypatch, fault)
    assert rec.run_once(now=DAY1.replace(hour=3, minute=45))["saved"] is True
    assert sealed_pick() == [{"pick_netuid": None, "pick_status": "unknown"}]


@pytest.mark.parametrize("bug", [KeyError("decision"), TypeError("bad call"), sqlite3.ProgrammingError("bad binding")], ids=lambda e: type(e).__name__)
def test_a_bug_inside_the_ledger_read_raises_instead_of_sealing_the_day(db, monkeypatch, bug):
    monkeypatch.setattr(rec, "live_universe", lambda: universe(1.0, 2.0))
    ledger_read_raising(monkeypatch, bug)
    with pytest.raises(type(bug)):
        rec.run_once(now=DAY1.replace(hour=3, minute=45))
    assert sealed_pick() == []


def test_an_empty_universe_saves_nothing_and_says_so(db, monkeypatch, caplog):
    monkeypatch.setattr(rec, "live_universe", lambda: [])
    todays_row(monkeypatch, PICKED)
    when = DAY1.replace(hour=3, minute=30)
    assert rec.run_once(now=when)["saved"] is False
    assert rec.rows("SELECT * FROM days") == []
    assert "the universe is empty or degraded, nothing saved this tick" in caplog.text
    assert "not in today's universe" not in caplog.text


def test_a_tick_that_defers_the_pick_reports_no_judge_pass(db, monkeypatch):
    # The pick (netuid 7) is not in this tick's universe and the wait has not ended, so the tick
    # defers. It must not repeat the previous pass's status.
    monkeypatch.setitem(rec._JUDGE_PASS_STATE, "status", "ok")
    monkeypatch.setattr(rec, "live_universe", lambda: universe(1.0, 2.0))
    todays_row(monkeypatch, PICKED)
    assert "judge_pass" not in rec.run_once(now=DAY1.replace(hour=3, minute=15))


def test_a_picked_day_waits_for_the_wait_time_because_the_pick_can_still_change(db, monkeypatch):
    monkeypatch.setattr(rec, "live_universe", lambda: [subnet(7, 1.0), subnet(2, 2.0)])
    todays_row(monkeypatch, PICKED)
    assert rec.run_once(now=DAY1.replace(hour=3, minute=15))["saved"] is False
    assert rec.run_once(now=DAY1.replace(hour=3, minute=30))["saved"] is True
    assert sealed_pick() == [{"pick_netuid": 7, "pick_status": "picked"}]


def test_a_boolean_price_is_not_a_price():
    assert rec.current_price({"price": True, "source": "chain"}) is None


def test_an_empty_universe_tick_reports_no_judge_pass(db, monkeypatch):
    # An empty universe saves nothing and runs no judge pass, so it must not repeat an earlier status.
    monkeypatch.setitem(rec._JUDGE_PASS_STATE, "status", "ok")
    monkeypatch.setattr(rec, "live_universe", lambda: [])
    todays_row(monkeypatch, PICKED)
    assert "judge_pass" not in rec.run_once(now=DAY1.replace(hour=3, minute=30))


@pytest.mark.parametrize("subnets,when", [
    ([], DAY1.replace(hour=3, minute=30)),
    ([(1, 1.0), (2, 2.0)], DAY1.replace(hour=3, minute=30)),
], ids=["empty_universe", "pick_outside_universe"])
def test_a_deferred_capture_does_not_keep_an_older_judge_pass_status(db, monkeypatch, subnets, when):
    monkeypatch.setitem(rec._JUDGE_PASS_STATE, "status", "ok")
    monkeypatch.setattr(rec, "live_universe", lambda: [subnet(n, p) for n, p in subnets])
    todays_row(monkeypatch, PICKED)
    assert rec.run_once(now=when)["saved"] is False
    assert rec.judge_pass_state()["status"] == "not_run"


def test_a_ledger_fault_defer_does_not_keep_an_older_judge_pass_status(db, monkeypatch):
    monkeypatch.setitem(rec._JUDGE_PASS_STATE, "status", "ok")
    ledger_read_raising(monkeypatch, OSError("ledger busy"))
    assert rec.run_once(now=DAY1.replace(hour=3, minute=30))["saved"] is False
    assert rec.judge_pass_state()["status"] == "not_run"
