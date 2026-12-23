"""#1757: M4 outbox failure classification and N1 same-day retry on any pending row.

The M4b, M4c, N1c-hold and N1d tests are guards: they pass before the fix.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

import internal.owner_guard as og
from internal.council import daily_pick_engine as dpe
from internal.council_ledger.outbox import drain_outbox_events, reset_outbox_drain_state_for_tests
from internal.council_ledger.store import CouncilLedgerWriter
from internal.learning.predictions_store import (
    PersistOutcome,
    PersistReason,
    PersistResult,
    append_prediction_result,
)
from tests.council_ledger_test_isolation import isolate_ledger_data_paths
from tests.test_council_ledger_pr1751_readiness_drain import _DAY, _RETRY_S, _STALE_ROW, _Harness

_PAST_DAY = "2026-12-19"
_SLOT_S = 86_000.0
_APPEND = "internal.council_ledger.outbox.append_prediction_result"


@pytest.fixture
def ledger_env(tmp_path, monkeypatch):
    monkeypatch.setenv("OWNER_GUARD_SKIP", "1")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    paths = isolate_ledger_data_paths(tmp_path, monkeypatch)
    og.reset_owner_guard_for_tests()
    assert og.try_acquire_write_owner_lock()[0]
    reset_outbox_drain_state_for_tests()
    yield str(tmp_path / "council.db"), paths["predictions"]
    og.reset_owner_guard_for_tests()


@pytest.fixture
def harness(tmp_path, monkeypatch):
    reset_outbox_drain_state_for_tests()
    yield _Harness(tmp_path, monkeypatch)
    og.reset_owner_guard_for_tests()


def _insert(db: str, kind: str, day: str, payload: dict) -> str:
    with CouncilLedgerWriter(db) as writer:
        return writer._insert_outbox_event(
            pick_date_utc=day, kind=kind, payload={"pick_date_utc": day, **payload}
        )


def _row(db: str, event_id: str) -> tuple:
    conn = sqlite3.connect(db)
    try:
        return conn.execute(
            "SELECT done_at, last_error FROM outbox_events WHERE event_id = ?", (event_id,)
        ).fetchone()
    finally:
        conn.close()


def _prediction(pred_id: str, day: str, **extra) -> dict:
    return {
        "prediction": {
            "id": pred_id,
            "netuid": 3,
            "horizon_type": "day",
            "pick_date": day,
            "status": "pending",
            **extra,
        }
    }


def _refuse(reason: PersistReason):
    def _append(_prediction, **_kwargs):
        return PersistResult(PersistOutcome.REFUSED, reason)

    return _append


def _fail_retraction_close(monkeypatch) -> None:
    def _boom(*_args, **_kwargs):
        raise OSError("portfolios locked")

    monkeypatch.setattr("internal.judges.portfolios.close_open_positions_for_retracted", _boom)


def test_n1a_pending_shadow_row_for_today_retries_soon(harness, monkeypatch):
    harness.seed(dict(_STALE_ROW))
    event_id = _insert(
        harness.db, "mirror_prediction_shadow", _DAY, _prediction("p-shadow", _DAY, shadow=True)
    )
    refuse = _refuse(PersistReason.UNREADABLE)
    monkeypatch.setattr(
        _APPEND,
        lambda pred, **kw: (
            refuse(pred) if pred["id"] == "p-shadow" else append_prediction_result(pred, **kw)
        ),
    )

    harness.scheduler._tick()

    assert _row(harness.db, event_id)[0] is None
    assert harness.delays == [_RETRY_S]


def test_n1b_pending_retraction_row_for_today_retries_soon(harness, monkeypatch):
    harness.seed(dict(_STALE_ROW))
    event_id = _insert(
        harness.db, "mirror_retraction_stamp", _DAY, {"prediction_id": "p-gone", "netuid": 3}
    )
    _fail_retraction_close(monkeypatch)

    harness.scheduler._tick()

    assert _row(harness.db, event_id)[0] is None
    assert harness.delays == [_RETRY_S]


def test_n1c_pending_primary_row_with_ready_pick_is_drain_only(harness):
    harness.seed(dict(_STALE_ROW))
    event_id = _insert(
        harness.db, "mirror_prediction_primary", _DAY, _prediction("p-primary", _DAY)
    )
    rows = harness.build_rows()

    harness.scheduler._tick()

    assert (harness.scored, harness.prewarmed) == (0, 0)
    assert harness.build_rows() == rows
    assert _row(harness.db, event_id)[0] is not None
    stored = json.loads(Path(harness.paths["predictions"]).read_text(encoding="utf-8"))
    assert [p["id"] for p in stored["predictions"]] == ["p-primary"]


def test_n1c_scheduler_hold_with_pending_row_is_rescored(harness, monkeypatch):
    dpe.write_scheduler_hold("tick timed out")
    _insert(harness.db, "mirror_retraction_stamp", _DAY, {"prediction_id": "p-gone", "netuid": 3})
    _fail_retraction_close(monkeypatch)
    harness.scored = 0

    harness.scheduler._tick()

    assert harness.scored == 1


def test_n1d_pending_row_for_past_date_does_not_hold_todays_retry(harness, monkeypatch):
    event_id = _insert(
        harness.db, "mirror_retraction_stamp", _PAST_DAY, {"prediction_id": "p-gone", "netuid": 3}
    )
    _fail_retraction_close(monkeypatch)

    harness.scheduler._tick()

    assert _row(harness.db, event_id)[0] is None
    assert harness.delays == [_SLOT_S]


def test_m4a_retraction_without_prediction_id_is_dead_lettered(ledger_env):
    db, preds = ledger_env
    event_id = _insert(db, "mirror_retraction_stamp", _DAY, {"netuid": 3})

    with CouncilLedgerWriter(db) as writer:
        summary = drain_outbox_events(writer, today_utc=_DAY, predictions_path=preds)

    done_at, last_error = _row(db, event_id)
    assert done_at is not None
    assert last_error.startswith("dead_letter:missing_prediction_id")
    assert summary["pending"] == 0


def _drain_ten_times_then_recover(db, preds, monkeypatch, failing_append, error_text) -> None:
    event_id = _insert(db, "mirror_prediction_primary", _DAY, _prediction("p-retry", _DAY))
    with CouncilLedgerWriter(db) as writer:
        with monkeypatch.context() as broken:
            broken.setattr(_APPEND, failing_append)
            for _ in range(10):
                summary = drain_outbox_events(writer, today_utc=_DAY, predictions_path=preds)

        done_at, last_error = _row(db, event_id)
        assert done_at is None
        assert error_text in last_error.lower()
        assert (summary["pending"], summary["stuck"]) == (1, True)

        drain_outbox_events(writer, today_utc=_DAY, predictions_path=preds)

    assert _row(db, event_id)[0] is not None
    stored = json.loads(Path(preds).read_text(encoding="utf-8"))
    assert [p["id"] for p in stored["predictions"]] == ["p-retry"]


def test_m4b_transient_refusal_is_never_dead_lettered(ledger_env, monkeypatch):
    db, preds = ledger_env
    _drain_ten_times_then_recover(
        db, preds, monkeypatch, _refuse(PersistReason.SCHEMA_INVALID), "schema_invalid"
    )


def test_m4c_drain_exception_is_never_dead_lettered(ledger_env, monkeypatch):
    def _raise(_prediction, **_kwargs):
        raise OSError("disk full")

    db, preds = ledger_env
    _drain_ten_times_then_recover(db, preds, monkeypatch, _raise, "disk full")
