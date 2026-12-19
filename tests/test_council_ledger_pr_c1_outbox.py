"""PR-C1 outbox drain tests (issue #1743: 23b-23m subset)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import internal.owner_guard as og
from internal.council_ledger.outbox import drain_outbox_events, reset_outbox_drain_state_for_tests
from internal.council_ledger.store import CouncilLedgerWriter
from internal.learning import predictions_store


@pytest.fixture
def ledger_env(tmp_path, monkeypatch):
    monkeypatch.setenv("OWNER_GUARD_SKIP", "1")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    (tmp_path / "data").mkdir()
    preds = tmp_path / "data" / "predictions.json"
    preds.write_text(json.dumps({"predictions": [], "resolved": [], "stats": {}}))
    monkeypatch.setattr(predictions_store, "PREDICTIONS_PATH", str(preds))
    og.reset_owner_guard_for_tests()
    ok, _ = og.try_acquire_write_owner_lock()
    assert ok
    db = str(tmp_path / "council.db")
    reset_outbox_drain_state_for_tests()
    yield db, str(preds)
    og.reset_owner_guard_for_tests()


def _writer(db: str) -> CouncilLedgerWriter:
    return CouncilLedgerWriter(db)


def _pending(w: CouncilLedgerWriter) -> list:
    return w.list_pending_outbox_events()


def test_model_hold_writes_no_ledger_prediction(ledger_env):
    db, _ = ledger_env
    w = _writer(db)
    res = w.commit_daily_build(
        attempt_id="mh1",
        pick_date_utc="2027-01-02",
        as_of="2027-01-02T00:15:00Z",
        kind="model_hold",
        netuid=None,
        prediction_id=None,
        scored_rows=[{"netuid": 1, "total_score": 1.0, "is_tradable": True}],
        outbox_shadow_prediction={"id": "shadow-mh1", "shadow": True, "horizon_type": "day"},
        outbox_decision_row={"date": "2027-01-02", "action": "HOLD"},
    )
    assert res.ok
    import sqlite3

    assert sqlite3.connect(db).execute("SELECT COUNT(*) FROM predictions").fetchone()[0] == 0
    w.close()


def test_outbox_skip_without_keys_stays_pending(ledger_env, monkeypatch):
    db, preds = ledger_env
    w = _writer(db)

    def refuse(_pred, **kwargs):
        from internal.learning.predictions_store import (
            PersistOutcome,
            PersistReason,
            PersistResult,
        )

        return PersistResult(PersistOutcome.REFUSED, PersistReason.UNREADABLE)

    monkeypatch.setattr(
        "internal.council_ledger.outbox.append_prediction_result",
        refuse,
    )
    w._insert_outbox_event(
        pick_date_utc="2027-01-03",
        kind="mirror_prediction_primary",
        payload={
            "prediction": {"id": "p-pend", "netuid": 1, "horizon_type": "day"},
            "prediction_id": "p-pend",
        },
    )
    summary = drain_outbox_events(w, today_utc="2027-01-03", predictions_path=preds)
    assert summary["pending"] >= 1
    w.close()


def test_heal_succeeded_accepts_ledger_owned():
    from internal.learning.ledger_heal import heal_succeeded

    assert heal_succeeded({"healed": False, "reason": "ledger_owned"}) is True


def test_heal_skips_while_ledger_owns_day(ledger_env, monkeypatch):
    from datetime import datetime, timezone

    db, _ = ledger_env
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    w = _writer(db)
    w.commit_daily_build(
        attempt_id="own1",
        pick_date_utc=today,
        as_of=f"{today}T00:15:00Z",
        kind="data_hold",
        netuid=None,
        prediction_id=None,
        scored_rows=[],
    )
    w.close()
    monkeypatch.setenv("COUNCIL_LEDGER_ENABLED", "on")
    monkeypatch.setattr("internal.council_ledger.paths.council_db_path", lambda: db)
    from internal.learning import ledger_heal

    result = ledger_heal.heal_daily_pick_ledger(dry_run=False)
    assert result.get("reason") == "ledger_owned"
    assert result.get("healed") is False