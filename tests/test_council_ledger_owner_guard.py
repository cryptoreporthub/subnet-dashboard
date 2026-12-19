"""Owner-guard refuse paths for council ledger writes (Gemini P1#2)."""

from __future__ import annotations

import json
import sqlite3

import pytest

import internal.owner_guard as og
from internal.council import daily_pick_engine as dpe
from internal.council_ledger.store import CouncilLedgerWriter


@pytest.fixture
def ledger_db(tmp_path, monkeypatch):
    monkeypatch.setenv("OWNER_GUARD_SKIP", "1")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    og.reset_owner_guard_for_tests()
    ok, _ = og.try_acquire_write_owner_lock()
    assert ok
    db = str(tmp_path / "council.db")
    yield db
    og.reset_owner_guard_for_tests()


def test_drain_outbox_skips_legacy_writes_when_owner_guard_lost(ledger_db, tmp_path, monkeypatch):
    from datetime import datetime, timezone

    from internal.council_ledger.outbox import _utc_today, drain_outbox_events, reset_outbox_drain_state_for_tests
    from tests.council_ledger_test_isolation import isolate_ledger_data_paths

    today = _utc_today()
    isolate_ledger_data_paths(tmp_path, monkeypatch)
    w = CouncilLedgerWriter(ledger_db)
    scored = [{"netuid": 1, "is_tradable": True, "total_score": 60.0}]
    assert w.commit_daily_build(
        attempt_id="od1",
        pick_date_utc=today,
        as_of=datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        kind="published_long",
        netuid=1,
        prediction_id="pred-od1",
        scored_rows=scored,
        outbox_decision_row={"date": today, "action": "LONG"},
    ).ok
    pending_before = len(w.list_pending_outbox_events())
    assert pending_before >= 1
    og._release_write_owner_lock()
    reset_outbox_drain_state_for_tests()
    summary = drain_outbox_events(w, today_utc=today)
    assert summary["drained"] == 0
    assert summary["errors"] == [{"error": "owner_guard_lost"}]
    assert len(w.list_pending_outbox_events()) == pending_before
    w.close()


def test_insert_pending_prediction_refused_without_owner_lock(ledger_db):
    w = CouncilLedgerWriter(ledger_db)
    day = "2027-04-01"
    assert w.commit_data_hold(
        attempt_id="ip1",
        pick_date_utc=day,
        as_of=f"{day}T00:15:00Z",
    ).ok
    og._release_write_owner_lock()
    from internal.council_ledger.store import LedgerWriteRefused

    with pytest.raises(LedgerWriteRefused):
        w.insert_pending_prediction(
            prediction_id="p-unlocked",
            pick_date_utc=day,
            decision_seq=1,
            netuid=1,
            kind="primary",
            horizon_type="hour",
        )
    count = sqlite3.connect(ledger_db).execute("SELECT COUNT(*) FROM predictions").fetchone()[0]
    assert count == 0
    w.close()


def test_insert_outcome_refused_without_owner_lock(ledger_db):
    w = CouncilLedgerWriter(ledger_db)
    day = "2027-04-02"
    res = w.commit_published_long(
        attempt_id="io1",
        pick_date_utc=day,
        as_of=f"{day}T00:15:00Z",
        netuid=1,
        prediction_id="pred-io1",
        scored_rows=[{"netuid": 1, "is_tradable": True, "total_score": 1.0}],
    )
    assert res.ok
    build_id = res.decision.build_id
    og._release_write_owner_lock()
    from internal.council_ledger.store import LedgerWriteRefused

    with pytest.raises(LedgerWriteRefused):
        w.insert_outcome(
            build_id=build_id,
            pick_date_utc=day,
            netuid=1,
            horizon_days=1,
            rule_version=1,
            row_kind="published",
            grade_status="hit",
            return_pct=1.0,
            universe_median_low=0.0,
            universe_median_high=0.0,
        )
    count = sqlite3.connect(ledger_db).execute("SELECT COUNT(*) FROM daily_outcomes").fetchone()[0]
    assert count == 0
    w.close()


def test_write_scheduler_hold_no_json_when_ledger_enabled_without_lock(tmp_path, monkeypatch):
    monkeypatch.setenv("COUNCIL_LEDGER_ENABLED", "on")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    (tmp_path / "data").mkdir()
    picks = tmp_path / "data" / "daily_picks.json"
    picks.write_text("[]", encoding="utf-8")
    og.reset_owner_guard_for_tests()
    out = dpe.write_scheduler_hold("scheduler tick failed")
    assert out.get("ledger_write_refused") is True
    assert out["action"] == "HOLD"
    assert out.get("persisted") is False
    assert json.loads(picks.read_text(encoding="utf-8")) == []


