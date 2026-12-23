"""M1: an attempt left 'started' long after it began is flagged in ledger health."""

from __future__ import annotations

import contextlib
import sqlite3
import time
from datetime import datetime, timedelta, timezone

import pytest

import internal.owner_guard as og
from internal.council_ledger.store import CouncilLedgerReader, CouncilLedgerWriter
from tests.test_council_ledger_r4_1751 import _arm_ledger


@pytest.fixture
def ledger_db(tmp_path, monkeypatch):
    _, db = _arm_ledger(tmp_path, monkeypatch)
    with CouncilLedgerWriter(db):
        pass
    yield db
    og.reset_owner_guard_for_tests()


def _insert_attempt(db: str, started_iso: str, outcome: str, finished: str | None, aid: str) -> None:
    with contextlib.closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "INSERT INTO build_attempts(attempt_id, pick_date_utc, started_at, outcome, finished_at,"
            " feed_source_raw, snapshot_status, snapshot_degraded)"
            " VALUES (?, '2026-12-23', ?, ?, ?, 'live', 'ok', 0)",
            (aid, started_iso, outcome, finished),
        )
        conn.commit()


@pytest.mark.parametrize(
    ("attempts", "expected_stale"),
    [
        pytest.param([(-300, "started", None)], True, id="started_5h_ago"),
        pytest.param([(-5, "started", None)], False, id="started_5m_ago"),
        pytest.param([(-300, "started", None), (-10, "committed", -5)], False, id="recovered_by_commit"),
        pytest.param([(-1800, "started", None)], True, id="started_30h_ago"),
        pytest.param([(-300, "started", None), (-1, "started", None)], True, id="stale_with_running_retry"),
    ],
)
def test_attempt_stale_detection(ledger_db, attempts, expected_stale):
    now = datetime.now(timezone.utc)
    def _iso(mins: int) -> str:
        return (now + timedelta(minutes=mins)).isoformat().replace("+00:00", "Z")
    for idx, (start_m, outcome, fin_m) in enumerate(attempts, start=1):
        _insert_attempt(ledger_db, _iso(start_m), outcome, _iso(fin_m) if fin_m is not None else None, f"att-{idx}")
    assert CouncilLedgerReader(ledger_db).ledger_health_snapshot()["attempt_stale"] is expected_stale


def test_naive_started_at_is_read_as_utc(ledger_db, monkeypatch):
    # Etc/GMT-8 is UTC+8 (the POSIX sign is inverted). A local-time reading of a
    # 1h-old naive value would then give a 9h age and flip the flag to True.
    monkeypatch.setenv("TZ", "Etc/GMT-8")
    time.tzset()
    try:
        naive = (datetime.now(timezone.utc) - timedelta(hours=1)).replace(tzinfo=None).isoformat()
        _insert_attempt(ledger_db, naive, "started", None, "att-naive")
        assert CouncilLedgerReader(ledger_db).ledger_health_snapshot()["attempt_stale"] is False
    finally:
        monkeypatch.undo()
        time.tzset()


@pytest.mark.parametrize(
    ("minutes_ago", "expected_stale"),
    [
        pytest.param(119, False, id="just_under_2h"),
        pytest.param(121, True, id="just_over_2h"),
    ],
)
def test_attempt_stale_two_hour_boundary(
    ledger_db,
    minutes_ago,
    expected_stale,
):
    started = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    iso = started.isoformat().replace("+00:00", "Z")
    _insert_attempt(ledger_db, iso, "started", None, "att-boundary")
    snap = CouncilLedgerReader(ledger_db).ledger_health_snapshot()
    assert snap["attempt_stale"] is expected_stale
