"""PR-A council ledger decision transitions (tests 5-7, 14d-14f, 14j-14m, 14l)."""

from __future__ import annotations

import sqlite3
import threading
import pytest

import internal.owner_guard as og



def _published_scored_rows(netuid: int) -> list:
    return [{"netuid": netuid, "total_score": 1.0, "is_tradable": True}]
from internal.council_ledger.store import (
    CouncilLedgerReader,
    CouncilLedgerWriter,
    RetractionError,
)


@pytest.fixture
def ledger_db(tmp_path, monkeypatch):
    monkeypatch.setenv("OWNER_GUARD_SKIP", "1")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    og.reset_owner_guard_for_tests()
    ok, _ = og.try_acquire_write_owner_lock()
    assert ok
    db = tmp_path / "council.db"
    yield str(db)
    og.reset_owner_guard_for_tests()


def _w(db: str) -> CouncilLedgerWriter:
    return CouncilLedgerWriter(db)


def test_scheduler_hold_cannot_override_model_hold(ledger_db):
    day = "2026-12-05"
    w = _w(ledger_db)
    w.commit_model_hold(attempt_id="m1", pick_date_utc=day, as_of="2026-12-05T00:15:00Z")
    res = w.record_scheduler_hold(pick_date_utc=day)
    assert res.recorded is False
    assert res.decision and res.decision.kind == "model_hold"
    w.close()


def test_published_long_terminal(ledger_db):
    day = "2026-12-06"
    w = _w(ledger_db)
    w.commit_published_long(
        attempt_id="p1",
        pick_date_utc=day,
        as_of="2026-12-06T00:15:00Z",
        netuid=7,
        prediction_id="pred-a",
    scored_rows=_published_scored_rows(7),
    )
    second = w.commit_published_long(
        attempt_id="p2",
        pick_date_utc=day,
        as_of="2026-12-06T00:30:00Z",
        netuid=8,
        prediction_id="pred-b",
    scored_rows=_published_scored_rows(8),
    )
    assert second.ok is False
    assert second.outcome == "refused_terminal"
    row = sqlite3.connect(ledger_db).execute(
        "SELECT COUNT(*) FROM build_attempts WHERE outcome='refused_terminal'"
    ).fetchone()[0]
    assert row >= 1
    w.close()


def test_terminal_refuses_non_retraction(ledger_db):
    day = "2026-12-15"
    w = _w(ledger_db)
    w.commit_published_long(
        attempt_id="t1",
        pick_date_utc=day,
        as_of="2026-12-15T00:15:00Z",
        netuid=42,
        prediction_id="pred-t1",
    scored_rows=_published_scored_rows(42),
    )
    r = w.commit_model_hold(
        attempt_id="t2", pick_date_utc=day, as_of="2026-12-15T00:30:00Z"
    )
    assert r.ok is False
    assert r.outcome == "refused_terminal"
    served = CouncilLedgerReader(ledger_db).get_daily_decision(day)
    assert served and served.kind == "published_long"
    w.close()


def test_published_long_requires_scored_rows(ledger_db):
    day = "2026-12-23"
    w = _w(ledger_db)
    for scored_rows in (None, []):
        attempt = "empty-scored-none" if scored_rows is None else "empty-scored-list"
        r = w.commit_published_long(
            attempt_id=attempt,
            pick_date_utc=day,
            as_of="2026-12-23T00:15:00Z",
            netuid=9,
            prediction_id="pred-es1",
            scored_rows=scored_rows,
        )
        assert r.ok is False
        assert r.outcome == "error"
        assert r.error == "scored_rows_required"
    assert CouncilLedgerReader(ledger_db).get_daily_decision(day) is None
    w.close()


def test_published_long_rejects_whitespace_prediction_id(ledger_db):
    w = _w(ledger_db)
    r = w.commit_published_long(
        attempt_id="ws1",
        pick_date_utc="2026-12-25",
        as_of="2026-12-25T00:15:00Z",
        netuid=3,
        prediction_id="   ",
        scored_rows=_published_scored_rows(3),
    )
    assert r.ok is False and r.error == "primary_prediction_required"
    w.close()


