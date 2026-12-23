"""Outbox drain dead-letters only permanent failures and retries same-day pending rows."""

from __future__ import annotations

import contextlib
import json
import sqlite3
from pathlib import Path

import pytest

import internal.owner_guard as og
from internal.council import daily_pick_engine as dpe
from internal.council_ledger import outbox as ob
from internal.council_ledger.store import CouncilLedgerWriter
from internal.learning import predictions_store as pstore
from tests.test_council_ledger_pr1751_readiness_drain import _DAY, _RETRY_S, _STALE_ROW, _Harness

_APPEND = "internal.council_ledger.outbox.append_prediction_result"
_CLOSE = "internal.judges.portfolios.close_open_positions_for_retracted"
_RETRACT = {"prediction_id": "p-gone", "netuid": 3}
_SLOT_S = 86_000.0


@pytest.fixture
def harness(tmp_path, monkeypatch):
    ob.reset_outbox_drain_state_for_tests()
    yield _Harness(tmp_path, monkeypatch)
    ob.reset_outbox_drain_state_for_tests()
    og.reset_owner_guard_for_tests()


def _insert(db: str, kind: str, day: str, payload: dict) -> str:
    with CouncilLedgerWriter(db) as writer:
        return writer._insert_outbox_event(
            pick_date_utc=day, kind=kind, payload={"pick_date_utc": day, **payload}
        )


def _row(db: str, event_id: str) -> tuple:
    sql = "SELECT done_at, last_error FROM outbox_events WHERE event_id = ?"
    with contextlib.closing(sqlite3.connect(db)) as conn:
        return conn.execute(sql, (event_id,)).fetchone()


def _pred(pid: str, **extra) -> dict:
    p = {"id": pid, "netuid": 3, "horizon_type": "day", "pick_date": _DAY, "status": "pending"}
    return {"prediction": {**p, **extra}}


def _boom(*_args, **_kwargs):
    raise OSError("disk full")


def _refuse(reason: pstore.PersistReason):
    return pstore.PersistResult(pstore.PersistOutcome.REFUSED, reason)


def _refuse_shadow(pred, **kw):
    if pred["id"] == "p-shadow":
        return _refuse(pstore.PersistReason.UNREADABLE)
    return pstore.append_prediction_result(pred, **kw)


_SHADOW = _pred("p-shadow", shadow=True)


@pytest.mark.parametrize(
    ("kind", "day", "payload", "target", "patch", "seed", "delay"),
    [
        ("mirror_prediction_shadow", _DAY, _SHADOW, _APPEND, _refuse_shadow, True, _RETRY_S),
        ("mirror_retraction_stamp", _DAY, _RETRACT, _CLOSE, _boom, True, _RETRY_S),
        ("mirror_retraction_stamp", "2026-12-19", _RETRACT, _CLOSE, _boom, False, _SLOT_S),
    ],
    ids=["n1a_today_shadow", "n1b_today_retraction", "n1d_past_retraction"],
)
def test_n1_pending_outbox_retry_delay(
    harness, monkeypatch, kind, day, payload, target, patch, seed, delay
):
    if seed:
        harness.seed(dict(_STALE_ROW))
    event_id = _insert(harness.db, kind, day, payload)
    monkeypatch.setattr(target, patch)
    harness.scheduler._tick()
    assert _row(harness.db, event_id)[0] is None
    assert harness.delays == [delay]


def test_n1c_pending_primary_row_with_ready_pick_is_drain_only(harness):
    harness.seed(dict(_STALE_ROW))
    event_id = _insert(harness.db, "mirror_prediction_primary", _DAY, _pred("p-primary"))
    rows = harness.build_rows()
    harness.scheduler._tick()
    assert (harness.scored, harness.prewarmed) == (0, 0)
    assert harness.build_rows() == rows
    assert _row(harness.db, event_id)[0] is not None
    stored = json.loads(Path(harness.paths["predictions"]).read_text(encoding="utf-8"))
    assert [p["id"] for p in stored["predictions"]] == ["p-primary"]


def test_n1c_scheduler_hold_with_pending_row_is_rescored(harness, monkeypatch):
    dpe.write_scheduler_hold("tick timed out")
    _insert(harness.db, "mirror_retraction_stamp", _DAY, _RETRACT)
    monkeypatch.setattr(_CLOSE, _boom)
    harness.scored = 0
    harness.scheduler._tick()
    assert harness.scored == 1


def test_m4a_retraction_without_prediction_id_is_dead_lettered(harness):
    event_id = _insert(harness.db, "mirror_retraction_stamp", _DAY, {"netuid": 3})
    preds = harness.paths["predictions"]
    with CouncilLedgerWriter(harness.db) as writer:
        summary = ob.drain_outbox_events(writer, today_utc=_DAY, predictions_path=preds)
    done_at, last_error = _row(harness.db, event_id)
    assert done_at is not None
    assert last_error.startswith("dead_letter:missing_prediction_id")
    assert summary["pending"] == 0


@pytest.mark.parametrize(
    ("failing_append", "error_text"),
    [
        (lambda _p, **_k: _refuse(pstore.PersistReason.SCHEMA_INVALID), "schema_invalid"),
        (_boom, "disk full"),
    ],
    ids=["m4b_transient_refusal", "m4c_drain_exception"],
)
def test_m4_transient_failure_never_dead_letters(harness, monkeypatch, failing_append, error_text):
    event_id = _insert(harness.db, "mirror_prediction_primary", _DAY, _pred("p-retry"))
    preds = harness.paths["predictions"]
    with CouncilLedgerWriter(harness.db) as writer:
        with monkeypatch.context() as broken:
            broken.setattr(_APPEND, failing_append)
            for _ in range(10):
                summary = ob.drain_outbox_events(writer, today_utc=_DAY, predictions_path=preds)
        done_at, last_error = _row(harness.db, event_id)
        assert done_at is None
        assert error_text in last_error.lower()
        assert (summary["pending"], summary["stuck"]) == (1, True)
        ob.drain_outbox_events(writer, today_utc=_DAY, predictions_path=preds)
    assert _row(harness.db, event_id)[0] is not None
    stored = json.loads(Path(preds).read_text(encoding="utf-8"))
    assert [p["id"] for p in stored["predictions"]] == ["p-retry"]
