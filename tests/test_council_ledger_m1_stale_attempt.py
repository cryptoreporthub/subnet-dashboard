"""M1: an attempt left 'started' long after it began is flagged in ledger health."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

import internal.owner_guard as og
from internal.council_ledger.store import CouncilLedgerReader, CouncilLedgerWriter
from tests.test_council_ledger_r4_1751 import _arm_ledger


@pytest.fixture(autouse=True)
def _release_owner():
    yield
    og.reset_owner_guard_for_tests()


def _insert_attempt(
    db: str, started: datetime, outcome: str, finished: str | None, attempt_id: str = "att-1"
) -> None:
    conn = sqlite3.connect(db)
    try:
        conn.execute(
            """
            INSERT INTO build_attempts(
              attempt_id, pick_date_utc, started_at, outcome, finished_at,
              feed_source_raw, snapshot_status, snapshot_degraded
            ) VALUES (?, '2026-12-23', ?, ?, ?, 'live', 'ok', 0)
            """,
            (attempt_id, started.isoformat().replace("+00:00", "Z"), outcome, finished),
        )
        conn.commit()
    finally:
        conn.close()


def test_attempt_started_hours_ago_without_finish_is_flagged(tmp_path, monkeypatch):
    _, db = _arm_ledger(tmp_path, monkeypatch)
    with CouncilLedgerWriter(db):
        pass
    _insert_attempt(db, datetime.now(timezone.utc) - timedelta(hours=5), "started", None)

    snap = CouncilLedgerReader(db).ledger_health_snapshot()

    assert snap["attempt_stale"] is True


def test_recent_started_attempt_is_not_flagged(tmp_path, monkeypatch):
    _, db = _arm_ledger(tmp_path, monkeypatch)
    with CouncilLedgerWriter(db):
        pass
    _insert_attempt(db, datetime.now(timezone.utc) - timedelta(minutes=5), "started", None)

    snap = CouncilLedgerReader(db).ledger_health_snapshot()

    assert snap["attempt_stale"] is False


def test_stuck_attempt_stays_flagged_after_a_newer_attempt_finishes(tmp_path, monkeypatch):
    _, db = _arm_ledger(tmp_path, monkeypatch)
    with CouncilLedgerWriter(db):
        pass
    now = datetime.now(timezone.utc)
    _insert_attempt(db, now - timedelta(hours=5), "started", None, attempt_id="att-crash")
    _insert_attempt(
        db,
        now - timedelta(minutes=10),
        "committed",
        (now - timedelta(minutes=5)).isoformat().replace("+00:00", "Z"),
        attempt_id="att-retry",
    )

    snap = CouncilLedgerReader(db).ledger_health_snapshot()

    assert snap["attempt_stale"] is True


def test_old_stuck_attempt_outside_recent_window_is_not_flagged(tmp_path, monkeypatch):
    _, db = _arm_ledger(tmp_path, monkeypatch)
    with CouncilLedgerWriter(db):
        pass
    _insert_attempt(db, datetime.now(timezone.utc) - timedelta(hours=30), "started", None)

    snap = CouncilLedgerReader(db).ledger_health_snapshot()

    assert snap["attempt_stale"] is False


def test_crash_is_flagged_while_a_newer_retry_is_still_running(tmp_path, monkeypatch):
    _, db = _arm_ledger(tmp_path, monkeypatch)
    with CouncilLedgerWriter(db):
        pass
    now = datetime.now(timezone.utc)
    _insert_attempt(db, now - timedelta(hours=5), "started", None, attempt_id="att-crash")
    _insert_attempt(db, now - timedelta(minutes=1), "started", None, attempt_id="att-retry")

    snap = CouncilLedgerReader(db).ledger_health_snapshot()

    assert snap["attempt_stale"] is True
