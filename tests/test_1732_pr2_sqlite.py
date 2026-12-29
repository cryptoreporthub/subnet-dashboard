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

    import internal.store.db as store_db
    import internal.store.query as query

    in_tx_at_exit: list[bool] = []
    write_cm = sql.write_conn

    @contextmanager
    def wrapped(p):
        with write_cm(p) as conn:
            try:
                yield conn
            finally:
                in_tx_at_exit.append(bool(conn.in_transaction))

    monkeypatch.setattr(sql, "write_conn", wrapped)
    monkeypatch.setattr(query, "write_conn", wrapped)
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
    assert getattr(query, "create_tables", None) is None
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

    from fetchers._sqlite import db_conn

    with db_conn(cc.VOLUME_DB_PATH) as conn:
        conn.execute(
            """
            CREATE TRIGGER boom_insert BEFORE INSERT ON pool_snapshots
            BEGIN
                SELECT RAISE(ABORT, 'write boom');
            END
            """
        )
        conn.commit()
    with pytest.raises(sqlite3.IntegrityError, match="write boom"):
        cc.ChainClient(init_volume_db=False)._store_pool_snapshot(1, 1.0, 2.0)

    pooled = get_connection(cc.VOLUME_DB_PATH)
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


class Boom(BaseException):
    pass


def test_12_write_conn_baseexception_does_not_persist_and_next_write_works(tmp_path):
    from fetchers._sqlite import db_conn, write_conn

    path = str(tmp_path / "be.db")
    with db_conn(path) as conn:
        conn.execute("CREATE TABLE t (id INTEGER)")
        conn.commit()
    with pytest.raises(Boom):
        with write_conn(path) as conn:
            conn.execute("INSERT INTO t VALUES (1)")
            raise Boom()
    with db_conn(path) as conn:
        n = conn.execute("SELECT COUNT(*) FROM t").fetchone()[0]
    assert n == 0
    with write_conn(path) as conn:
        conn.execute("INSERT INTO t VALUES (2)")
    with db_conn(path) as conn:
        rows = [r[0] for r in conn.execute("SELECT id FROM t").fetchall()]
    assert rows == [2]


def test_13_ensure_schema_apply_raise_does_not_land_on_next_write_conn(tmp_path):
    from fetchers._sqlite import db_conn, ensure_schema, write_conn

    path = str(tmp_path / "schema.db")

    def apply(conn):
        conn.execute("CREATE TABLE t (id INTEGER)")
        conn.execute("INSERT INTO t VALUES (1)")
        raise RuntimeError("apply boom")

    with pytest.raises(RuntimeError, match="apply boom"):
        ensure_schema(path, apply)
    with write_conn(path) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS t (id INTEGER)")
        conn.execute("INSERT INTO t VALUES (2)")
    with db_conn(path) as conn:
        rows = [r[0] for r in conn.execute("SELECT id FROM t").fetchall()]
    assert rows == [2]


def test_14_db_conn_baseexception_does_not_persist_and_later_commit_does_not_resurrect(tmp_path):
    from fetchers._sqlite import db_conn

    path = str(tmp_path / "be_db.db")
    with db_conn(path) as conn:
        conn.execute("CREATE TABLE t (id INTEGER)")
        conn.commit()
    with pytest.raises(Boom):
        with db_conn(path) as conn:
            conn.execute("INSERT INTO t VALUES (1)")
            raise Boom()
    with db_conn(path) as conn:
        conn.commit()
        n = conn.execute("SELECT COUNT(*) FROM t").fetchone()[0]
    assert n == 0


def _wal_race_worker(args):
    db_path, barrier = args
    import time
    from fetchers._sqlite import ensure_schema, write_conn
    while time.perf_counter() < barrier:
        pass
    ensure_schema(db_path, lambda c: c.execute("CREATE TABLE IF NOT EXISTS t (id INTEGER PRIMARY KEY)"))
    with write_conn(db_path) as conn:
        conn.execute("INSERT INTO t DEFAULT VALUES")
    return True


def test_15_two_processes_opening_fresh_wal_db_simultaneously_never_lock(tmp_path):
    import multiprocessing
    import time

    ctx = multiprocessing.get_context("spawn")
    for i in range(12):
        db_path = str(tmp_path / f"fresh_{i}.db")
        barrier = time.perf_counter() + 0.08
        with ctx.Pool(2) as pool:
            results = pool.map(_wal_race_worker, [(db_path, barrier), (db_path, barrier)])
        assert results == [True, True]


def test_16_enable_wal_retries_locked_and_closes_conn_on_fatal_error(tmp_path, monkeypatch):
    import sqlite3
    from fetchers import _sqlite

    class _FlakyConn:
        def __init__(self, fail_times):
            self.fail_times = fail_times
            self.calls = 0
            self.closed = False

        def execute(self, sql):
            if sql == "PRAGMA journal_mode":
                class _Cur:
                    def fetchone(self): return ("delete",)
                return _Cur()
            if sql == "PRAGMA journal_mode=WAL":
                self.calls += 1
                if self.calls <= self.fail_times:
                    raise sqlite3.OperationalError("database is locked")
            return None

        def close(self):
            self.closed = True

    monkeypatch.setattr(_sqlite.time, "sleep", lambda _: None)
    flaky = _FlakyConn(fail_times=2)
    _sqlite._enable_wal(flaky)
    assert flaky.calls == 3

    fatal = _FlakyConn(fail_times=99)
    monkeypatch.setattr(_sqlite.sqlite3, "connect", lambda *a, **k: fatal)
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        _sqlite.get_connection(str(tmp_path / "always_locked.db"))
    assert fatal.closed is True