def test_write_scheduler_hold_refused_serves_existing_ledger_long(tmp_path, monkeypatch):
    """Lock lost after published_long: serve sqlite terminal, do not invent HOLD."""
    from tests.council_ledger_test_isolation import isolate_ledger_data_paths

    day = "2026-12-19"
    monkeypatch.setattr(dpe, "_today_str", lambda: day)
    monkeypatch.setenv("OWNER_GUARD_SKIP", "1")
    monkeypatch.setenv("COUNCIL_LEDGER_ENABLED", "on")
    og.reset_owner_guard_for_tests()
    ok, _ = og.try_acquire_write_owner_lock()
    assert ok
    try:
        isolate_ledger_data_paths(tmp_path, monkeypatch)
        db = str(tmp_path / "council.db")
        monkeypatch.setattr("internal.council_ledger.paths.council_db_path", lambda: db)
        w = CouncilLedgerWriter(db)
        assert w.commit_published_long(
            attempt_id="sh-refused-long",
            pick_date_utc=day,
            as_of=f"{day}T00:10:00Z",
            netuid=82,
            prediction_id="pred-sh-refused",
            scored_rows=[{"netuid": 82, "is_tradable": True, "total_score": 1.0}],
        ).ok
        w.close()
        og._release_write_owner_lock()
        out = dpe.write_scheduler_hold("tick failed")
        assert out["action"] == "LONG"
        assert out["netuid"] == 82
        assert out.get("ledger_write_refused") is not True
        assert out.get("scheduler_hold") is not True
    finally:
        og.reset_owner_guard_for_tests()


def test_commit_daily_build_no_sqlite_when_owner_guard_lost(ledger_db):
    w = CouncilLedgerWriter(ledger_db)
    og._release_write_owner_lock()
    result = w.commit_daily_build(
        attempt_id="a1",
        pick_date_utc="2027-02-01",
        as_of="2027-02-01T00:00:00Z",
        kind="data_hold",
        netuid=None,
        prediction_id=None,
        scored_rows=[],
    )
    assert result.ok is False
    assert result.error
    count = sqlite3.connect(ledger_db).execute("SELECT COUNT(*) FROM build_attempts").fetchone()[0]
    assert count == 0
    w.close()


def test_commit_daily_build_no_sqlite_when_owner_guard_lost_even_if_cancelled(ledger_db):
    w = CouncilLedgerWriter(ledger_db)
    og._release_write_owner_lock()
    result = w.commit_daily_build(
        attempt_id="a-cancel",
        pick_date_utc="2027-02-01",
        as_of="2027-02-01T00:00:00Z",
        kind="data_hold",
        netuid=None,
        prediction_id=None,
        scored_rows=[],
        is_cancelled=lambda: True,
    )
    assert result.ok is False
    assert result.error
    assert result.outcome == "error"
    count = sqlite3.connect(ledger_db).execute("SELECT COUNT(*) FROM build_attempts").fetchone()[0]
    assert count == 0
    w.close()


def test_record_scheduler_hold_refused_when_owner_guard_lost(ledger_db):
    w = CouncilLedgerWriter(ledger_db)
    og._release_write_owner_lock()
    held = w.record_scheduler_hold(pick_date_utc="2027-06-01", reason="tick timeout")
    assert held.recorded is False
    assert held.decision is None
    assert held.reason
    count = sqlite3.connect(ledger_db).execute(
        "SELECT COUNT(*) FROM daily_decisions WHERE kind = 'scheduler_hold'"
    ).fetchone()[0]
    assert count == 0
    w.close()


def test_commit_data_hold_refused_when_owner_guard_lost(ledger_db):
    w = CouncilLedgerWriter(ledger_db)
    og._release_write_owner_lock()
    result = w.commit_data_hold(
        attempt_id="dh1",
        pick_date_utc="2027-08-01",
        as_of="2027-08-01T00:00:00Z",
    )
    assert result.ok is False
    assert result.error
    count = sqlite3.connect(ledger_db).execute(
        "SELECT COUNT(*) FROM daily_decisions"
    ).fetchone()[0]
    assert count == 0
    w.close()


