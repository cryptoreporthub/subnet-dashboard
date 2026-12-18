"""PR-A council ledger: schema, indexes, reader/writer guards (tests 1-4, 8-9, 14b-14c, 14g)."""

from __future__ import annotations

import ast
import sqlite3
from pathlib import Path
from unittest import mock

import pytest

import internal.owner_guard as og
from fetchers import _sqlite as fetchers_sqlite
from internal.council_ledger.store import (
    CouncilLedgerReader,
    CouncilLedgerWriter,
    LedgerTransactionError,
    LedgerWriteRefused,
    migrate,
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


def _writer(db: str) -> CouncilLedgerWriter:
    return CouncilLedgerWriter(db)


def test_council_db_schema_strict_wal(ledger_db):
    migrate(ledger_db)
    conn = sqlite3.connect(ledger_db)
    tables = {
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    }
    expected = {
        "schema_migrations",
        "build_attempts",
        "builds",
        "daily_decisions",
        "predictions",
        "scored_rows",
        "scored_row_inputs",
        "scored_row_signals",
        "daily_outcomes",
        "expert_ic",
        "outbox_events",
    }
    assert expected <= tables
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    for name in expected:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone()
        assert row and "STRICT" in row[0]
    writer = _writer(ledger_db)
    assert writer.connection_foreign_keys() == 1
    writer.close()
    conn.execute("PRAGMA foreign_keys=ON")
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_day_primary_unique(ledger_db):
    w = _writer(ledger_db)
    day = "2026-12-01"
    w.commit_published_long(
        attempt_id="a1",
        pick_date_utc=day,
        as_of="2026-12-01T00:15:00Z",
        netuid=1,
        prediction_id="p1",
    )
    w.commit_data_hold(
        attempt_id="a2", pick_date_utc=day, as_of="2026-12-01T00:20:00Z"
    )
    dec = CouncilLedgerReader(ledger_db).get_daily_decision(day)
    assert dec is not None
    with pytest.raises(sqlite3.IntegrityError):
        w.insert_pending_prediction(
            prediction_id="p-dup",
            pick_date_utc=day,
            decision_seq=dec.seq,
            netuid=2,
            kind="primary",
            horizon_type="day",
        )
    w.close()


def test_pending_nonday_unique(ledger_db):
    w = _writer(ledger_db)
    day = "2026-12-02"
    w.commit_data_hold(attempt_id="h1", pick_date_utc=day, as_of="2026-12-02T00:15:00Z")
    dec = CouncilLedgerReader(ledger_db).get_daily_decision(day)
    w.insert_pending_prediction(
        prediction_id="hour1",
        pick_date_utc=day,
        decision_seq=dec.seq,
        netuid=5,
        kind="primary",
        horizon_type="hour",
    )
    with pytest.raises(sqlite3.IntegrityError):
        w.insert_pending_prediction(
            prediction_id="hour2",
            pick_date_utc=day,
            decision_seq=dec.seq,
            netuid=5,
            kind="primary",
            horizon_type="hour",
        )
    conn = sqlite3.connect(ledger_db)
    conn.execute(
        """
        UPDATE predictions SET status = 'resolved' WHERE prediction_id = 'hour1'
        """
    )
    conn.commit()
    w.insert_pending_prediction(
        prediction_id="hour3",
        pick_date_utc=day,
        decision_seq=dec.seq,
        netuid=5,
        kind="primary",
        horizon_type="hour",
    )
    w.close()


def test_decisions_append_only(ledger_db):
    source = Path("internal/council_ledger/store.py").read_text(encoding="utf-8")
    assert "DELETE FROM daily_decisions" not in source
    updates = [
        line
        for line in source.splitlines()
        if "daily_decisions" in line and "UPDATE" in line and "retracted_at" in line
    ]
    assert len(updates) == 1
    w = _writer(ledger_db)
    day = "2026-12-03"
    w.commit_published_long(
        attempt_id="b1",
        pick_date_utc=day,
        as_of="2026-12-03T00:15:00Z",
        netuid=3,
        prediction_id="pred1",
    )
    w.commit_data_hold(attempt_id="b2", pick_date_utc=day, as_of="2026-12-03T01:00:00Z")
    r = CouncilLedgerReader(ledger_db)
    latest = r.get_daily_decision(day)
    assert latest and latest.seq == 2
    w.close()


def test_writer_refuses_without_owner(ledger_db, monkeypatch):
    monkeypatch.delenv("OWNER_GUARD_SKIP", raising=False)
    og.reset_owner_guard_for_tests()
    with mock.patch("internal.council_ledger.store.owner_guard_reason", return_value="blocked"):
        with pytest.raises(LedgerWriteRefused):
            CouncilLedgerWriter(ledger_db)


def test_reader_missing_db_does_not_create(tmp_path):
    missing = str(tmp_path / "nope.db")
    with pytest.raises(FileNotFoundError):
        CouncilLedgerReader(missing)


def test_reader_is_read_only(ledger_db):
    migrate(ledger_db)
    reader = CouncilLedgerReader(ledger_db)
    conn = reader._conn()
    with pytest.raises(sqlite3.OperationalError):
        conn.execute("INSERT INTO schema_migrations(version, applied_at) VALUES (9, 'x')")
    conn.close()


def test_foreign_keys_on_in_ledger_connection_only(ledger_db, tmp_path):
    other = str(tmp_path / "other.db")
    migrate(other)
    w = _writer(ledger_db)
    assert w.connection_foreign_keys() == 1
    w.close()
    conn_other = sqlite3.connect(other)
    assert conn_other.execute("PRAGMA foreign_keys").fetchone()[0] == 0
    shared = fetchers_sqlite.get_connection(other)
    assert shared.execute("PRAGMA foreign_keys").fetchone()[0] == 0


def test_writer_refuses_open_transaction(ledger_db):
    w = _writer(ledger_db)
    w._conn.execute("BEGIN")
    assert w.in_transaction()
    with pytest.raises(LedgerTransactionError):
        w._ensure_idle_transaction()
    w._conn.rollback()
    store_source = Path("internal/council_ledger/store.py").read_text(encoding="utf-8")
    assert "fetchers._sqlite" not in store_source
    pkg_tree = ast.parse(
        Path("internal/council_ledger/__init__.py").read_text(encoding="utf-8")
    )
    for node in ast.walk(pkg_tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert "fetchers" not in alias.name
        if isinstance(node, ast.ImportFrom):
            assert node.module is None or not node.module.startswith("fetchers")
    w.close()


def test_attempt_started_row_survives_crash(ledger_db, monkeypatch):
    w = _writer(ledger_db)
    real_execute = w._conn.execute

    def _fail_on_build(sql: str, *args, **kwargs):
        if "INSERT INTO builds" in sql:
            raise sqlite3.OperationalError("simulated_build_fail")
        return real_execute(sql, *args, **kwargs)

    monkeypatch.setattr(w._conn, "execute", _fail_on_build)
    with pytest.raises(sqlite3.OperationalError):
        w.commit_published_long(
            attempt_id="crash1",
            pick_date_utc="2026-12-04",
            as_of="2026-12-04T00:15:00Z",
            netuid=1,
            prediction_id="pred-crash",
        )
    row = sqlite3.connect(ledger_db).execute(
        "SELECT outcome, error FROM build_attempts WHERE attempt_id='crash1'"
    ).fetchone()
    assert row[0] == "error"
    assert "simulated_build_fail" in row[1]
    w.close()