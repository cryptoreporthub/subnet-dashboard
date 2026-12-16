"""#1732 PR 2: SQLite transaction and connection behavior (tests 7-11)."""

from __future__ import annotations

import multiprocessing
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

import pytest


def _rmw_counter(path: str) -> None:
    import time

    from fetchers import _sqlite as sql

    cm = getattr(sql, "write_conn", sql.db_conn)
    with cm(path) as conn:
        n = int(conn.execute("SELECT n FROM counter").fetchone()[0])
        time.sleep(0.4)
        conn.execute("UPDATE counter SET n = ?", (n + 1,))
        if getattr(sql, "write_conn", None) is None:
            conn.commit()


def test_7_db_conn_exception_does_not_commit_later(tmp_path):
    from fetchers._sqlite import db_conn

    path = str(tmp_path / "b1.db")
    with db_conn(path) as conn:
        conn.execute("CREATE TABLE t (id INTEGER)")
        conn.commit()
    with pytest.raises(RuntimeError, match="boom"):
        with db_conn(path) as conn:
            conn.execute("INSERT INTO t VALUES (1)")
            raise RuntimeError("boom")
    with db_conn(path) as conn:
        conn.commit()
        n = conn.execute("SELECT COUNT(*) FROM t").fetchone()[0]
    assert n == 0


def test_8_upsert_inside_write_conn_stays_in_transaction(tmp_path, monkeypatch):
    from fetchers import _sqlite as sql
    from internal.store.db import create_tables, db_conn
    from internal.store.query import upsert_trail_row

    path = str(tmp_path / "store.db")
    with db_conn(path) as conn:
        create_tables(conn)

    import internal.store.query as query

    schema_calls: list[int] = []
    real_create = query.create_tables

    def spy_create(conn):
        schema_calls.append(1)
        return real_create(conn)

    monkeypatch.setattr(query, "create_tables", spy_create)

    in_tx_at_exit: list[bool] = []
    write_cm = getattr(sql, "write_conn", None)
    if write_cm is not None:

        @contextmanager
        def wrapped(p):
            with write_cm(p) as conn:
                try:
                    yield conn
                finally:
                    in_tx_at_exit.append(bool(conn.in_transaction))

        monkeypatch.setattr(sql, "write_conn", wrapped)
        import internal.store.db as store_db

        if getattr(query, "write_conn", None) is not None:
            monkeypatch.setattr(query, "write_conn", wrapped)
        if getattr(store_db, "write_conn", None) is not None:
            monkeypatch.setattr(store_db, "write_conn", wrapped)

    upsert_trail_row(
        {
            "id": "tr_1732",
            "created_at": "2026-01-01T00:00:00Z",
            "decision_type": "decision",
            "decision": {},
            "signals": [],
            "subnet": "Alpha",
            "netuid": 1,
        },
        db_path=path,
    )
    assert schema_calls == []
    if write_cm is not None:
        assert in_tx_at_exit == [True]


def test_9_two_processes_write_conn_rmw_both_land(tmp_path):
    from fetchers._sqlite import db_conn

    path = str(tmp_path / "counter.db")
    with db_conn(path) as conn:
        conn.execute("CREATE TABLE counter (n INTEGER)")
        conn.execute("INSERT INTO counter VALUES (0)")
        conn.commit()

    ctx = multiprocessing.get_context("spawn")
    workers = [
        ctx.Process(target=_rmw_counter, args=(path,))
        for _ in range(2)
    ]
    for proc in workers:
        proc.start()
    for proc in workers:
        proc.join(timeout=30)
        assert proc.exitcode == 0

    with db_conn(path) as conn:
        n = int(conn.execute("SELECT n FROM counter").fetchone()[0])
    assert n == 2


def test_10_bare_volume_db_inits_wal_and_write_error_rolls_back(tmp_path, monkeypatch):
    import internal.chain_client as cc
    from fetchers._sqlite import get_connection

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cc, "VOLUME_DB_PATH", "volume_cache.db")
    cc._init_volume_db()
    assert Path("volume_cache.db").exists()

    conn = sqlite3.connect("volume_cache.db")
    try:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    finally:
        conn.close()
    assert str(mode).lower() == "wal"

    real_execute = sqlite3.Connection.execute

    def boom(self, sql, *args, **kwargs):
        if isinstance(sql, str) and "INSERT OR REPLACE INTO pool_snapshots" in sql:
            real_execute(self, sql, *args, **kwargs)
            raise RuntimeError("write boom")
        return real_execute(self, sql, *args, **kwargs)

    monkeypatch.setattr(sqlite3.Connection, "execute", boom)
    with pytest.raises(RuntimeError, match="write boom"):
        cc.ChainClient(init_volume_db=False)._store_pool_snapshot(1, 1.0, 2.0)

    pooled = get_connection(os.path.abspath("volume_cache.db"))
    assert pooled.in_transaction is False
    check = sqlite3.connect("volume_cache.db")
    try:
        n = check.execute("SELECT COUNT(*) FROM pool_snapshots").fetchone()[0]
    finally:
        check.close()
    assert n == 0


def test_11_self_learning_reads_leave_no_open_connection(tmp_path, monkeypatch):
    from message_intel.models import Database
    from message_intel.self_learning import SelfLearning

    db_path = str(tmp_path / "message_intel.db")
    db = Database(db_path)
    opened: list[sqlite3.Connection] = []
    real_connect = sqlite3.connect

    def spy(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        if args and os.path.abspath(str(args[0])) == os.path.abspath(db_path):
            opened.append(conn)
        return conn

    monkeypatch.setattr("message_intel.models.sqlite3.connect", spy)
    sl = SelfLearning(db=db)
    sl.update_author_reliability()
    sl.discover_patterns()
    assert opened
    for conn in opened:
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")