def test_published_long_rejects_nonpositive_netuid(ledger_db):
    w = _w(ledger_db)
    r = w.commit_published_long(
        attempt_id="z0",
        pick_date_utc="2026-12-26",
        as_of="2026-12-26T00:15:00Z",
        netuid=0,
        prediction_id="pred-z0",
        scored_rows=_published_scored_rows(1),
    )
    assert r.ok is False and r.outcome == "error"
    assert CouncilLedgerReader(ledger_db).get_daily_decision("2026-12-26") is None
    w.close()


@pytest.mark.parametrize(
    ("prediction_id", "netuid"),
    [("", 7), ("pred-missing-netuid", None)],
)
def test_published_long_requires_primary_prediction(ledger_db, prediction_id, netuid):
    day = "2026-12-22"
    w = _w(ledger_db)
    r = w.commit_published_long(
        attempt_id="bad-pred1",
        pick_date_utc=day,
        as_of="2026-12-22T00:15:00Z",
        netuid=netuid,
        prediction_id=prediction_id,
        scored_rows=_published_scored_rows(netuid) if netuid is not None else [],
    )
    assert r.ok is False
    assert r.outcome == "error"
    served = CouncilLedgerReader(ledger_db).get_daily_decision(day)
    assert served is None
    active_preds = sqlite3.connect(ledger_db).execute(
        "SELECT COUNT(*) FROM predictions WHERE pick_date_utc=? AND retracted_at IS NULL",
        (day,),
    ).fetchone()[0]
    assert active_preds == 0
    w.close()


@pytest.mark.parametrize("terminal_kind", ["published_long", "model_hold"])
def test_terminal_refuses_data_hold(ledger_db, terminal_kind):
    day = "2026-12-18"
    w = _w(ledger_db)
    if terminal_kind == "published_long":
        w.commit_published_long(
            attempt_id="dh1",
            pick_date_utc=day,
            as_of="2026-12-18T00:15:00Z",
            netuid=1,
            prediction_id="pred-dh1",
        scored_rows=_published_scored_rows(1),
        )
    else:
        w.commit_model_hold(
            attempt_id="dh1", pick_date_utc=day, as_of="2026-12-18T00:15:00Z"
        )
    r = w.commit_data_hold(
        attempt_id="dh2", pick_date_utc=day, as_of="2026-12-18T00:30:00Z"
    )
    assert r.ok is False and r.outcome == "refused_terminal"
    served = CouncilLedgerReader(ledger_db).get_daily_decision(day)
    assert served and served.kind == terminal_kind
    w.close()


def test_data_hold_retriable(ledger_db):
    day = "2026-12-07"
    w = _w(ledger_db)
    w.commit_data_hold(attempt_id="d1", pick_date_utc=day, as_of="2026-12-07T00:10:00Z")
    pub = w.commit_published_long(
        attempt_id="d2",
        pick_date_utc=day,
        as_of="2026-12-07T00:20:00Z",
        netuid=9,
        prediction_id="pred-d7",
    scored_rows=_published_scored_rows(9),
    )
    assert pub.ok is True
    served = CouncilLedgerReader(ledger_db).get_daily_decision(day)
    assert served and served.kind == "published_long"
    w.close()


def test_retraction_rollback_on_successor_fail(ledger_db, monkeypatch):
    day = "2026-12-16"
    w = _w(ledger_db)
    w.commit_published_long(
        attempt_id="rb1",
        pick_date_utc=day,
        as_of="2026-12-16T00:15:00Z",
        netuid=5,
        prediction_id="pred-rb1",
    scored_rows=_published_scored_rows(5),
    )
    real_sql = w._sql

    def _fail_successor_build(sql: str, *args, **kwargs):
        if "INSERT INTO builds" in sql and args:
            params = args[0]
            if len(params) > 1 and params[1] == "pub2":
                raise sqlite3.OperationalError("successor_fail")
        return real_sql(sql, *args, **kwargs)

    monkeypatch.setattr(w, "_sql", _fail_successor_build)
    with pytest.raises(sqlite3.OperationalError):
        w.retract_gate_recheck(
            pick_date_utc=day,
            successor_kind="published_long",
            successor_netuid=6,
            successor_attempt_id="pub2",
            successor_prediction_id="pred-rb2",
            as_of="2026-12-16T01:00:00Z",
            successor_scored_rows=[{"netuid": 6, "total_score": 1.0}],
        )
    conn = sqlite3.connect(ledger_db)
    assert conn.execute(
        "SELECT COUNT(*) FROM daily_decisions WHERE kind='published_long' AND retracted_at IS NULL"
    ).fetchone()[0] == 1
    assert conn.execute(
        "SELECT COUNT(*) FROM daily_decisions WHERE kind='retraction'"
    ).fetchone()[0] == 0
    w.close()


