"""Per-judge daily scorecard: frozen calls, one grade per call, read-only."""

import sqlite3
from datetime import datetime, timezone

import pytest

from internal.council import daily_record as rec
from internal.judges import portfolios, scorecard
from internal.subnet_universe import UniverseSnapshot

DAY1 = datetime(2027, 1, 2, 0, 45, tzinfo=timezone.utc)
DAY2 = datetime(2027, 1, 3, 0, 45, tzinfo=timezone.utc)


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = str(tmp_path / "daily_record.db")
    monkeypatch.setenv("DAILY_RECORD_DB_PATH", path)
    return path


def universe(*prices):
    return [
        {"netuid": n, "name": f"sn{n}", "price": p, "source": "taomarketcap", "emission": 1.0,
         "apy": 20.0, "volume": 1000.0, "market_cap": 10000.0, "price_change_24h": 3.0,
         "price_change_7d": 5.0}
        for n, p in enumerate(prices, start=1)
    ]


def call(netuid, judge, passed, direction="up"):
    return (netuid, judge, 0.6 if passed else 0.4, 0.55, int(passed), direction)


def test_hits_and_passed_versus_flagged(db):
    calls = [call(1, "pulse", True), call(2, "pulse", True), call(3, "pulse", False),
             call(4, "pulse", False), call(5, "pulse", True, "down")]
    rec.save_day(universe(1, 1, 1, 1, 1), now=DAY1, judge_calls=calls)
    rec.save_day(universe(1.1, 0.9, 1.1, 0.8, 1.0), now=DAY2)
    assert rec.grade_due(now=DAY2) == 1

    report = scorecard.report()
    assert (report["first_clean_day"], report["days_saved"], report["days_graded"]) == ("2027-01-02", 2, 1)
    pulse = report["judges"]["pulse"]["windows"]["all"]
    # netuid 1 passed and rose, 4 flagged and fell. 2 passed and fell, 3 flagged and rose,
    # 5 endorsed a down call and stayed flat.
    assert (pulse["calls"], pulse["hits"], pulse["misses"]) == (5, 2, 3)
    assert pulse["passed"] == {"n": 3, "mean_excess_pct": 0.0, "up_rate": 0.3333, "bad_day_rate": 0.3333}
    assert pulse["flagged"] == {"n": 2, "mean_excess_pct": -5.0, "up_rate": 0.5, "bad_day_rate": 0.5}
    assert report["judges"]["pulse"]["daily"] == [{"day": "2027-01-02", "calls": 5, "hits": 2}]
    assert report["judges"]["echo"]["windows"]["all"]["calls"] == 0


def test_calls_and_grades_are_frozen(db):
    rec.save_day(universe(1), now=DAY1, judge_calls=[call(1, "oracle", True)])
    rec.save_day(universe(1), now=DAY1, judge_calls=[call(1, "oracle", False), call(1, "echo", True)])
    assert rec.rows("SELECT judge, passed FROM judge_calls") == [{"judge": "oracle", "passed": 1}]
    rec.save_day(universe(2), now=DAY2)
    rec.grade_due(now=DAY2)
    conn = sqlite3.connect(db)
    before = conn.execute("SELECT * FROM judge_grades").fetchall()
    assert len(before) == 1
    for table in ("judge_calls", "judge_grades"):
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute(f"DELETE FROM {table}")
    conn.execute("INSERT OR REPLACE INTO judge_grades VALUES ('2027-01-02',1,'oracle',0,'x','x')")
    assert conn.execute("SELECT * FROM judge_grades").fetchall() == before
    conn.close()


def test_report_counts_only_the_current_grader_version(db, monkeypatch):
    rec.save_day(universe(1), now=DAY1, judge_calls=[call(1, "oracle", True)])
    rec.save_day(universe(2), now=DAY2)
    rec.grade_due(now=DAY2)
    monkeypatch.setattr(rec, "JUDGE_GRADER_VERSION", "judge-v2")
    assert scorecard.report()["judges"]["oracle"]["windows"]["all"]["calls"] == 0


def test_capture_asks_the_real_judges_and_writes_no_portfolio(db, tmp_path, monkeypatch):
    monkeypatch.setattr("internal.council.pick_scheduler._today_pick_ready", lambda: True)
    book = tmp_path / "judge_portfolios.json"
    monkeypatch.setattr(portfolios, "PORTFOLIOS_PATH", str(book))
    monkeypatch.setattr(
        "internal.subnet_universe.get_snapshot",
        lambda: UniverseSnapshot(netuids=(1, 2), rows=tuple(universe(1.0, 2.0)), resolved_at=None,
                                 status="ok", degraded=False),
    )
    assert rec.run_once(now=DAY1)["saved"] is True
    calls = rec.rows("SELECT * FROM judge_calls ORDER BY netuid, judge")
    assert [(c["netuid"], c["judge"]) for c in calls] == [
        (n, j) for n in (1, 2) for j in ("echo", "oracle", "pulse")]
    assert all(c["passed"] == int(c["score"] >= c["threshold"]) for c in calls)
    assert not book.exists()


def test_failed_judge_calls_still_save_the_price_day(db, monkeypatch):
    monkeypatch.setattr("internal.council.pick_scheduler._today_pick_ready", lambda: True)
    def boom(_subnets):
        raise RuntimeError("scorer down")

    monkeypatch.setattr(scorecard, "judge_calls", boom)
    monkeypatch.setattr(rec, "live_universe", lambda: universe(1.0))
    assert rec.run_once(now=DAY1)["saved"] is True
    assert rec.rows("SELECT * FROM judge_calls") == []


def test_report_is_empty_and_creates_nothing_before_the_first_day(db):
    report = scorecard.report()
    assert (report["first_clean_day"], report["days_graded"]) == (None, 0)
    assert report["judges"]["oracle"]["windows"]["30d"]["hit_rate"] is None
    import os

    assert not os.path.exists(db)