def test_retract_gate_recheck_in_txn_guard_lost_does_not_finalize_without_lock(
    ledger_db, monkeypatch
):
    w = CouncilLedgerWriter(ledger_db)
    scored = [{"netuid": 2, "is_tradable": True, "total_score": 65.0}]
    assert w.commit_daily_build(
        attempt_id="txr1",
        pick_date_utc="2027-07-01",
        as_of="2027-07-01T00:10:00Z",
        kind="published_long",
        netuid=2,
        prediction_id="pred-txr1",
        scored_rows=scored,
    ).ok
    calls = {"n": 0}

    def flaky_guard():
        calls["n"] += 1
        if calls["n"] >= 2:
            return "write_owner_lock_not_held"
        return None

    monkeypatch.setattr(
        "internal.council_ledger.store.owner_guard_reason", flaky_guard
    )
    result = w.retract_gate_recheck(
        pick_date_utc="2027-07-01",
        successor_kind="model_hold",
        successor_netuid=None,
        successor_attempt_id="txr2",
        successor_prediction_id=None,
        as_of="2027-07-01T01:00:00Z",
        successor_scored_rows=[],
    )
    assert result.ok is False
    assert result.error == "owner_guard_lost"
    row = sqlite3.connect(ledger_db).execute(
        "SELECT outcome, error, finished_at FROM build_attempts WHERE attempt_id = ?",
        ("txr2",),
    ).fetchone()
    if row is not None:
        assert row[0] == "started"
        assert row[2] is None
    w.close()


def test_retract_gate_recheck_refused_when_owner_guard_lost(ledger_db):
    w = CouncilLedgerWriter(ledger_db)
    scored = [{"netuid": 1, "is_tradable": True, "total_score": 60.0}]
    first = w.commit_daily_build(
        attempt_id="r1",
        pick_date_utc="2027-04-01",
        as_of="2027-04-01T00:15:00Z",
        kind="published_long",
        netuid=1,
        prediction_id="pred-r1",
        scored_rows=scored,
    )
    assert first.ok
    og._release_write_owner_lock()
    result = w.retract_gate_recheck(
        pick_date_utc="2027-04-01",
        successor_kind="model_hold",
        successor_netuid=None,
        successor_attempt_id="r2",
        successor_prediction_id=None,
        as_of="2027-04-01T01:00:00Z",
        successor_scored_rows=[],
    )
    assert result.ok is False
    assert result.error
    count = sqlite3.connect(ledger_db).execute("SELECT COUNT(*) FROM build_attempts").fetchone()[0]
    assert count == 1
    w.close()


def test_drain_outbox_mid_loop_owner_guard_loss_does_not_count_drained(
    ledger_db, tmp_path, monkeypatch
):
    from datetime import datetime, timezone
    from pathlib import Path

    from internal.council_ledger.outbox import drain_outbox_events, reset_outbox_drain_state_for_tests
    from tests.council_ledger_test_isolation import isolate_ledger_data_paths

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    paths = isolate_ledger_data_paths(tmp_path, monkeypatch)
    picks = Path(paths["picks"])
    w = CouncilLedgerWriter(ledger_db)
    scored = [{"netuid": 1, "is_tradable": True, "total_score": 60.0}]
    assert w.commit_daily_build(
        attempt_id="mid1",
        pick_date_utc=today,
        as_of=f"{today}T00:15:00Z",
        kind="published_long",
        netuid=1,
        prediction_id="pred-mid1",
        scored_rows=scored,
        outbox_decision_row={"date": today, "action": "LONG"},
        outbox_prediction={"id": "pred-mid1", "netuid": 1, "horizon_type": "day"},
    ).ok
    pending_before = len(w.list_pending_outbox_events())
    assert pending_before >= 1
    calls = {"n": 0}

    def flip():
        calls["n"] += 1
        if calls["n"] == 1:
            return None
        return "lost"

    monkeypatch.setattr("internal.owner_guard.owner_guard_reason", flip)
    reset_outbox_drain_state_for_tests()
    summary = drain_outbox_events(w, today_utc=today)
    assert summary["drained"] == 0
    assert {"error": "owner_guard_lost"} in summary["errors"]
    assert len(w.list_pending_outbox_events()) == pending_before
    assert json.loads(picks.read_text(encoding="utf-8")) == []
    w.close()


def test_drain_outbox_mark_done_refuse_does_not_count_drained(
    ledger_db, tmp_path, monkeypatch
):
    from datetime import datetime, timezone

    from internal.council_ledger.outbox import drain_outbox_events, reset_outbox_drain_state_for_tests
    from tests.council_ledger_test_isolation import isolate_ledger_data_paths

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    isolate_ledger_data_paths(tmp_path, monkeypatch)
    w = CouncilLedgerWriter(ledger_db)
    scored = [{"netuid": 1, "is_tradable": True, "total_score": 60.0}]
    assert w.commit_daily_build(
        attempt_id="mid2",
        pick_date_utc=today,
        as_of=f"{today}T00:15:00Z",
        kind="published_long",
        netuid=1,
        prediction_id="pred-mid2",
        scored_rows=scored,
        outbox_decision_row={"date": today, "action": "LONG"},
        outbox_prediction={"id": "pred-mid2", "netuid": 1, "horizon_type": "day"},
    ).ok
    pending_before = len(w.list_pending_outbox_events())
    calls = {"n": 0}

    def flip():
        calls["n"] += 1
        if calls["n"] <= 2:
            return None
        return "lost"

    monkeypatch.setattr("internal.owner_guard.owner_guard_reason", flip)
    monkeypatch.setattr("internal.council_ledger.store.owner_guard_reason", flip)
    reset_outbox_drain_state_for_tests()
    summary = drain_outbox_events(w, today_utc=today)
    assert summary["drained"] == 0
    assert any(e.get("error") == "owner_guard_lost" for e in summary["errors"])
    assert len(w.list_pending_outbox_events()) == pending_before
    w.close()