def test_retraction_successor_scored_rows(ledger_db):
    day = "2026-12-17"
    w = _w(ledger_db)
    w.commit_published_long(
        attempt_id="sr1",
        pick_date_utc=day,
        as_of="2026-12-17T00:15:00Z",
        netuid=1,
        prediction_id="pred-sr1",
        scored_rows=[{"netuid": 1, "total_score": 1.0}],
    )
    rows = [
        {"netuid": 2, "is_tradable": True, "total_score": 9.0, "net_direction": "long"},
        {"netuid": 3, "is_tradable": True, "total_score": 8.0, "net_direction": "hold"},
    ]
    succ = w.retract_gate_recheck(
        pick_date_utc=day,
        successor_kind="published_long",
        successor_netuid=2,
        successor_attempt_id="sr2",
        successor_prediction_id="pred-sr2",
        as_of="2026-12-17T01:00:00Z",
        successor_scored_rows=rows,
    )
    assert succ.ok is True
    build_id = succ.decision.build_id
    got = sqlite3.connect(ledger_db).execute(
        "SELECT netuid, total_score, net_direction FROM scored_rows WHERE build_id=? ORDER BY netuid",
        (build_id,),
    ).fetchall()
    assert got == [(2, 9.0, "long"), (3, 8.0, "hold")]
    w.close()


def test_retraction_published_successor_requires_prediction_id(ledger_db):
    day = "2026-12-20"
    w = _w(ledger_db)
    w.commit_published_long(
        attempt_id="pred-req1",
        pick_date_utc=day,
        as_of="2026-12-20T00:15:00Z",
        netuid=1,
        prediction_id="pred-pred-req1",
        scored_rows=[{"netuid": 1, "total_score": 1.0}],
    )
    with pytest.raises(RetractionError, match="successor_prediction_id_required"):
        w.retract_gate_recheck(
            pick_date_utc=day,
            successor_kind="published_long",
            successor_netuid=2,
            successor_attempt_id="pred-req2",
            successor_prediction_id=None,
            as_of="2026-12-20T01:00:00Z",
            successor_scored_rows=[{"netuid": 2, "total_score": 2.0}],
        )
    served = CouncilLedgerReader(ledger_db).get_daily_decision(day)
    assert served and served.kind == "published_long" and served.netuid == 1
    active_preds = sqlite3.connect(ledger_db).execute(
        "SELECT COUNT(*) FROM predictions WHERE pick_date_utc=? AND retracted_at IS NULL",
        (day,),
    ).fetchone()[0]
    assert active_preds == 1
    retry = w.retract_gate_recheck(
        pick_date_utc=day,
        successor_kind="published_long",
        successor_netuid=2,
        successor_attempt_id="pred-req3",
        successor_prediction_id="pred-pred-req2",
        as_of="2026-12-20T02:00:00Z",
        successor_scored_rows=[{"netuid": 2, "total_score": 2.0}],
    )
    assert retry.ok is True
    w.close()


def test_retract_rejects_invalid_successor_kind(ledger_db):
    day = "2026-12-21"
    w = _w(ledger_db)
    w.commit_published_long(
        attempt_id="ik1",
        pick_date_utc=day,
        as_of="2026-12-21T00:15:00Z",
        netuid=5,
        prediction_id="pred-ik1",
    scored_rows=_published_scored_rows(5),
    )
    with pytest.raises(RetractionError, match="invalid_successor_kind"):
        w.retract_gate_recheck(
            pick_date_utc=day,
            successor_kind="data_hold",
            successor_netuid=None,
            successor_attempt_id="ik2",
            successor_prediction_id=None,
            as_of="2026-12-21T01:00:00Z",
        )
    served = CouncilLedgerReader(ledger_db).get_daily_decision(day)
    assert served and served.kind == "published_long"
    w.close()


