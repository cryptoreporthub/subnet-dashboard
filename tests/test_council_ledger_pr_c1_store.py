"""PR-C1 store txn tests (issue #1743: 21-23)."""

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
    yield str(tmp_path / "council.db")
    og.reset_owner_guard_for_tests()


def _rows(n: int) -> list:
    return [{"netuid": i, "total_score": float(n - i), "is_tradable": True} for i in range(1, n + 1)]


def test_daily_build_one_txn(ledger_db, monkeypatch):
    w = CouncilLedgerWriter(ledger_db)
    real_insert = w._insert_scored_rows

    def boom(build_id, scored_rows):
        real_insert(build_id, scored_rows)
        raise sqlite3.OperationalError("simulated_after_scored_rows")

    monkeypatch.setattr(w, "_insert_scored_rows", boom)
    with pytest.raises(sqlite3.OperationalError):
        w.commit_daily_build(
            attempt_id="txn1",
            pick_date_utc="2026-12-30",
            as_of="2026-12-30T00:15:00Z",
            kind="published_long",
            netuid=1,
            prediction_id="pred-txn1",
            scored_rows=_rows(2),
        )
    conn = sqlite3.connect(ledger_db)
    assert conn.execute("SELECT COUNT(*) FROM builds").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM scored_rows").fetchone()[0] == 0
    w.close()


def test_cancelled_before_begin(ledger_db):
    w = CouncilLedgerWriter(ledger_db)
    res = w.commit_daily_build(
        attempt_id="cancel1",
        pick_date_utc="2026-12-31",
        as_of="2026-12-31T00:15:00Z",
        kind="published_long",
        netuid=1,
        prediction_id="pred-cancel",
        scored_rows=_rows(1),
        is_cancelled=lambda: True,
    )
    assert res.ok is False
    assert res.outcome == "cancelled"
    conn = sqlite3.connect(ledger_db)
    builds = conn.execute("SELECT COUNT(*) FROM builds").fetchone()[0]
    assert builds == 0
    row = conn.execute(
        "SELECT outcome FROM build_attempts WHERE attempt_id='cancel1'"
    ).fetchone()
    assert row[0] == "cancelled"
    w.close()


def test_empty_snapshot_data_hold_zero_rows(ledger_db):
    w = CouncilLedgerWriter(ledger_db)
    res = w.commit_daily_build(
        attempt_id="datahold1",
        pick_date_utc="2027-01-01",
        as_of="2027-01-01T00:15:00Z",
        kind="data_hold",
        netuid=None,
        prediction_id=None,
        scored_rows=[],
        snapshot_status="degraded",
        snapshot_degraded=True,
    )
    assert res.ok
    conn = sqlite3.connect(ledger_db)
    assert conn.execute("SELECT COUNT(*) FROM scored_rows").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM predictions").fetchone()[0] == 0
    assert conn.execute(
        "SELECT kind FROM daily_decisions WHERE pick_date_utc='2027-01-01'"
    ).fetchone()[0] == "data_hold"
    w.close()


def test_scored_row_signals_from_active_signals(ledger_db):
    w = CouncilLedgerWriter(ledger_db)
    res = w.commit_daily_build(
        attempt_id="sig1",
        pick_date_utc="2027-01-04",
        as_of="2027-01-04T00:15:00Z",
        kind="published_long",
        netuid=1,
        prediction_id="pred-sig1",
        scored_rows=[
            {
                "netuid": 1,
                "total_score": 1.0,
                "is_tradable": True,
                "signals": [{"signal": "hype", "impact": 1.5}, {"signal": "flow", "impact": -0.2}],
            }
        ],
    )
    assert res.ok
    n = sqlite3.connect(ledger_db).execute(
        "SELECT COUNT(*) FROM scored_row_signals WHERE build_id IS NOT NULL"
    ).fetchone()[0]
    assert n == 2
    w.close()