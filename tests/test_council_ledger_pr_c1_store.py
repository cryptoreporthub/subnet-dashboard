"""PR-C1 store txn tests (issue #1743: 21-23)."""

from __future__ import annotations

import json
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


def test_refused_terminal_outbox_drained_by_tick_helper(ledger_db, tmp_path, monkeypatch):
    from datetime import datetime, timezone

    from internal.council_ledger.outbox import drain_outbox_events
    from internal.council_ledger.tick import _drain_ledger_outbox

    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    from tests.council_ledger_test_isolation import isolate_ledger_data_paths

    paths = isolate_ledger_data_paths(tmp_path, monkeypatch)
    picks = paths["picks"]
    preds = paths["predictions"]

    w = CouncilLedgerWriter(ledger_db)
    rows = _rows(1)
    first = w.commit_daily_build(
        attempt_id="ref1",
        pick_date_utc=day,
        as_of=f"{day}T00:15:00Z",
        kind="published_long",
        netuid=1,
        prediction_id="pred-ref1",
        scored_rows=rows,
        outbox_decision_row={"date": day, "action": "LONG"},
        outbox_prediction={"id": "pred-ref1", "netuid": 1, "horizon_type": "day"},
    )
    assert first.ok
    assert len(w.list_pending_outbox_events()) == 2
    second = w.commit_daily_build(
        attempt_id="ref2",
        pick_date_utc=day,
        as_of=f"{day}T01:00:00Z",
        kind="published_long",
        netuid=1,
        prediction_id="pred-ref2",
        scored_rows=rows,
    )
    assert second.ok is False
    assert second.outcome == "refused_terminal"
    assert len(w.list_pending_outbox_events()) == 2
    _drain_ledger_outbox(w, second)
    assert len(w.list_pending_outbox_events()) == 0
    drain_outbox_events(w, today_utc=day)
    w.close()


def test_scored_rows_for_store_accepts_score_subnet_for_day_blob():
    from internal.council.state_vector import score_subnet_for_day
    from internal.council_ledger.tick import _scored_rows_for_store

    sn = {
        "netuid": 1,
        "name": "t",
        "price": 1.0,
        "change_24h": 1.0,
        "volume_24h": 1e6,
    }
    candles = [
        {"timestamp": 1_700_000_000 + i * 3600, "open": 1.0, "high": 1.01, "low": 0.99, "close": 1.0, "volume": 100.0}
        for i in range(48)
    ]
    cache = {"1": {"source": "geckoterminal", "unit": "tao", "candles": candles}}
    row = score_subnet_for_day(sn, {"tao_change_24h": 0, "_price_cache_override": cache})
    pure = [{**row, "netuid": 1, "is_tradable": True}]
    stored = _scored_rows_for_store(pure)
    signals = stored[0]["signals"]
    assert signals
    assert all(isinstance(s.get("impact"), (int, float)) for s in signals)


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


def test_netuid_in_scored_rows_skips_none():
    from internal.council_ledger.store import _netuid_in_scored_rows

    assert _netuid_in_scored_rows(1, [{"netuid": None}, {"netuid": 1}]) is True
    assert _netuid_in_scored_rows(1, [{"netuid": None}]) is False
    assert _netuid_in_scored_rows(2, [{"netuid": "x"}]) is False


def test_retract_gate_recheck_resolves_horizon_before_begin(ledger_db, monkeypatch):
    w = CouncilLedgerWriter(ledger_db)
    scored = [{"netuid": 1, "is_tradable": True, "total_score": 1.0}]
    first = w.commit_daily_build(attempt_id="hz1", pick_date_utc="2027-01-08", as_of="2027-01-08T00:15:00Z", netuid=1, prediction_id="pred-hz1", scored_rows=scored, kind='published_long')
    assert first.ok
    order: list[str] = []
    real_begin = w._begin

    def wrapped():
        order.append("begin")
        return real_begin()

    monkeypatch.setattr(w, "_begin", wrapped)
    monkeypatch.setattr(
        "internal.learning.pick_horizon.day_horizon_hours",
        lambda: order.append("horizon") or 24,
    )
    res = w.retract_gate_recheck(
        pick_date_utc="2027-01-08",
        successor_kind="model_hold",
        successor_netuid=None,
        successor_attempt_id="hz2",
        successor_prediction_id=None,
        as_of="2027-01-08T01:00:00Z",
        successor_scored_rows=[],
        horizon_hours=None,
    )
    assert res.ok
    assert "horizon" in order
    assert "begin" in order
    assert order.index("horizon") < order.index("begin")
    w.close()


def test_ledger_health_prefers_later_rowid(ledger_db):
    w = CouncilLedgerWriter(ledger_db)
    stamp = "2027-01-09T00:00:00Z"
    w._sql(
        """
        INSERT INTO build_attempts(
          attempt_id, pick_date_utc, started_at, outcome
        ) VALUES (?, ?, ?, 'started')
        """,
        ("att-old", "2027-01-09", stamp),
    )
    w._sql(
        """
        INSERT INTO build_attempts(
          attempt_id, pick_date_utc, started_at, outcome
        ) VALUES (?, ?, ?, 'error')
        """,
        ("att-new", "2027-01-09", stamp),
    )
    snap = w.ledger_health_snapshot()
    assert snap["last_attempt"]["attempt_id"] == "att-new"
    w.close()


def test_supersede_keeps_decision_seq_zero(ledger_db):
    w = CouncilLedgerWriter(ledger_db)
    eid = w._insert_outbox_event(
        pick_date_utc="2027-01-09",
        kind="mirror_decision",
        payload={"decision_seq": 0},
    )
    w._supersede_pending_outbox_for_decision_seq("2027-01-09", 0)
    pending_ids = {str(r["event_id"]) for r in w.list_pending_outbox_events()}
    assert eid not in pending_ids
    w.close()