def test_retraction_published_successor_requires_scored_rows(ledger_db):
    day = "2026-12-19"
    w = _w(ledger_db)
    w.commit_published_long(
        attempt_id="req1",
        pick_date_utc=day,
        as_of="2026-12-19T00:15:00Z",
        netuid=1,
        prediction_id="pred-req1",
        scored_rows=[{"netuid": 1, "total_score": 1.0}],
    )
    with pytest.raises(RetractionError):
        w.retract_gate_recheck(
            pick_date_utc=day,
            successor_kind="published_long",
            successor_netuid=2,
            successor_attempt_id="req2",
            successor_prediction_id="pred-req2",
            as_of="2026-12-19T01:00:00Z",
            successor_scored_rows=[],
        )
    w.close()


def test_gate_recheck_retraction_allows_new_canonical(ledger_db):
    day = "2026-12-08"
    w = _w(ledger_db)
    first = w.commit_published_long(
        attempt_id="pub1",
        pick_date_utc=day,
        as_of="2026-12-08T00:15:00Z",
        netuid=11,
        prediction_id="pred-first",
    scored_rows=_published_scored_rows(11),
    )
    succ = w.retract_gate_recheck(
        pick_date_utc=day,
        successor_kind="published_long",
        successor_netuid=12,
        successor_attempt_id="pub2",
        successor_prediction_id="pred-second",
        as_of="2026-12-08T01:00:00Z",
        successor_scored_rows=[{"netuid": 12, "total_score": 5.0, "is_tradable": True}],
    )
    assert succ.ok is True
    conn = sqlite3.connect(ledger_db)
    retr = conn.execute(
        "SELECT COUNT(*) FROM predictions WHERE retracted_at IS NOT NULL"
    ).fetchone()[0]
    assert retr == 1
    w.insert_outcome(
        build_id=succ.decision.build_id,
        pick_date_utc=day,
        netuid=12,
        horizon_days=1,
        rule_version=1,
        row_kind="published",
        grade_status="hit",
        return_pct=1.0,
        universe_median_low=0.0,
        universe_median_high=0.0,
    )
    served = CouncilLedgerReader(ledger_db).get_daily_decision(day)
    assert served and served.netuid == 12
    w.close()


def test_gate_recheck_successor_model_hold_no_prediction(ledger_db):
    day = "2026-12-09"
    w = _w(ledger_db)
    w.commit_published_long(
        attempt_id="x1",
        pick_date_utc=day,
        as_of="2026-12-09T00:15:00Z",
        netuid=20,
        prediction_id="pred-x1",
    scored_rows=_published_scored_rows(20),
    )
    w.retract_gate_recheck(
        pick_date_utc=day,
        successor_kind="model_hold",
        successor_netuid=None,
        successor_attempt_id="x2",
        successor_prediction_id=None,
        as_of="2026-12-09T01:00:00Z",
    )
    cnt = sqlite3.connect(ledger_db).execute(
        "SELECT COUNT(*) FROM predictions WHERE pick_date_utc=? AND retracted_at IS NULL",
        (day,),
    ).fetchone()[0]
    assert cnt == 0
    w.close()


def test_one_terminal_decision_per_date(ledger_db):
    day = "2026-12-10"
    w = _w(ledger_db)
    w.commit_model_hold(attempt_id="mh1", pick_date_utc=day, as_of="2026-12-10T00:15:00Z")
    r2 = w.commit_model_hold(
        attempt_id="mh2", pick_date_utc=day, as_of="2026-12-10T00:30:00Z"
    )
    assert r2.outcome == "refused_terminal"
    w.commit_published_long(
        attempt_id="dup-attempt",
        pick_date_utc=day,
        as_of="2026-12-10T00:40:00Z",
        netuid=2,
        prediction_id="pred-dup",
    scored_rows=_published_scored_rows(2),
    )
    conn = sqlite3.connect(ledger_db)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            """
            INSERT INTO daily_decisions(
              pick_date_utc, seq, decision_id, kind, netuid, row_kind
            ) VALUES (?, 99, 'force', 'published_long', 2, 'published')
            """,
            (day,),
        )
    conn.execute(
        """
        INSERT OR IGNORE INTO build_attempts(
          attempt_id, pick_date_utc, started_at, finished_at, outcome
        ) VALUES ('same-twice', ?, 't', 't', 'refused_terminal')
        """,
        (day,),
    )
    conn.execute(
        """
        INSERT OR IGNORE INTO build_attempts(
          attempt_id, pick_date_utc, started_at, finished_at, outcome
        ) VALUES ('same-twice', ?, 't2', 't2', 'refused_terminal')
        """,
        (day,),
    )
    once = conn.execute(
        "SELECT COUNT(*) FROM build_attempts WHERE attempt_id='same-twice'"
    ).fetchone()[0]
    assert once == 1
    w.close()