def test_write_scheduler_hold_no_disk_on_ledger_exception(tmp_path, monkeypatch):
    from pathlib import Path

    from tests.council_ledger_test_isolation import isolate_ledger_data_paths

    monkeypatch.setenv("COUNCIL_LEDGER_ENABLED", "on")
    monkeypatch.setenv("OWNER_GUARD_SKIP", "1")
    paths = isolate_ledger_data_paths(tmp_path, monkeypatch)
    picks = Path(paths["picks"])
    db = str(tmp_path / "council.db")
    monkeypatch.setattr("internal.council_ledger.paths.council_db_path", lambda: db)
    og.reset_owner_guard_for_tests()
    og.try_acquire_write_owner_lock()
    try:

        def boom(self, **_k):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(
            "internal.council_ledger.store.CouncilLedgerWriter.record_scheduler_hold",
            boom,
        )
        out = dpe.write_scheduler_hold("tick failed")
        assert out["action"] == "HOLD"
        assert out.get("persisted") is False
        assert json.loads(picks.read_text(encoding="utf-8")) == []
    finally:
        og.reset_owner_guard_for_tests()


def test_write_scheduler_hold_exception_serves_existing_ledger_long(tmp_path, monkeypatch):
    """record_scheduler_hold boom after published_long: serve sqlite terminal, not HOLD."""
    from tests.council_ledger_test_isolation import isolate_ledger_data_paths

    day = "2026-12-19"
    monkeypatch.setattr(dpe, "_today_str", lambda: day)
    monkeypatch.setenv("OWNER_GUARD_SKIP", "1")
    monkeypatch.setenv("COUNCIL_LEDGER_ENABLED", "on")
    og.reset_owner_guard_for_tests()
    og.try_acquire_write_owner_lock()
    try:
        isolate_ledger_data_paths(tmp_path, monkeypatch)
        db = str(tmp_path / "council.db")
        monkeypatch.setattr("internal.council_ledger.paths.council_db_path", lambda: db)
        w = CouncilLedgerWriter(db)
        assert w.commit_published_long(
            attempt_id="sh-exc-long",
            pick_date_utc=day,
            as_of=f"{day}T00:10:00Z",
            netuid=19,
            prediction_id="pred-sh-exc",
            scored_rows=[{"netuid": 19, "is_tradable": True, "total_score": 1.0}],
        ).ok
        w.close()

        def boom(self, **_k):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(
            "internal.council_ledger.store.CouncilLedgerWriter.record_scheduler_hold",
            boom,
        )
        out = dpe.write_scheduler_hold("tick failed")
        assert out["action"] == "LONG"
        assert out["netuid"] == 19
        assert out.get("scheduler_hold") is not True
        assert json.loads((tmp_path / "data" / "daily_picks.json").read_text(encoding="utf-8")) == []
    finally:
        og.reset_owner_guard_for_tests()


def test_drain_outbox_mark_error_refuse_breaks(ledger_db, tmp_path, monkeypatch):
    from datetime import datetime, timezone

    from internal.council_ledger.outbox import drain_outbox_events, reset_outbox_drain_state_for_tests
    from tests.council_ledger_test_isolation import isolate_ledger_data_paths

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    isolate_ledger_data_paths(tmp_path, monkeypatch)
    w = CouncilLedgerWriter(ledger_db)
    scored = [{"netuid": 1, "is_tradable": True, "total_score": 60.0}]
    assert w.commit_daily_build(
        attempt_id="err-mark",
        pick_date_utc=today,
        as_of=f"{today}T00:15:00Z",
        kind="published_long",
        netuid=1,
        prediction_id="p-err",
        scored_rows=scored,
        outbox_decision_row={"date": today, "action": "LONG"},
    ).ok
    monkeypatch.setattr(w, "mark_outbox_error", lambda *_a, **_k: False)

    def boom(*_a, **_k):
        raise RuntimeError("boom")

    monkeypatch.setattr("internal.council_ledger.outbox._drain_one", boom)
    reset_outbox_drain_state_for_tests()
    summary = drain_outbox_events(w, today_utc=today)
    assert summary["drained"] == 0
    assert {"error": "owner_guard_lost"} in summary["errors"]
    w.close()

