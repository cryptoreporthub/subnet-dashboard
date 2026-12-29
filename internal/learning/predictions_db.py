"""Row store behind ``predictions_store`` (#1538): one SQLite row per prediction.

``body`` is the row's JSON. The other columns only find rows without parsing every body.
Every change also rewrites ``predictions.json`` before it commits, so the previous release can
start from that file at any time. ``_import`` is the way back in. Both go away in fix 4.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from fetchers._sqlite import db_conn, ensure_schema, write_conn
from internal.file_utils import _fsync_dir

logger = logging.getLogger(__name__)

BUCKETS = ("predictions", "resolved")
_PAGE = 200
_seen: Dict[str, Optional[tuple]] = {}  # the predictions.json that this process knows to match the rows
_JSON_SHA = "json_sha"  # hash of the last predictions.json written or imported; its presence means "imported"
_SCHEMA = """
CREATE TABLE IF NOT EXISTS ledger_rows (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    bucket TEXT NOT NULL,
    row_key TEXT,
    netuid INTEGER,
    pick_source TEXT,
    outcome TEXT,
    body TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ledger_rows_key ON ledger_rows(row_key);
CREATE INDEX IF NOT EXISTS ledger_rows_bucket ON ledger_rows(bucket, outcome);
CREATE INDEX IF NOT EXISTS ledger_rows_netuid ON ledger_rows(netuid, bucket);
CREATE TABLE IF NOT EXISTS ledger_meta (key TEXT PRIMARY KEY, body TEXT NOT NULL);
"""
_INSERT = "INSERT INTO ledger_rows(bucket,row_key,netuid,pick_source,outcome,body) VALUES (?,?,?,?,?,?)"


class CommitFailedAfterSwap(Exception):
    """predictions.json holds a change that the rows do not, and the old file could not be put back."""


def db_path(ledger_path: str) -> str:
    return os.path.splitext(os.path.abspath(ledger_path))[0] + ".db"


def key_text(key: Any) -> str:
    return json.dumps(key, default=str)


def _params(bucket: str, row: Dict[str, Any]) -> tuple:
    from internal.learning.predictions_store import _row_key, canonicalize_ledger

    key, netuid = _row_key(row), row.get("netuid")
    if key is not None:  # A row that no later update can name stays exactly as it was stored.
        canonicalize_ledger({bucket: [row]})
    return (
        bucket,
        None if key is None else key_text(key),
        netuid if isinstance(netuid, (int, float, str)) else None,  # the INTEGER column turns "9" and 9.0 into 9
        str(row.get("pick_source") or "").lower(),
        str(row.get("outcome") or ""),
        json.dumps(row, separators=(",", ":")),
    )


def insert(conn: sqlite3.Connection, bucket: str, row: Dict[str, Any]) -> None:
    conn.execute(_INSERT, _params(bucket, row))


def replace_at(conn: sqlite3.Connection, seq: int, bucket: str, row: Dict[str, Any]) -> None:
    conn.execute(
        "UPDATE ledger_rows SET bucket=?,row_key=?,netuid=?,pick_source=?,outcome=?,body=? WHERE seq=?",
        (*_params(bucket, row), seq),
    )


def replace_all(conn: sqlite3.Connection, data: Dict[str, Any]) -> None:
    conn.execute("DELETE FROM ledger_rows")
    conn.execute("DELETE FROM ledger_meta WHERE key <> ?", (_JSON_SHA,))
    for bucket in BUCKETS:
        conn.executemany(_INSERT, (_params(bucket, row) for row in data.get(bucket) or []))
    for key in data.keys() - set(BUCKETS):
        set_meta(conn, key, data[key])


def find(conn: sqlite3.Connection, key: Any) -> List[tuple]:
    """``(seq, bucket, body)`` of every row with this ``_row_key``."""
    return conn.execute(
        "SELECT seq, bucket, body FROM ledger_rows WHERE row_key=?", (key_text(key),)
    ).fetchall()


def meta(conn: sqlite3.Connection) -> Dict[str, Any]:
    """Every top-level ledger field except the two row buckets."""
    rows = conn.execute("SELECT key, body FROM ledger_meta WHERE key <> ?", (_JSON_SHA,))
    return {key: json.loads(body) for key, body in rows}


def set_meta(conn: sqlite3.Connection, key: str, value: Any) -> None:
    conn.execute("INSERT OR REPLACE INTO ledger_meta VALUES (?,?)", (key, json.dumps(value)))


def rows_in(conn: sqlite3.Connection, where: str = "1", args: tuple = ()) -> Iterator[Dict[str, Any]]:
    for (body,) in conn.execute(f"SELECT body FROM ledger_rows WHERE {where} ORDER BY seq", args):
        yield json.loads(body)


def load(ledger_path: str, where: str = "1", args: tuple = ()) -> Dict[str, Any]:
    """The predictions.json shape, limited to the rows that match, from one snapshot."""
    with db_conn(ready(ledger_path)) as conn:
        conn.execute("BEGIN")
        data = meta(conn)
        for bucket in BUCKETS:
            data[bucket] = list(rows_in(conn, f"bucket=? AND ({where})", (bucket, *args)))
        conn.rollback()
    return data


def iter_rows(ledger_path: str, where: str = "1", args: tuple = ()) -> Iterator[Dict[str, Any]]:
    """Matching rows one at a time. Pages are read under the connection lock and yielded outside it."""
    path, last = ready(ledger_path), 0
    while True:
        with db_conn(path) as conn:
            page = conn.execute(
                f"SELECT seq, body FROM ledger_rows WHERE ({where}) AND seq > ? ORDER BY seq LIMIT {_PAGE}",
                (*args, last),
            ).fetchall()
        for _seq, body in page:
            yield json.loads(body)
        if len(page) < _PAGE:
            return
        last = page[-1][0]


def _sha(path: str) -> Optional[str]:
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as handle:
            while chunk := handle.read(1 << 20):
                digest.update(chunk)
    except FileNotFoundError:
        return None
    return digest.hexdigest()


def _known(conn: sqlite3.Connection) -> List[Optional[str]]:
    """``[]`` before the first import, else ``[hash]``. The hash is None when there was no file."""
    row = conn.execute("SELECT body FROM ledger_meta WHERE key=?", (_JSON_SHA,)).fetchone()
    return [json.loads(row[0])] if row else []


def _stamp(ledger_path: str) -> Optional[tuple]:
    try:
        info = os.stat(ledger_path)
    except FileNotFoundError:
        return None
    return info.st_ino, info.st_mtime_ns, info.st_size


def _import(conn: sqlite3.Connection, ledger_path: str) -> bool:
    """Make the rows equal predictions.json when this store did not write that file.

    One rule covers first deploy, rollback, roll forward and a save that stopped after the swap: an
    unknown file is newer than the rows, so it replaces all of them. Needs the write transaction,
    because every save swaps the file inside its own.
    """
    from internal.learning.predictions_store import (
        _default_data, parse_predictions_ledger,
    )

    known, sha = _known(conn), _sha(ledger_path)
    if known and sha in (None, known[0]):
        return False
    data = _default_data()
    if sha is not None:
        with open(ledger_path, encoding="utf-8") as handle:
            data = parse_predictions_ledger(json.load(handle))
    replace_all(conn, data)
    set_meta(conn, _JSON_SHA, sha)
    logger.info("predictions import: %s rows", sum(len(data[bucket]) for bucket in BUCKETS))
    return True


def _open(ledger_path: str) -> str:
    path = db_path(ledger_path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    ensure_schema(path, lambda conn: conn.executescript(_SCHEMA))
    return path


def import_if_changed(ledger_path: str) -> bool:
    """Runs before the worker and web start, so that the first reader finds the rows."""
    with write_conn(_open(ledger_path)) as conn:
        return _import(conn, ledger_path)


def ready(ledger_path: str) -> str:
    """Path of the store for a read. Refuses while predictions.json exists but was never imported."""
    if not os.path.exists(db_path(ledger_path)) and not os.path.exists(ledger_path):
        import_if_changed(ledger_path)
    path = _open(ledger_path)
    with db_conn(path) as conn:
        if not _known(conn):
            raise sqlite3.DatabaseError(f"{ledger_path} has not been imported")
    return path


@contextmanager
def write(ledger_path: str) -> Iterator[sqlite3.Connection]:
    """One immediate transaction. A change reaches predictions.json before it commits.

    A file this process has not seen is checked first, so a save never overwrites newer rows.
    """
    with write_conn(_open(ledger_path)) as conn:
        if _seen.get(ledger_path, "") != _stamp(ledger_path) or not _known(conn):
            try:
                _import(conn, ledger_path)
            except ValueError as exc:
                raise sqlite3.DatabaseError(f"{ledger_path} is not readable: {exc}") from exc
        before = conn.total_changes
        yield conn
        if conn.total_changes != before:
            _write_json(conn, ledger_path)
            try:
                _fsync_dir(os.path.dirname(ledger_path) or ".")
                conn.commit()
            except (sqlite3.Error, OSError):
                try:  # Put the old file back, so that file and rows agree again.
                    os.replace(ledger_path + ".prev", ledger_path)
                except OSError as exc:
                    raise CommitFailedAfterSwap(str(exc)) from exc
                raise
        _seen[ledger_path] = _stamp(ledger_path)


def _write_json(conn: sqlite3.Connection, ledger_path: str) -> None:
    """Stop before the swap: old file, old rows. Stop after it: the next boot imports the new file."""
    tmp = ledger_path + ".tmp"
    digest = hashlib.sha256()
    with open(tmp, "wb") as handle:
        def put(text: str) -> None:
            chunk = text.encode()
            digest.update(chunk)
            handle.write(chunk)

        for bucket in BUCKETS:
            put(f'{"{" if bucket == BUCKETS[0] else ","}"{bucket}":[')
            bodies = conn.execute("SELECT body FROM ledger_rows WHERE bucket=? ORDER BY seq", (bucket,))
            for i, (body,) in enumerate(bodies):
                put(("," if i else "") + body)
            put("]")
        rest = meta(conn)
        put("," + json.dumps(rest)[1:] if rest else "}")
        handle.flush()
        os.fsync(handle.fileno())
    set_meta(conn, _JSON_SHA, digest.hexdigest())
    Path(ledger_path + ".prev").unlink(missing_ok=True)
    if os.path.exists(ledger_path):
        os.link(ledger_path, ledger_path + ".prev")
    os.replace(tmp, ledger_path)
