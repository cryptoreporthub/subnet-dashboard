"""Owner-guard refuse paths for council ledger writes (Gemini P1#2)."""

from __future__ import annotations

import sqlite3

import pytest

import internal.owner_guard as og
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
