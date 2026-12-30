"""Shared WAL SQLite connection per DB path (§31-8)."""

from __future__ import annotations

import os
import random
import sqlite3
import threading
import time
from contextlib import contextmanager
from typing import Callable, Iterator

_meta_lock = threading.Lock()
_locks: dict[str, threading.Lock] = {}
_conns: dict[str, sqlite3.Connection] = {}
_schema_ready: set[str] = set()
_WAL_RETRIES = 8


def _norm_path(path: str) -> str:
    return path if path == ":memory:" else os.path.abspath(path)


def _lock_for(path: str) -> threading.Lock:
    # ponytail: non-reentrant per-path lock; nested same-path write_conn/db_conn deadlocks; upgrade to RLock only if a nested caller appears
    key = _norm_path(path)
    with _meta_lock:
        lock = _locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _locks[key] = lock
        return lock


def _enable_wal(conn: sqlite3.Connection) -> None:
    """Switch to WAL mode, retrying the SHARED->EXCLUSIVE race on fresh DBs."""
    for attempt in range(_WAL_RETRIES):
        try:
            row = conn.execute("PRAGMA journal_mode").fetchone()
            if not row or str(row[0]).lower() != "wal":
                conn.execute("PRAGMA journal_mode=WAL")
            return
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if ("locked" not in msg and "busy" not in msg) or attempt == _WAL_RETRIES - 1:
                raise
            time.sleep(0.01 * (2 ** min(attempt, 4)) + random.uniform(0.0, 0.01))


def get_connection(path: str) -> sqlite3.Connection:
    """Return a reused connection for ``path`` (caller holds per-path lock)."""
    key = _norm_path(path)
    conn = _conns.get(key)
    if conn is None:
        conn = sqlite3.connect(key, timeout=10, check_same_thread=False)
        try:
            conn.execute("PRAGMA busy_timeout=10000")
            _enable_wal(conn)
        except BaseException:
            conn.close()
            raise
        _conns[key] = conn
    return conn


def ensure_schema(path: str, apply: Callable[[sqlite3.Connection], None]) -> None:
    """Run ``apply`` once per path, outside any write transaction."""
    key = _norm_path(path)
    with _meta_lock:
        if key in _schema_ready:
            return
    lock = _lock_for(key)
    with lock:
        with _meta_lock:
            if key in _schema_ready:
                return
        conn = get_connection(key)
        try:
            apply(conn)
            if conn.in_transaction:
                conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
        with _meta_lock:
            _schema_ready.add(key)


@contextmanager
def db_conn(path: str) -> Iterator[sqlite3.Connection]:
    key = _norm_path(path)
    lock = _lock_for(key)
    with lock:
        conn = get_connection(key)
        try:
            yield conn
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise


@contextmanager
def write_conn(path: str) -> Iterator[sqlite3.Connection]:
    key = _norm_path(path)
    lock = _lock_for(key)
    with lock:
        conn = get_connection(key)
        prev = conn.isolation_level
        conn.isolation_level = None
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.isolation_level = prev
