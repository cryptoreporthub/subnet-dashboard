"""Per-judge daily scorecard: frozen calls, one grade per call, read-only."""

import sqlite3
import threading
import time
from datetime import date, datetime, timezone

import pytest

from internal import heavy_job_gate
from internal.council import daily_record as rec
from internal.judges import portfolios, scorecard
from internal.subnet_universe import UniverseSnapshot

DAY1 = datetime(2027, 1, 2, 0, 45, tzinfo=timezone.utc)
DAY2 = datetime(2027, 1, 3, 0, 45, tzinfo=timezone.utc)
DAY3 = datetime(2027, 1, 4, 0, 45, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _fresh_judge_pass_state():
    # Module-level pass state: a hung pass from one test must not refuse the next.
    rec._JUDGE_PASS_THREAD = None
    rec._JUDGE_PASS_STATE.update(status="none", at=None, priced=None, failed=None)
    yield
    rec._JUDGE_PASS_THREAD = None


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = str(tmp_path / "daily_record.db")
    monkeypatch.setenv("DAILY_RECORD_DB_PATH", path)
    return path


def universe(*prices):
    return [
        {"netuid": n, "name": f"sn{n}", "price": p, "source": "taomarketcap", "emission": 1.0,
         "apy": 20.0, "volume": 1000.0, "market_cap": 10000.0, "price_change_24h": 3.0,
         "price_change_7d": 5.0, "registered_at": 100}
        for n, p in enumerate(prices, start=1)
    ]


def call(netuid, judge, passed, direction="up"):
    return rec.JudgeCall(netuid, judge, 0.6 if passed else 0.4, 0.55, int(passed), direction)


def test_hits_and_passed_versus_flagged(db):
    calls = [call(1, "pulse", True), call(2, "pulse", True), call(3, "pulse", False),
             call(4, "pulse", False), call(5, "pulse", True, "down")]
    rec.save_day(universe(1, 1, 1, 1, 1), now=DAY1, pick_status="no_pick", judge_status="ok", judge_calls=calls)
    rec.save_day(universe(1.1, 0.9, 1.1, 0.8, 1.0), now=DAY2, pick_status="no_pick")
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
    rec.save_day(universe(1), now=DAY1, pick_status="no_pick", judge_status="ok", judge_calls=[call(1, "oracle", True)])
    rec.save_day(universe(1), now=DAY1, pick_status="no_pick", judge_status="ok", judge_calls=[call(1, "oracle", False), call(1, "echo", True)])
    assert rec.rows("SELECT judge, passed FROM judge_calls") == [{"judge": "oracle", "passed": 1}]
    rec.save_day(universe(2), now=DAY2, pick_status="no_pick")
    rec.grade_due(now=DAY2)
    conn = sqlite3.connect(db)
    before = conn.execute("SELECT * FROM judge_grades").fetchall()
    assert len(before) == 1
    for table in ("judge_calls", "judge_grades"):
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute(f"DELETE FROM {table}")
    conn.execute("INSERT OR REPLACE INTO judge_grades VALUES ('2027-01-02',1,'oracle','x',0,'x','x')")
    assert conn.execute("SELECT * FROM judge_grades").fetchall() == before
    conn.close()


def test_report_counts_only_the_current_grader_version(db, monkeypatch):
    rec.save_day(universe(1), now=DAY1, pick_status="no_pick", judge_status="ok", judge_calls=[call(1, "oracle", True)])
    rec.save_day(universe(2), now=DAY2, pick_status="no_pick")
    rec.grade_due(now=DAY2)
    monkeypatch.setattr(rec, "JUDGE_GRADER_VERSION", "judge-v2")
    assert scorecard.report()["judges"]["oracle"]["windows"]["all"]["calls"] == 0


def test_a_call_captured_under_an_older_version_is_not_counted_after_a_bump(db, monkeypatch):
    rec.save_day(universe(1), now=DAY1, pick_status="no_pick", judge_status="ok", judge_calls=[call(1, "oracle", True)])
    rec.save_day(universe(2), now=DAY2, pick_status="no_pick")
    monkeypatch.setattr(rec, "JUDGE_GRADER_VERSION", "judge-v2")
    rec.grade_due(now=DAY2)
    assert scorecard.report()["judges"]["oracle"]["windows"]["all"]["calls"] == 0


def test_a_fully_graded_pair_from_an_older_version_is_not_counted_after_a_bump(db, monkeypatch):
    # Call and grade both at v1, then the version moves on. Their join matches each
    # other, so only the filter against the current version keeps them out.
    monkeypatch.setattr(rec, "JUDGE_GRADER_VERSION", "judge-v1")
    rec.save_day(universe(1), now=DAY1, pick_status="no_pick", judge_status="ok", judge_calls=[call(1, "oracle", True)])
    rec.save_day(universe(2), now=DAY2, pick_status="no_pick")
    assert rec.grade_due(now=DAY2) == 1
    assert scorecard.report()["judges"]["oracle"]["windows"]["all"]["calls"] == 1
    monkeypatch.setattr(rec, "JUDGE_GRADER_VERSION", "judge-v2")
    report = scorecard.report()
    assert report["judges"]["oracle"]["windows"]["all"]["calls"] == 0
    assert report["days_graded"] == 0


def test_scorecard_capture_never_writes_the_learned_weights(db, tmp_path, monkeypatch):
    # A legacy contrarian key with learning unfrozen makes load_weights() repair and save
    # the soul map. Scorecard capture must only read it.
    import json

    # Hermetic: the default relative path resolves inside tmp_path, so any write to the
    # default soul map lands here and is caught.
    monkeypatch.chdir(tmp_path)
    soul = tmp_path / "data" / "soul_map.json"
    soul.parent.mkdir()
    soul.write_text(json.dumps({"expert_weights": {"contrarian": 0.2, "dark_horse": 0.1, "oracle": 0.7}}))
    monkeypatch.setenv("LEARNING_FREEZE", "off")
    before = soul.read_bytes()
    scorecard.judge_calls(universe(1, 2, 3))
    assert soul.read_bytes() == before


def test_capture_asks_the_real_judges_and_writes_no_portfolio(db, tmp_path, monkeypatch):
    monkeypatch.setattr(rec, "_todays_pick", lambda _day: ("picked", 1))
    book = tmp_path / "judge_portfolios.json"
    monkeypatch.setattr(portfolios, "PORTFOLIOS_PATH", str(book))
    monkeypatch.setattr(
        "internal.subnet_universe.get_snapshot",
        lambda: UniverseSnapshot(netuids=(1, 2), rows=tuple(universe(1.0, 2.0)), resolved_at=None,
                                 status="ok", degraded=False),
    )
    assert rec.run_once(now=DAY1.replace(hour=3, minute=30))["saved"] is True
    calls = rec.rows("SELECT * FROM judge_calls ORDER BY netuid, judge")
    assert [(c["netuid"], c["judge"]) for c in calls] == [
        (n, j) for n in (1, 2) for j in ("echo", "oracle", "pulse")]
    assert all(c["passed"] == int(c["score"] >= c["threshold"]) for c in calls)
    assert not book.exists()


def test_failed_judge_calls_still_save_the_price_day(db, monkeypatch):
    monkeypatch.setattr(rec, "_todays_pick", lambda _day: ("picked", 1))
    def boom(_subnets, **_kw):
        raise RuntimeError("scorer down")

    monkeypatch.setattr(scorecard, "judge_calls", boom)
    monkeypatch.setattr(rec, "live_universe", lambda: universe(1.0))
    assert rec.run_once(now=DAY1.replace(hour=3, minute=30))["saved"] is True
    assert rec.rows("SELECT * FROM judge_calls") == []


def test_report_is_unavailable_and_creates_nothing_before_the_first_day(db):
    report = scorecard.report()
    assert report["status"] == "unavailable"
    assert report["judges"] == {}
    import os

    assert not os.path.exists(db)


def test_an_unavailable_market_context_freezes_prices_but_no_calls(db, monkeypatch, caplog):
    monkeypatch.setattr(rec, "_todays_pick", lambda _day: ("picked", 1))
    monkeypatch.setattr(rec, "live_universe", lambda: universe(1.0, 2.0))
    monkeypatch.setattr("internal.council.pick_scheduler._market_context", lambda _rows: {})
    assert rec.run_once(now=DAY1.replace(hour=3, minute=30))["saved"] is True
    assert rec.rows("SELECT * FROM judge_calls") == []
    assert "judge calls failed" in caplog.text


def test_judges_see_the_universe_the_day_freezes(db, monkeypatch):
    """One unpriced subnet and one row without a netuid, right at the 90% line."""
    listed = universe(*[1.0] * 9, None)
    rows = listed + [{"name": "no netuid", "price": None, "source": "taomarketcap"}]
    seen = []
    monkeypatch.setattr(rec, "_todays_pick", lambda _day: ("picked", 1))
    monkeypatch.setattr(rec, "live_universe", lambda: rows)
    monkeypatch.setattr("internal.council.pick_scheduler._market_context",
                        lambda subnets, **_kw: seen.append(len(subnets)) or {"tao_change_24h": 0.0, "weights": {}})
    assert rec.run_once(now=DAY1.replace(hour=3, minute=30))["saved"] is True
    frozen = rec.rows("SELECT subnet_count, priced_count FROM days")[0]
    assert frozen == {"subnet_count": 10, "priced_count": 9}
    assert seen == [frozen["subnet_count"]]
    assert rec.rows("SELECT COUNT(DISTINCT netuid) AS n FROM judge_calls") == [
        {"n": frozen["priced_count"]}]


def test_windows_end_yesterday_until_todays_capture_window_closes(db):
    rec.save_day(universe(1), now=DAY1, pick_status="no_pick", judge_status="ok", judge_calls=[call(1, "oracle", True)])
    rec.save_day(universe(2), now=DAY2, pick_status="no_pick")
    rec.grade_due(now=DAY2)
    windows = scorecard.report(today=date(2027, 1, 20), now=datetime(2027, 1, 20, 1, 0, tzinfo=timezone.utc))["judges"]["oracle"]["windows"]
    # Today (2027-01-20) has no row yet, so the windows end yesterday, not today.
    assert {n: (w["start_day"], w["end_day"], w["calls"]) for n, w in windows.items()} == {
        "7d": ("2027-01-14", "2027-01-19", 0),
        "30d": ("2026-12-22", "2027-01-19", 1),
        "all": ("2027-01-02", "2027-01-19", 1),
    }


def test_a_call_with_no_move_is_recorded_as_skipped_and_counted(db):
    rec.save_day(universe(1, 1), now=DAY1, pick_status="no_pick",
                 judge_status="ok", judge_calls=[call(1, "oracle", True), call(2, "oracle", True)])
    rec.save_day(universe(1.1), now=DAY2, pick_status="no_pick")
    rec.grade_due(now=DAY2)
    assert rec.rows("SELECT netuid, status, hit FROM judge_grades ORDER BY netuid") == [
        {"netuid": 1, "status": "graded", "hit": 1},
        {"netuid": 2, "status": "skipped", "hit": None},
    ]
    oracle = scorecard.report()["judges"]["oracle"]
    window = oracle["windows"]["all"]
    assert (window["calls"], window["hits"], window["calls_ungraded"]) == (1, 1, 1)
    assert oracle["daily"] == [{"day": "2027-01-02", "calls": 1, "hits": 1}]


def test_windows_stop_at_today(db):
    rec.save_day(universe(1), now=DAY1, pick_status="no_pick", judge_status="ok", judge_calls=[call(1, "oracle", True)])
    rec.save_day(universe(2), now=DAY2, pick_status="no_pick")
    rec.grade_due(now=DAY2)
    report = scorecard.report(today=date(2027, 1, 1))
    oracle = report["judges"]["oracle"]
    assert {n: w["calls"] for n, w in oracle["windows"].items()} == {"7d": 0, "30d": 0, "all": 0}
    assert (report["days_graded"], report["last_graded_day"], oracle["daily"]) == (0, None, [])


def test_a_day_of_only_skipped_calls_is_not_a_graded_day(db):
    rec.save_day(universe(1, 1), now=DAY1, pick_status="no_pick", judge_status="ok", judge_calls=[call(2, "oracle", True)])
    rec.save_day(universe(1.1), now=DAY2, pick_status="no_pick")
    rec.grade_due(now=DAY2)
    report = scorecard.report()
    assert (report["days_graded"], report["last_graded_day"]) == (0, None)
    assert report["judges"]["oracle"]["windows"]["all"]["calls_ungraded"] == 1


def test_a_rerun_after_a_third_day_leaves_judge_grades_unchanged(db):
    rec.save_day(universe(1), now=DAY1, pick_status="no_pick", judge_status="ok", judge_calls=[call(1, "oracle", True)])
    rec.save_day(universe(2), now=DAY2, pick_status="no_pick")
    rec.grade_due(now=DAY2)
    before = rec.rows("SELECT * FROM judge_grades")
    assert len(before) == 1
    rec.save_day(universe(0.5), now=DAY3, pick_status="no_pick")
    assert rec.grade_due(now=DAY3) == 1
    assert rec.grade_due(now=DAY3) == 0
    assert rec.rows("SELECT * FROM judge_grades") == before


def test_the_route_returns_the_report_of_the_record(db, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from internal.judges import council_routes

    rec.save_day(universe(1), now=DAY1, pick_status="no_pick", judge_status="ok", judge_calls=[call(1, "oracle", True)])
    rec.save_day(universe(2), now=DAY2, pick_status="no_pick")
    rec.grade_due(now=DAY2)
    monkeypatch.setattr(council_routes, "_SCORECARD_CACHE", {"at": 0.0, "payload": None})
    app = FastAPI()
    app.include_router(council_routes.council_router)
    client = TestClient(app)
    end = time.monotonic() + 10
    while (response := client.get("/api/judge-scorecard")).json().get("status") == "degraded":
        assert time.monotonic() < end
        time.sleep(0.02)
    body = response.json()
    assert response.status_code == 200
    assert body == scorecard.report()
    assert (body["days_saved"], body["days_graded"]) == (2, 1)
    assert body["judges"]["oracle"]["windows"]["all"]["hits"] == 1


def capture_with_verdicts(monkeypatch, verdicts_for):
    """One real capture of two subnets, with the judges' verdicts chosen by netuid."""
    monkeypatch.setattr(rec, "_todays_pick", lambda _day: ("picked", 1))
    monkeypatch.setattr(rec, "live_universe", lambda: universe(1.0, 2.0))
    monkeypatch.setattr("internal.judges.tracker.evaluate_prediction",
                        lambda _p, **kw: verdicts_for(kw["subnet"]["netuid"]))
    assert rec.run_once(now=DAY1.replace(hour=3, minute=30))["saved"] is True
    return [(c["netuid"], c["judge"]) for c in
            rec.rows("SELECT netuid, judge FROM judge_calls ORDER BY netuid, judge")]


def verdicts(**scores):
    return {judge: {"score": scores.get(judge, 0.6)} for judge in scorecard.JUDGES}


@pytest.mark.parametrize("bad", [float("nan"), float("inf")])
def test_a_score_that_is_not_a_number_is_skipped_and_the_day_is_kept(db, monkeypatch, caplog, bad):
    saved = capture_with_verdicts(
        monkeypatch, lambda netuid: verdicts(echo=bad) if netuid == 2 else verdicts())
    assert saved == [(1, "echo"), (1, "oracle"), (1, "pulse"), (2, "oracle"), (2, "pulse")]
    assert rec.rows("SELECT subnet_count FROM days") == [{"subnet_count": 2}]
    assert "skipped" in caplog.text


def test_a_judge_failing_midway_leaves_no_calls_for_that_subnet(db, monkeypatch):
    def partial(netuid):
        out = verdicts()
        if netuid == 2:
            del out["pulse"]
        return out

    saved = capture_with_verdicts(monkeypatch, partial)
    assert saved == [(1, "echo"), (1, "oracle"), (1, "pulse")]


def test_the_route_builds_the_report_once_per_ttl(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from internal.judges import council_routes

    built = []
    monkeypatch.setattr(scorecard, "report", lambda: built.append(1) or {"days_saved": len(built)})
    monkeypatch.setattr(council_routes, "_SCORECARD_CACHE", {"at": 0.0, "payload": None},
                        raising=False)
    app = FastAPI()
    app.include_router(council_routes.council_router)
    client = TestClient(app)
    end = time.monotonic() + 10
    while (body := client.get("/api/judge-scorecard").json()).get("status") == "degraded":
        assert time.monotonic() < end
        time.sleep(0.02)
    assert body == client.get("/api/judge-scorecard").json() == {"days_saved": 1}
    assert built == [1]


@pytest.mark.parametrize("raw, seconds", [
    (None, 600.0), ("45", 45.0), ("99999", 3600.0), ("inf", 3600.0),
    ("soon", 600.0), ("nan", 600.0), ("0", 600.0), ("-5", 600.0),
])
def test_judge_time_limit_comes_from_env_and_is_capped(monkeypatch, raw, seconds):
    if raw is None:
        monkeypatch.delenv("JUDGE_CALLS_STUCK_SECONDS", raising=False)
    else:
        monkeypatch.setenv("JUDGE_CALLS_STUCK_SECONDS", raw)
    assert rec._judge_calls_seconds_from_env() == seconds


def test_a_judge_pass_that_misses_the_bound_saves_no_calls(db, monkeypatch):
    # Pins that a pass which misses the bound saves no calls. It does not reproduce the
    # narrow race between the join and the read, so it passes on the old code too.
    import threading as _threading
    release = _threading.Event()

    def late_judges(subnets, **_kw):
        release.wait(2)
        return [call(1, "oracle", True)]

    monkeypatch.setattr(scorecard, "judge_calls", late_judges)
    monkeypatch.setattr(rec, "JUDGE_CALLS_STUCK_SECONDS", 0.05)
    from internal.council import daily_record as _rec
    calls = _rec._judge_calls_bounded(universe(1))
    release.set()
    assert calls == []


def test_a_hung_judge_pass_frees_the_slot_and_keeps_the_price_day(db, monkeypatch, caplog):
    heavy_job_gate.reset_for_tests()
    hung, release = threading.Event(), threading.Event()

    def hang(_subnets, **_kw):
        hung.set()
        release.wait(30)
        return [call(1, "oracle", True)]

    monkeypatch.setattr(scorecard, "judge_calls", hang)
    monkeypatch.setattr(rec, "JUDGE_CALLS_STUCK_SECONDS", 1.0, raising=False)
    monkeypatch.setattr(rec, "_todays_pick", lambda _day: ("picked", 1))
    monkeypatch.setattr(rec, "live_universe", lambda: universe(1.0, 2.0))
    result = {}
    capture = threading.Thread(target=lambda: result.update(rec.run_once(now=DAY1.replace(hour=3, minute=30))), daemon=True)
    capture.start()
    try:
        assert hung.wait(5)
        with heavy_job_gate.heavy_job_slot("daily_pick") as acquired:
            assert acquired
        capture.join(5)
        assert result.get("saved") is True
        assert rec.rows("SELECT subnet_count, priced_count FROM days") == [
            {"subnet_count": 2, "priced_count": 2}]
        assert rec.rows("SELECT * FROM judge_calls") == []
        assert "saving prices only" in caplog.text
    finally:
        release.set()
        capture.join(5)


def test_a_pass_is_refused_while_the_previous_pass_is_still_alive(db, monkeypatch):
    # A hung pass cannot be killed, so a second pass must not stack behind it.
    release = threading.Event()
    starts = []

    def hung_judges(subnets, **_kw):
        starts.append(1)
        release.wait(10)
        return [call(1, "oracle", True)]

    monkeypatch.setattr(scorecard, "judge_calls", hung_judges)
    monkeypatch.setattr(rec, "JUDGE_CALLS_STUCK_SECONDS", 0.05)
    try:
        assert rec._judge_calls_bounded(universe(1)) == []
        assert rec._judge_calls_bounded(universe(1)) == []
        assert len(starts) == 1
        assert rec.judge_pass_state()["status"] == "skipped_previous_running"
    finally:
        release.set()


def test_a_pass_that_finishes_after_the_bound_is_never_returned(db, monkeypatch):
    # Ordering: the decision is taken once, after the join. A pass that lands after
    # it is dropped, and it does not rewrite the recorded outcome.
    gate = threading.Event()

    def late_judges(subnets, **_kw):
        gate.wait(10)
        return [call(1, "oracle", True)]

    monkeypatch.setattr(scorecard, "judge_calls", late_judges)
    monkeypatch.setattr(rec, "JUDGE_CALLS_STUCK_SECONDS", 0.05)
    assert rec._judge_calls_bounded(universe(1)) == []
    gate.set()
    time.sleep(0.1)
    assert rec.judge_pass_state()["status"] == "timeout"


def test_the_pass_reports_how_many_subnets_it_could_not_judge(db, monkeypatch, caplog):
    from internal.council import state_vector

    original = state_vector.score_subnet_for_day

    def flaky(sn, ctx):
        if sn["netuid"] == 2:
            raise RuntimeError("no score")
        return original(sn, ctx)

    monkeypatch.setattr(state_vector, "score_subnet_for_day", flaky)
    caplog.set_level("WARNING")
    stats = {}
    scorecard.judge_calls(universe(1, 2, 3), stats=stats)
    assert stats == {"priced": 3, "failed": 1}
    assert "no judge call for 1 of 3" in caplog.text


def test_report_says_unavailable_when_no_record_is_here(tmp_path):
    report = scorecard.report(path=str(tmp_path / "missing.db"))
    assert report["status"] == "unavailable"
    assert report["judges"] == {}
    assert "last_judge_pass" in report


def test_a_tick_that_could_not_take_the_heavy_slot_reports_its_own_outcome(db, monkeypatch):
    # The tick's result must describe this tick. A stale status from an earlier pass
    # would say the judges ran when they did not.
    from contextlib import contextmanager

    @contextmanager
    def busy_slot(_name):
        yield False

    monkeypatch.setattr(heavy_job_gate, "heavy_job_slot", busy_slot)
    monkeypatch.setattr(rec, "_todays_pick", lambda _day: ("picked", 1))
    monkeypatch.setattr(rec, "live_universe", lambda: universe(1.0, 2.0))
    rec._JUDGE_PASS_STATE.update(status="ok")
    result = rec.run_once(now=DAY1.replace(hour=3, minute=30))
    assert result["saved"] is False
    assert result["judge_pass"] == "skipped_heavy_slot"


def test_save_day_records_the_judge_pass_outcome_with_the_day(db):
    rec.save_day(universe(1, 1), now=DAY1, pick_status="no_pick", judge_calls=[call(1, "pulse", True)],
                 judge_status="partial", judge_priced=2, judge_failed=1)
    assert rec.rows("SELECT judge_pass_status, judge_priced, judge_failed FROM days") == [
        {"judge_pass_status": "partial", "judge_priced": 2, "judge_failed": 1}
    ]


def test_save_day_refuses_an_unknown_judge_status(db):
    with pytest.raises(ValueError):
        rec.save_day(universe(1, 1), now=DAY1, pick_status="no_pick", judge_status="maybe")


def test_a_partial_judge_pass_is_recorded_on_the_day_by_run_once(db, monkeypatch):
    def partly_failed(subnets, *, stats=None, **_kw):
        if stats is not None:
            stats.update(priced=2, failed=1)
        return [call(1, "oracle", True)]

    monkeypatch.setattr(scorecard, "judge_calls", partly_failed)
    monkeypatch.setattr(rec, "_todays_pick", lambda _day: ("no_pick", None))
    monkeypatch.setattr(rec, "live_universe", lambda: universe(1.0, 2.0))
    monkeypatch.setattr(rec, "_clean", lambda _subnets: True)
    assert rec.run_once(now=DAY1.replace(hour=3, minute=30))["judge_pass"] == "partial"
    assert rec.rows("SELECT judge_pass_status FROM days") == [{"judge_pass_status": "partial"}]


def test_a_window_counts_days_without_calls_and_flags_partial_coverage(db):
    rec.save_day(universe(1, 1), now=DAY1, pick_status="no_pick", judge_status="skipped_previous_running")
    rec.save_day(universe(1, 1), now=DAY2, pick_status="no_pick", judge_calls=[call(1, "oracle", True)],
                 judge_status="partial", judge_priced=2, judge_failed=1)
    report = scorecard.report(today=date(2027, 1, 3))
    window = report["judges"]["oracle"]["windows"]["all"]
    assert window["coverage"] == {
        "days": 2, "days_with_calls": 1, "days_without_calls": 1, "partial_days": 1,
        "unrecorded": 0, "never_captured": 0,
    }
    assert window["partial_coverage"] is True


def test_a_record_made_before_the_judge_status_columns_is_upgraded_in_place(tmp_path):
    # A DB created by the previous build has no judge_pass_status column. Reading or
    # writing it must upgrade it, not fail.
    path = str(tmp_path / "old.db")
    with sqlite3.connect(path) as conn:
        conn.executescript(
            "CREATE TABLE days (day TEXT PRIMARY KEY, captured_at TEXT NOT NULL, "
            "grader_version TEXT NOT NULL, price_source TEXT NOT NULL, "
            "subnet_count INTEGER NOT NULL, priced_count INTEGER NOT NULL, "
            "pick_netuid INTEGER, pick_status TEXT NOT NULL);"
        )
    report = scorecard.report(path=path, today=date(2027, 1, 3))
    assert report.get("status") != "unavailable"
    assert "oracle" in report["judges"]
    cols = {r["name"] for r in rec.rows("PRAGMA table_info(days)", path=path)}
    assert {"judge_pass_status", "judge_priced", "judge_failed"} <= cols


def test_the_all_window_starts_at_the_first_saved_day_not_the_first_graded_one(db):
    # Day 1 is saved with no calls and is not graded yet; day 2 has calls. The all window
    # must still cover day 1, or its missing judge calls stay hidden.
    rec.save_day(universe(1, 1), now=DAY1, pick_status="no_pick", judge_status="skipped_previous_running")
    rec.save_day(universe(1, 1), now=DAY2, pick_status="no_pick", judge_calls=[call(1, "oracle", True)],
                 judge_status="ok", judge_priced=2, judge_failed=0)
    window = scorecard.report(today=date(2027, 1, 3))["judges"]["oracle"]["windows"]["all"]
    assert window["start_day"] == "2027-01-02"
    assert window["coverage"]["days_without_calls"] == 1


def test_a_window_with_missing_days_lists_them_and_withholds_its_hit_rate(db):
    # DAY1 has calls; DAY2 was never captured (no row), and DAY3 was captured with no calls.
    rec.save_day(universe(1, 1), now=DAY1, pick_status="no_pick", judge_calls=[call(1, "oracle", True)],
                 judge_status="ok", judge_priced=2, judge_failed=0)
    rec.save_day(universe(1, 1), now=DAY3, pick_status="no_pick", judge_status="timeout")
    window = scorecard.report(today=date(2027, 1, 4))["judges"]["oracle"]["windows"]["all"]
    assert window["missing_days"] == ["2027-01-03", "2027-01-04"]
    assert window["complete"] is False
    assert window["hit_rate"] is None
    assert window["hit_rate_withheld"] == "missing days"


def test_a_day_captured_before_the_status_column_is_unrecorded_not_without_calls(tmp_path):
    path = str(tmp_path / "old.db")
    with sqlite3.connect(path) as conn:
        conn.executescript(
            "CREATE TABLE days (day TEXT PRIMARY KEY, captured_at TEXT NOT NULL, "
            "grader_version TEXT NOT NULL, price_source TEXT NOT NULL, "
            "subnet_count INTEGER NOT NULL, priced_count INTEGER NOT NULL, "
            "pick_netuid INTEGER, pick_status TEXT NOT NULL);"
            "INSERT INTO days VALUES ('2027-01-02', '2027-01-02T01:00:00+00:00', 'g', 'taomarketcap', 2, 2, NULL, 'no_pick');"
        )
    window = scorecard.report(path=path, today=date(2027, 1, 2))["judges"]["oracle"]["windows"]["all"]
    assert window["coverage"]["unrecorded"] == 1
    assert window["coverage"]["days_without_calls"] == 0


def test_a_pass_where_every_subnet_fails_is_an_error_not_partial(db, monkeypatch):
    def all_fail(subnets, *, stats=None, **_kw):
        if stats is not None:
            stats.update(priced=2, failed=2)
        return []

    monkeypatch.setattr(scorecard, "judge_calls", all_fail)
    monkeypatch.setattr(rec, "JUDGE_CALLS_STUCK_SECONDS", 5)
    assert rec._judge_calls_bounded(universe(1, 2)) == []
    assert rec.judge_pass_state()["status"] == "error"


def test_consecutive_skipped_passes_are_counted_and_reset_by_a_pass_that_runs(db, monkeypatch):
    release = threading.Event()

    def hung(subnets, **_kw):
        release.wait(10)
        return [call(1, "oracle", True)]

    monkeypatch.setattr(scorecard, "judge_calls", hung)
    monkeypatch.setattr(rec, "JUDGE_CALLS_STUCK_SECONDS", 0.05)
    try:
        rec._judge_calls_bounded(universe(1))
        rec._judge_calls_bounded(universe(1))
        rec._judge_calls_bounded(universe(1))
        assert rec.judge_pass_state()["consecutive_skipped"] == 2
    finally:
        release.set()
    time.sleep(0.05)
    monkeypatch.setattr(scorecard, "judge_calls", lambda subnets, **_kw: [])
    rec._judge_calls_bounded(universe(1))
    assert rec.judge_pass_state()["consecutive_skipped"] == 0


def test_the_capture_anchor_is_0245_utc_and_each_row_records_its_offset(db, monkeypatch):
    # 19:45 Mountain (MST, UTC-7, no DST) is 02:45 UTC.
    assert rec.CAPTURE_ANCHOR.hour == 2 and rec.CAPTURE_ANCHOR.minute == 45
    monkeypatch.setattr(rec, "_todays_pick", lambda _day: ("no_pick", None))
    rec.save_day(universe(1, 1), now=DAY1.replace(hour=2, minute=47), pick_status="no_pick")
    assert rec.rows("SELECT anchor_offset_seconds FROM days") == [{"anchor_offset_seconds": 120}]


def test_a_day_never_captured_is_missing_once_its_capture_window_has_closed(db):
    rec.save_day(universe(1, 1), now=DAY1, pick_status="no_pick", judge_calls=[call(1, "oracle", True)],
                 judge_status="ok", judge_priced=2, judge_failed=0)
    closed_at = datetime(2027, 1, 3, 4, 30, tzinfo=timezone.utc)
    window = scorecard.report(today=date(2027, 1, 3), now=closed_at)["judges"]["oracle"]["windows"]["all"]
    assert window["end_day"] == "2027-01-03"
    assert window["missing_days"] == ["2027-01-03"]
    assert window["hit_rate"] is None
    open_at = datetime(2027, 1, 3, 3, 0, tzinfo=timezone.utc)
    window = scorecard.report(today=date(2027, 1, 3), now=open_at)["judges"]["oracle"]["windows"]["all"]
    assert window["end_day"] == "2027-01-02"
    assert window["missing_days"] == []


def test_a_dropped_non_finite_call_makes_the_pass_partial(db):
    dropped = rec.JudgeCall(1, "oracle", float("nan"), 0.55, 0, "up")
    rec.save_day(universe(1.0, 2.0), now=DAY1, pick_status="no_pick",
                 judge_calls=[call(1, "oracle", True), dropped], judge_status="ok", judge_priced=2, judge_failed=0)
    assert rec.rows("SELECT judge_pass_status FROM days") == [{"judge_pass_status": "partial"}]
    assert rec.rows("SELECT COUNT(*) AS n FROM judge_calls") == [{"n": 1}]


def test_a_window_with_a_partial_day_withholds_hit_rate_and_is_incomplete(db):
    rec.save_day(universe(1, 1), now=DAY1, pick_status="no_pick", judge_calls=[call(1, "oracle", True)],
                 judge_status="partial", judge_priced=2, judge_failed=1)
    rec.save_day(universe(1, 1), now=DAY2, pick_status="no_pick", judge_calls=[call(1, "oracle", True)],
                 judge_status="ok", judge_priced=2, judge_failed=0)
    rec.save_day(universe(1, 1), now=DAY3, pick_status="no_pick", judge_calls=[call(1, "oracle", False)],
                 judge_status="ok", judge_priced=2, judge_failed=0)
    rec.grade_due(now=datetime(2027, 1, 5, 5, 0, tzinfo=timezone.utc))
    window = scorecard.report(today=date(2027, 1, 4), now=datetime(2027, 1, 4, 5, 0, tzinfo=timezone.utc))[
        "judges"]["oracle"]["windows"]["all"]
    assert window["partial_coverage"] is True
    assert window["missing_days"] == []
    assert window["hit_rate"] is None
    assert window["hit_rate_withheld"] == "partial days"
    assert window["complete"] is False


def test_a_day_whose_only_calls_are_from_another_grader_version_is_missing(db):
    rec.save_day(universe(1, 1), now=DAY1, pick_status="no_pick", judge_calls=[call(1, "oracle", True)],
                 judge_status="ok", judge_priced=2, judge_failed=0)
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO judge_calls (day, netuid, judge, score, threshold, passed, direction, grader_version) "
                 "VALUES ('2027-01-03', 1, 'oracle', 0.6, 0.55, 1, 'up', 'judge-v0')")
    conn.commit()
    conn.close()
    window = scorecard.report(today=date(2027, 1, 3), now=datetime(2027, 1, 3, 5, 0, tzinfo=timezone.utc))[
        "judges"]["oracle"]["windows"]["all"]
    assert "2027-01-03" in window["missing_days"]
    assert window["complete"] is False


def test_a_skipped_pass_saves_no_counts_from_the_pass_before_it(db, monkeypatch):
    class StillRunning:
        def is_alive(self):
            return True

    monkeypatch.setitem(rec._JUDGE_PASS_STATE, "priced", 99)
    monkeypatch.setitem(rec._JUDGE_PASS_STATE, "failed", 3)
    monkeypatch.setattr(rec, "_JUDGE_PASS_THREAD", StillRunning())
    monkeypatch.setattr(rec, "_todays_pick", lambda _day: ("no_pick", None))
    monkeypatch.setattr(rec, "live_universe", lambda: universe(1.0, 2.0))
    monkeypatch.setattr(rec, "_clean", lambda _subnets: True)
    assert rec.run_once(now=DAY1.replace(hour=3, minute=30))["judge_pass"] == "skipped_previous_running"
    assert rec.rows("SELECT judge_pass_status, judge_priced, judge_failed FROM days") == [
        {"judge_pass_status": "skipped_previous_running", "judge_priced": None, "judge_failed": None}]


def test_the_read_only_weights_follow_a_patched_soul_map_path(tmp_path, monkeypatch):
    import json

    from internal.council import weights
    from internal.council import weights_readonly

    soul = tmp_path / "soul_map.json"
    soul.write_text(json.dumps({"expert_weights": {"quant": 2.0, "hype": 1.0, "dark_horse": 1.0, "technical": 1.0}}))
    monkeypatch.setattr(weights, "SOUL_MAP_PATH", str(soul))
    assert weights_readonly.load_weights_readonly()["quant"] == 2.0


def test_the_judges_weigh_experts_as_the_pick_does(monkeypatch):
    from internal.judges import tracker

    seen = []
    pick_weights = {"quant": 3.0, "hype": 1.0, "dark_horse": 1.0, "technical": 1.0}
    from internal.council import pick_scheduler
    monkeypatch.setattr(pick_scheduler, "_market_context", lambda *_a, **_k: {"weights": pick_weights})
    real = tracker.evaluate_prediction

    def spy(*args, **kwargs):
        seen.append(kwargs.get("expert_weights"))
        return real(*args, **kwargs)

    monkeypatch.setattr(tracker, "evaluate_prediction", spy)
    scorecard.judge_calls(universe(1.0, 2.0))
    assert seen, "the judges must run for the test to prove anything"
    assert all(w == pick_weights for w in seen)
