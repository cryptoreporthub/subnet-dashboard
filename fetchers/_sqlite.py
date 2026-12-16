"""Shared WAL SQLite connection per DB path (§31-8)."""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from typing import Callable, Iterator

_meta_lock = threading.Lock()
_locks: dict[str, threading.Lock] = {}
_conns: dict[str, sqlite3.Connection] = {}
_schema_ready: set[str] = set()


def _lock_for(path: str) -> threading.Lock:
    # ponytail: non-reentrant per-path lock; nested same-path write_conn/db_conn deadlocks; upgrade to RLock only if a nested caller appears
    with _meta_lock:
        lock = _locks.get(path)
        if lock is None:
            lock = threading.Lock()
            _locks[path] = lock
        return lock


def get_connection(path: str) -> sqlite3.Connection:
    """Return a reused connection for ``path`` (caller holds per-path lock)."""
    conn = _conns.get(path)
    if conn is None:
        conn = sqlite3.connect(path, timeout=10, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=10000")
        _conns[path] = conn
    return conn


def ensure_schema(path: str, apply: Callable[[sqlite3.Connection], None]) -> None:
    """Run ``apply`` once per path, outside any write transaction."""
    with _meta_lock:
        if path in _schema_ready:
            return
    lock = _lock_for(path)
    with lock:
        with _meta_lock:
            if path in _schema_ready:
                return
        conn = get_connection(path)
        try:
            apply(conn)
            if conn.in_transaction:
                conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
        with _meta_lock:
            _schema_ready.add(path)


@contextmanager
def db_conn(path: str) -> Iterator[sqlite3.Connection]:
    lock = _lock_for(path)
    with lock:
        conn = get_connection(path)
        try:
            yield conn
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise


@contextmanager
def write_conn(path: str) -> Iterator[sqlite3.Connection]:
    lock = _lock_for(path)
    with lock:
        conn = get_connection(path)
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
