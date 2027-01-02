"""Clean daily price record: frozen snapshot, append-only rows, one grade per key."""

from datetime import datetime, timezone

import pytest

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
            "source": "taomarketcap", **extra}


def universe(*prices, **extra):
    return [subnet(n, p, **extra) for n, p in enumerate(prices, start=1)]


def test_first_snapshot_of_a_day_is_frozen_with_version_and_source(db):
    first = universe(1.0, 2.0)
    first[1]["price_source"] = "blockmachine"
    assert rec.save_day(first, now=DAY1, pick_netuid=2) is True
    assert rec.save_day(universe(9.0, 9.0, 9.0), now=DAY1, pick_netuid=1) is False

    assert rec.rows("SELECT netuid, price, price_source, grader_version FROM subnets ORDER BY netuid") == [
        {"netuid": 1, "price": 1.0, "price_source": "taomarketcap", "grader_version": rec.GRADER_VERSION},
        {"netuid": 2, "price": 2.0, "price_source": "blockmachine", "grader_version": rec.GRADER_VERSION},
    ]
    day = rec.rows("SELECT price_source, subnet_count, pick_netuid, grader_version FROM days")
    assert day == [{"price_source": "blockmachine,taomarketcap", "subnet_count": 2,
                    "pick_netuid": 2, "grader_version": rec.GRADER_VERSION}]


def test_no_writer_can_change_a_saved_row(db):
    rec.save_day(universe(1.0), now=DAY1)
    rec.save_day(universe(1.1), now=DAY2)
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
    rec.save_day(universe(1.0, 2.0, 4.0), now=DAY1)
    assert rec.grade_due(now=DAY1) == 0
    rec.save_day(universe(1.1, 2.0, 3.6), now=DAY2)
    assert rec.grade_due(now=DAY2) == 1
    first = rec.rows("SELECT * FROM grades ORDER BY netuid")
    assert [(g["move_pct"], g["median_pct"], g["excess_pct"]) for g in first] == [
        (10.0, 0.0, 10.0), (0.0, 0.0, 0.0), (-10.0, 0.0, -10.0)]
    assert {g["grader_version"] for g in first} == {rec.GRADER_VERSION}
    assert {g["start_source"] for g in first} == {"taomarketcap"}

    rec.save_day(universe(5.0, 5.0, 5.0), now=DAY3)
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
    assert rec.save_day(start, now=DAY1) and rec.save_day(end, now=DAY2)
    rec.grade_due(now=DAY2)
    got = {g["netuid"]: (g["status"], g["move_pct"]) for g in rec.rows("SELECT * FROM grades")}
    assert [got[n] for n in (1, 2, 3, 4, 5)] == [
        ("unpriced", None), ("reregistered", None), ("unit_mismatch", None),
        ("delisted", None), ("ok", 0.0)]


def test_a_missed_day_stays_ungraded(db):
    rec.save_day(universe(1.0), now=DAY1)
    rec.save_day(universe(2.0), now=DAY3)
    assert rec.grade_due(now=DAY3) == 0
    assert rec.rows("SELECT * FROM grades") == []


@pytest.mark.parametrize("rows", [
    [],
    universe(1.0, 2.0, source="registry"),
    universe(1.0, 2.0, stale=True),
    [subnet(1, 1.0), subnet(2, None)],
])
def test_unclean_prices_save_nothing_and_start_no_exam(db, rows):
    assert rec.save_day(rows, now=DAY1) is False
    assert rec.first_clean_day() is None
    assert rec.rows("SELECT * FROM subnets") == []


def test_exam_start_is_the_first_clean_day(db):
    rec.save_day(universe(1.0), now=DAY2)
    assert rec.first_clean_day() == "2027-01-03"


def test_run_once_reads_the_universe_only_inside_the_window(db, monkeypatch):
    status = {"value": "degraded"}
    monkeypatch.setattr(pick_scheduler, "_today_pick_ready", lambda: True)
    monkeypatch.setattr(
        "internal.subnet_universe.get_snapshot",
        lambda: UniverseSnapshot(netuids=(1, 2), resolved_at=None, rows=tuple(universe(1.0, 2.0)),
                                 status=status["value"],
                                 degraded=status["value"] != "ok"),
    )
    assert rec.run_once(now=DAY1)["saved"] is False
    status["value"] = "ok"
    assert rec.run_once(now=DAY1.replace(hour=12))["saved"] is False
    assert rec.run_once(now=DAY1)["saved"] is True


def test_capture_waits_for_the_days_pick_then_saves_without_it(db, monkeypatch):
    monkeypatch.setattr(rec, "live_universe", lambda: universe(1.0))
    monkeypatch.setattr(pick_scheduler, "_today_pick_ready", lambda: False)
    assert rec.run_once(now=DAY1)["saved"] is False
    assert rec.run_once(now=DAY1.replace(hour=2, minute=0))["saved"] is True


def test_job_starts_only_when_switched_on(monkeypatch):
    started = []
    monkeypatch.setattr(pick_scheduler, "schedule_interval_seconds",
                        lambda job_id, *a, **k: started.append(job_id))
    monkeypatch.delenv("DAILY_RECORD_ENABLED", raising=False)
    pick_scheduler._start_daily_record()
    assert started == []
    monkeypatch.setenv("DAILY_RECORD_ENABLED", "on")
    pick_scheduler._start_daily_record()
    assert started == ["daily-record"]