def test_scheduler_hold_day_is_served(ledger_db):
    day = "2026-12-11"
    w = _w(ledger_db)
    w.record_scheduler_hold(pick_date_utc=day)
    served = CouncilLedgerReader(ledger_db).get_daily_decision(day)
    assert served and served.kind == "scheduler_hold"
    days = list(CouncilLedgerReader(ledger_db).iter_canonical_days(day, day))
    assert days == []
    w.commit_published_long(
        attempt_id="pl1",
        pick_date_utc=day,
        as_of="2026-12-11T00:30:00Z",
        netuid=3,
        prediction_id="pred-pl",
    scored_rows=_published_scored_rows(3),
    )
    hold_res = w.record_scheduler_hold(pick_date_utc=day)
    assert hold_res.recorded is False
    assert hold_res.decision and hold_res.decision.kind == "published_long"
    w.close()


def test_retraction_asserts_one_row(ledger_db):
    day = "2026-12-12"
    w = _w(ledger_db)
    w.commit_published_long(
        attempt_id="r1",
        pick_date_utc=day,
        as_of="2026-12-12T00:15:00Z",
        netuid=4,
        prediction_id="pred-r1",
    scored_rows=_published_scored_rows(4),
    )
    w.retract_gate_recheck(
        pick_date_utc=day,
        successor_kind="model_hold",
        successor_netuid=None,
        successor_attempt_id="r2",
        successor_prediction_id=None,
        as_of="2026-12-12T01:00:00Z",
    )
    with pytest.raises(RetractionError):
        w.retract_gate_recheck(
            pick_date_utc=day,
            successor_kind="published_long",
            successor_netuid=6,
            successor_attempt_id="r3",
            successor_prediction_id="pred-r3",
            as_of="2026-12-12T02:00:00Z",
        )
    w.close()


def test_stale_boot_hold_is_data_hold(ledger_db):
    w = _w(ledger_db)
    res = w.mark_stale_boot_hold(
        pick_date_utc="2026-12-13",
        as_of="2026-12-13T00:05:00Z",
        attempt_id="stale1",
    )
    assert res.decision and res.decision.kind == "data_hold"
    w.close()


def test_one_canonical_build_under_stale_generation(ledger_db):
    day = "2026-12-14"
    barrier = threading.Barrier(2)
    cancelled = {"v": False}

    def worker(attempt_id: str, prediction_id: str, cancel: bool):
        barrier.wait()
        if cancel:
            cancelled["v"] = True

        def is_cancelled() -> bool:
            return cancelled["v"] and attempt_id == "lose"

        w = _w(ledger_db)
        return w.commit_published_long(
            attempt_id=attempt_id,
            pick_date_utc=day,
            as_of="2026-12-14T00:15:00Z",
            netuid=10,
            prediction_id=prediction_id,
            is_cancelled=is_cancelled,
        scored_rows=_published_scored_rows(10),
        )

    t1 = threading.Thread(target=worker, args=("win", "pred-win", False))
    t2 = threading.Thread(target=worker, args=("lose", "pred-lose", True))
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)
    committed = sqlite3.connect(ledger_db).execute(
        "SELECT COUNT(*) FROM daily_decisions WHERE pick_date_utc=? AND kind='published_long'",
        (day,),
    ).fetchone()[0]
    assert committed == 1
    outcomes = sqlite3.connect(ledger_db).execute(
        "SELECT outcome FROM build_attempts WHERE pick_date_utc=?", (day,)
    ).fetchall()
    kinds = {o[0] for o in outcomes}
    assert "committed" in kinds
    assert kinds & {"cancelled", "refused_terminal"}
