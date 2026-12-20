"""SQLite store for the council decision ledger."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import sqlite3
import threading
import uuid
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, List, Optional, Sequence, Tuple
from urllib.request import pathname2url

from internal.council_ledger.types import (
    CommitBuildResult,
    DailyDecisionRow,
    RecordSchedulerHoldResult,
)
from internal.owner_guard import owner_guard_reason

_SCHEMA_PATH = Path(__file__).with_name("schema.sql")
_MIGRATE_LOCKS: dict[str, threading.Lock] = {}
_MIGRATE_LOCKS_GUARD = threading.Lock()
logger = logging.getLogger(__name__)
_COLUMN_OWNED = frozenset(
    {"action", "hold_kind", "scheduler_hold", "netuid", "date", "decision", "is_servable"}
)
_BLOB_EXTRAS = (
    "pick",
    "candidate",
    "market_context",
    "regime",
    "rotation_summary",
    "reason",
    "feed_source",
    "timestamp_utc",
    "build_started_at",
    "status",
)


def _migrate_lock(db_path: str) -> threading.Lock:
    key = os.path.realpath(db_path)
    with _MIGRATE_LOCKS_GUARD:
        lock = _MIGRATE_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _MIGRATE_LOCKS[key] = lock
        return lock


def _non_empty_prediction_id(prediction_id: Optional[str]) -> bool:
    return bool(str(prediction_id or "").strip())


def _netuid_in_scored_rows(netuid: int, scored_rows: Sequence[dict[str, Any]]) -> bool:
    try:
        want = int(netuid)
    except (TypeError, ValueError):
        return False
    for row in scored_rows:
        raw = row.get("netuid")
        if raw is None:
            continue
        try:
            if int(raw) == want:
                return True
        except (TypeError, ValueError):
            continue
    return False


class LedgerWriteRefused(Exception):
    pass


class LedgerTransactionError(Exception):
    pass


class RetractionError(Exception):
    pass


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _connect_writer(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=5, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _connect_reader(db_path: str) -> sqlite3.Connection:
    abs_path = str(Path(db_path).resolve())
    uri = f"file:{pathname2url(abs_path)}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _health_snapshot(run: Callable[..., Any]) -> dict[str, Any]:
    build = run(
        """
        SELECT build_id, pick_date_utc, as_of, started_at
        FROM builds ORDER BY started_at DESC, rowid DESC LIMIT 1
        """
    ).fetchone()
    attempt = run(
        """
        SELECT attempt_id, outcome, finished_at, error
        FROM build_attempts ORDER BY started_at DESC, rowid DESC LIMIT 1
        """
    ).fetchone()
    pending = run("SELECT COUNT(*) FROM outbox_events WHERE done_at IS NULL").fetchone()[0]
    dead = run(
        "SELECT COUNT(*) FROM outbox_events WHERE last_error LIKE 'dead_letter:%'"
    ).fetchone()[0]
    oldest = run(
        """
        SELECT created_at FROM outbox_events
        WHERE done_at IS NULL ORDER BY created_at LIMIT 1
        """
    ).fetchone()
    quick = run("PRAGMA quick_check").fetchone()[0]
    now = datetime.now(timezone.utc)
    max_age_s = None
    oldest_at = oldest[0] if oldest else None
    if oldest_at:
        try:
            ts = str(oldest_at).replace("Z", "+00:00")
            created = datetime.fromisoformat(ts)
            max_age_s = (now - created.astimezone(timezone.utc)).total_seconds()
        except (TypeError, ValueError):
            max_age_s = None
    return {
        "last_build": dict(build) if build else None,
        "last_attempt": dict(attempt) if attempt else None,
        "outbox_pending": int(pending),
        "outbox_dead_letters": int(dead),
        "outbox_max_age_s": max_age_s,
        "quick_check": quick,
    }


def _sanitize_json_dumps(obj: Any) -> str:
    return json.dumps(obj, allow_nan=False, sort_keys=True, default=str)


def _blob_extras(row: Optional[dict[str, Any]]) -> dict[str, Any]:
    if not isinstance(row, dict):
        return {}
    return {
        k: v
        for k, v in row.items()
        if k not in _COLUMN_OWNED and not str(k).startswith("_")
    }


def _hold_kind_from_decision_kind(kind: str) -> Optional[str]:
    if kind == "data_hold":
        return "data"
    if kind == "scheduler_hold":
        return "scheduler"
    if kind == "model_hold":
        return "model"
    return None


def _display_from_decision(row: sqlite3.Row, blob: dict[str, Any]) -> dict[str, Any]:
    kind = row["kind"]
    netuid = row["netuid"]
    pick_date = row["pick_date_utc"]
    extras = {k: blob[k] for k in _BLOB_EXTRAS if k in blob} if isinstance(blob, dict) else {}
    action = "LONG" if kind == "published_long" else "HOLD"
    pick = extras.get("pick") if isinstance(extras.get("pick"), dict) else None
    if kind == "published_long":
        shown_netuid = int(netuid) if netuid is not None else None
        if pick:
            pick = dict(pick)
            if shown_netuid is not None:
                pick.setdefault("netuid", shown_netuid)
            servable = True
        else:
            pick = None
            servable = False
    else:
        shown_netuid = None
        servable = True
        pick = dict(pick) if pick else None
    out: dict[str, Any] = dict(extras)
    out.update(
        {
            "status": extras.get("status") or "ok",
            "date": pick_date,
            "action": action,
            "decision": kind,
            "netuid": shown_netuid,
            "hold_kind": _hold_kind_from_decision_kind(kind),
            "scheduler_hold": kind == "scheduler_hold",
            "persisted": True,
            "pending": False,
            "is_servable": servable,
            "pick": pick,
        }
    )
    return out


def _blob_table_exists(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='decision_display_blobs'"
    ).fetchone()
    return row is not None


def _schema_max_version(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations").fetchone()
    return int(row[0])


def _backfill_display_blobs_v2(conn: sqlite3.Connection) -> None:
    rows = conn.execute(
        """
        SELECT o.pick_date_utc, json_extract(o.payload_json, '$.decision_seq') AS seq,
               o.payload_json
        FROM outbox_events o
        INNER JOIN daily_decisions d
          ON d.pick_date_utc = o.pick_date_utc
         AND d.seq = json_extract(o.payload_json, '$.decision_seq')
        WHERE o.kind = 'mirror_decision'
          AND json_valid(o.payload_json)
        ORDER BY o.rowid ASC
        """
    ).fetchall()
    for pick_date, seq, payload_json in rows:
        if seq is None:
            continue
        try:
            parsed = json.loads(payload_json)
        except (TypeError, ValueError):
            continue
        if not isinstance(parsed, dict):
            continue
        daily = parsed.get("daily_pick_row")
        if not isinstance(daily, dict):
            continue
        try:
            dumped = _sanitize_json_dumps(_blob_extras(daily))
        except (TypeError, ValueError):
            continue
        try:
            conn.execute(
                """
                INSERT OR IGNORE INTO decision_display_blobs(pick_date_utc, seq, payload_json)
                VALUES (?, ?, ?)
                """,
                (pick_date, int(seq), dumped),
            )
        except sqlite3.IntegrityError:
            continue
    conn.execute(
        "INSERT INTO schema_migrations(version, applied_at) VALUES (2, ?)",
        (_utc_now_iso(),),
    )


def migrate(db_path: str) -> None:
    with _migrate_lock(db_path):
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        conn = _connect_writer(db_path)
        try:
            sql = _SCHEMA_PATH.read_text(encoding="utf-8")
            conn.executescript(sql)
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (1, ?)",
                (_utc_now_iso(),),
            )
            if _schema_max_version(conn) < 2:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    _backfill_display_blobs_v2(conn)
                    conn.commit()
                except Exception:
                    if conn.in_transaction:
                        conn.rollback()
                    raise
        finally:
            conn.close()


def _non_long_netuid_error(kind: str, netuid: Optional[int]) -> Optional[str]:
    if kind != "published_long" and netuid is not None:
        return "netuid_must_be_none_for_non_long"
    return None


def _row_to_decision(row: sqlite3.Row) -> DailyDecisionRow:
    return DailyDecisionRow(
        pick_date_utc=row["pick_date_utc"],
        seq=int(row["seq"]),
        kind=row["kind"],
        build_id=row["build_id"],
        netuid=row["netuid"],
        decision_id=row["decision_id"],
        retracted_at=row["retracted_at"],
    )


def _active_terminal(conn: sqlite3.Connection, pick_date_utc: str) -> Optional[sqlite3.Row]:
    return conn.execute(
        """
        SELECT * FROM daily_decisions
        WHERE pick_date_utc = ? AND kind IN ('published_long', 'model_hold')
          AND retracted_at IS NULL
        ORDER BY seq DESC LIMIT 1
        """,
        (pick_date_utc,),
    ).fetchone()


def _latest_decision(conn: sqlite3.Connection, pick_date_utc: str) -> Optional[sqlite3.Row]:
    return conn.execute(
        """
        SELECT * FROM daily_decisions
        WHERE pick_date_utc = ?
        ORDER BY seq DESC LIMIT 1
        """,
        (pick_date_utc,),
    ).fetchone()


def _json_column(value: Any, *, default: Any) -> str:
    if value is None:
        value = default
    return json.dumps(value, sort_keys=True, default=str)


def build_provenance_from_snapshot(snapshot: Any) -> dict[str, Any]:
    return {
        "code_sha": getattr(snapshot, "code_sha", None) or os.environ.get("DEPLOY_SHA") or "unknown",
        "scorer_digest": getattr(snapshot, "scorer_digest", None) or "",
        "weights_applied": dict(getattr(snapshot, "weights_applied", None) or {}),
    }


def decision_audit_from_pure(pure: Any, publish_gate: float) -> dict[str, Any]:
    audit = pure.get("audit") if isinstance(pure, dict) and isinstance(pure.get("audit"), dict) else {}
    conf = pure.get("confidence") if isinstance(pure, dict) else None
    final = pure.get("final_confidence", conf) if isinstance(pure, dict) else conf
    blockers = list(pure.get("blockers") or []) if isinstance(pure, dict) else []
    return {
        "confidence_raw": conf if conf is not None else 0.0,
        "confidence_pre_audit": conf if conf is not None else 0.0,
        "confidence_post_audit": final if final is not None else 0.0,
        "confidence_components": audit.get("components") or audit or {},
        "publish_gate": publish_gate,
        "blockers": blockers,
        "red_team": audit or {},
    }


def _next_seq(conn: sqlite3.Connection, pick_date_utc: str) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(seq), 0) FROM daily_decisions WHERE pick_date_utc = ?",
        (pick_date_utc,),
    ).fetchone()
    return int(row[0]) + 1


class CouncilLedgerReader:
    def __init__(self, db_path: str) -> None:
        self._db_path = db_path
        if not Path(db_path).is_file():
            raise FileNotFoundError(db_path)

    def _conn(self) -> sqlite3.Connection:
        return _connect_reader(self._db_path)

    def get_daily_decision(self, pick_date_utc: str) -> Optional[DailyDecisionRow]:
        with contextlib.closing(self._conn()) as conn:
            row = _latest_decision(conn, pick_date_utc)
            return _row_to_decision(row) if row else None

    def get_active_terminal(self, pick_date_utc: str) -> Optional[DailyDecisionRow]:
        with contextlib.closing(self._conn()) as conn:
            row = _active_terminal(conn, pick_date_utc)
            return _row_to_decision(row) if row else None

    def has_pending_mirror_decision(self, pick_date_utc: str) -> bool:
        with contextlib.closing(self._conn()) as conn:
            row = conn.execute(
                """
                SELECT 1 FROM outbox_events
                WHERE pick_date_utc = ? AND kind = 'mirror_decision' AND done_at IS NULL
                LIMIT 1
                """,
                (pick_date_utc,),
            ).fetchone()
        return row is not None

    def get_mirrored_reason(self, pick_date_utc: str, decision_seq: int) -> Optional[str]:
        """Reason on the daily-pick row queued with a decision, drained or not."""
        with contextlib.closing(self._conn()) as conn:
            rows = conn.execute(
                """
                SELECT payload_json FROM outbox_events
                WHERE pick_date_utc = ? AND kind = 'mirror_decision'
                """,
                (pick_date_utc,),
            ).fetchall()
        for row in rows:
            payload = json.loads(row["payload_json"])
            if payload.get("decision_seq") == decision_seq:
                return (payload.get("daily_pick_row") or {}).get("reason")
        return None

    def _blob_for(self, conn: sqlite3.Connection, pick_date_utc: str, seq: int) -> dict[str, Any]:
        if not _blob_table_exists(conn):
            logger.warning("decision_display_blobs missing; serving column identity only")
            return {}
        blob_row = conn.execute(
            """
            SELECT payload_json FROM decision_display_blobs
            WHERE pick_date_utc = ? AND seq = ?
            """,
            (pick_date_utc, seq),
        ).fetchone()
        if blob_row is None:
            return {}
        raw = blob_row[0]
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def _served_row_for_date(
        self, conn: sqlite3.Connection, pick_date_utc: str
    ) -> Optional[sqlite3.Row]:
        latest = _latest_decision(conn, pick_date_utc)
        if latest is None:
            return None
        if latest["kind"] == "retraction":
            return None
        terminal = _active_terminal(conn, pick_date_utc)
        if terminal is not None:
            return terminal
        return conn.execute(
            """
            SELECT * FROM daily_decisions
            WHERE pick_date_utc = ?
              AND kind IN ('data_hold', 'scheduler_hold')
              AND retracted_at IS NULL
            ORDER BY seq DESC LIMIT 1
            """,
            (pick_date_utc,),
        ).fetchone()

    def get_served_daily_pick(self, pick_date_utc: str) -> Optional[dict[str, Any]]:
        with contextlib.closing(self._conn()) as conn:
            row = self._served_row_for_date(conn, pick_date_utc)
            if row is None:
                return None
            blob = self._blob_for(conn, row["pick_date_utc"], int(row["seq"]))
            return _display_from_decision(row, blob)

    def list_served_daily_picks(self) -> List[dict[str, Any]]:
        with contextlib.closing(self._conn()) as conn:
            dates = [
                r[0]
                for r in conn.execute(
                    "SELECT DISTINCT pick_date_utc FROM daily_decisions ORDER BY pick_date_utc"
                ).fetchall()
            ]
            out: List[dict[str, Any]] = []
            for pick_date in dates:
                row = self._served_row_for_date(conn, pick_date)
                if row is None:
                    continue
                blob = self._blob_for(conn, row["pick_date_utc"], int(row["seq"]))
                out.append(_display_from_decision(row, blob))
            return out

    def latest_decision_seq(self, pick_date_utc: str) -> int:
        with contextlib.closing(self._conn()) as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM daily_decisions WHERE pick_date_utc = ?",
                (pick_date_utc,),
            ).fetchone()
            return int(row[0])

    def ledger_health_snapshot(self) -> dict[str, Any]:
        with contextlib.closing(self._conn()) as conn:
            return _health_snapshot(conn.execute)

    def iter_canonical_days(
        self,
        start: str,
        end: str,
        *,
        include_inputs: bool = False,
    ) -> Iterator[dict[str, Any]]:
        del include_inputs  # PR-B loads inputs; PR-A yields build + decision shell
        with contextlib.closing(self._conn()) as conn:
            rows = conn.execute(
                """
                SELECT d.*, b.as_of, b.horizon_hours, b.coverage_threshold
                FROM daily_decisions d
                JOIN builds b ON b.build_id = d.build_id
                WHERE d.pick_date_utc >= ? AND d.pick_date_utc <= ?
                  AND d.kind IN ('published_long', 'model_hold')
                  AND d.retracted_at IS NULL
                ORDER BY d.pick_date_utc
                """,
                (start, end),
            ).fetchall()
            for row in rows:
                yield {
                    "pick_date_utc": row["pick_date_utc"],
                    "decision": _row_to_decision(row),
                    "build_id": row["build_id"],
                    "as_of": row["as_of"],
                }


class CouncilLedgerWriter:
    def __init__(self, db_path: str, owner_token: str = "") -> None:
        del owner_token
        reason = owner_guard_reason()
        if reason is not None:
            raise LedgerWriteRefused(reason)
        self._db_path = db_path
        self._lock = threading.RLock()
        migrate(db_path)
        self._conn = _connect_writer(db_path)

    def _sql(self, statement: str, params: Sequence[Any] | None = None) -> sqlite3.Cursor:
        if params is None:
            return sqlite3.Connection.execute(self._conn, statement)
        return sqlite3.Connection.execute(self._conn, statement, params)

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> CouncilLedgerWriter:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def latest_decision_seq(self, pick_date_utc: str) -> int:
        with self._lock:
            row = self._sql(
                "SELECT COALESCE(MAX(seq), 0) FROM daily_decisions WHERE pick_date_utc = ?",
                (pick_date_utc,),
            ).fetchone()
            return int(row[0])

    def connection_foreign_keys(self) -> int:
        row = self._sql("PRAGMA foreign_keys").fetchone()
        return int(row[0])

    def in_transaction(self) -> bool:
        return bool(self._conn.in_transaction)

    def _ensure_idle_transaction(self) -> None:
        if self._conn.in_transaction:
            raise LedgerTransactionError("refuse_begin_while_in_transaction")

    def _begin(self) -> None:
        self._ensure_idle_transaction()
        self._sql("BEGIN IMMEDIATE")

    def _insert_display_blob(
        self,
        pick_date_utc: str,
        seq: int,
        payload: Optional[dict[str, Any]],
    ) -> None:
        extras = _blob_extras(payload)
        self._sql(
            """
            INSERT INTO decision_display_blobs(pick_date_utc, seq, payload_json)
            VALUES (?, ?, ?)
            """,
            (pick_date_utc, seq, _sanitize_json_dumps(extras)),
        )

    def record_attempt_started(
        self,
        *,
        attempt_id: str,
        pick_date_utc: str,
        feed_source_raw: Optional[str] = None,
        snapshot_status: Optional[str] = None,
        snapshot_degraded: bool = False,
    ) -> None:
        with self._lock:
            if owner_guard_reason() is not None:
                return
            self._begin()
            try:
                self._sql(
                    """
                    INSERT INTO build_attempts(
                      attempt_id, pick_date_utc, started_at, outcome,
                      feed_source_raw, snapshot_status, snapshot_degraded
                    ) VALUES (?, ?, ?, 'started', ?, ?, ?)
                    """,
                    (
                        attempt_id,
                        pick_date_utc,
                        _utc_now_iso(),
                        feed_source_raw,
                        snapshot_status,
                        1 if snapshot_degraded else 0,
                    ),
                )
                self._conn.commit()
            except Exception:
                if self._conn.in_transaction:
                    self._conn.rollback()
                raise

    def finalize_attempt(
        self,
        attempt_id: str,
        *,
        outcome: str,
        error: Optional[str] = None,
    ) -> None:
        with self._lock:
            if owner_guard_reason() is not None:
                return
            self._begin()
            try:
                self._sql(
                    """
                    UPDATE build_attempts
                    SET finished_at = ?, outcome = ?, error = ?
                    WHERE attempt_id = ?
                    """,
                    (_utc_now_iso(), outcome, error, attempt_id),
                )
                self._conn.commit()
            except Exception:
                if self._conn.in_transaction:
                    self._conn.rollback()
                raise

    def _refuse_terminal_if_needed(
        self, conn: sqlite3.Connection, pick_date_utc: str, new_kind: str
    ) -> Optional[str]:
        del new_kind
        terminal = _active_terminal(conn, pick_date_utc)
        if terminal is None:
            return None
        return "refused_terminal"

    def record_scheduler_hold(
        self,
        *,
        pick_date_utc: str,
        reason: str = "scheduler",
        outbox_decision_row: Optional[dict[str, Any]] = None,
    ) -> RecordSchedulerHoldResult:
        with self._lock:
            guard = owner_guard_reason()
            if guard is not None:
                return RecordSchedulerHoldResult(
                    recorded=False, decision=None, reason=guard
                )
            self._begin()
            try:
                terminal = _active_terminal(self._conn, pick_date_utc)
                if terminal is not None:
                    self._conn.rollback()
                    return RecordSchedulerHoldResult(
                        recorded=False,
                        decision=_row_to_decision(terminal),
                        reason="terminal_served",
                    )
                seq = _next_seq(self._conn, pick_date_utc)
                decision_id = str(uuid.uuid4())
                self._sql(
                    """
                    INSERT INTO daily_decisions(
                      pick_date_utc, seq, decision_id, kind, row_kind
                    ) VALUES (?, ?, ?, 'scheduler_hold', 'published')
                    """,
                    (pick_date_utc, seq, decision_id),
                )
                if outbox_decision_row:
                    self._insert_outbox_event(
                        pick_date_utc=pick_date_utc,
                        kind="mirror_decision",
                        payload={
                            "pick_date_utc": pick_date_utc,
                            "decision_seq": seq,
                            "daily_pick_row": outbox_decision_row,
                        },
                    )
                self._insert_display_blob(
                    pick_date_utc,
                    seq,
                    {
                        "reason": reason,
                        "timestamp_utc": _utc_now_iso(),
                        "status": "ok",
                    },
                )
                row = self._sql(
                    "SELECT * FROM daily_decisions WHERE pick_date_utc = ? AND seq = ?",
                    (pick_date_utc, seq),
                ).fetchone()
                self._conn.commit()
                return RecordSchedulerHoldResult(
                    recorded=True, decision=_row_to_decision(row), reason=reason
                )
            except Exception:
                if self._conn.in_transaction:
                    self._conn.rollback()
                raise

    def commit_data_hold(
        self,
        *,
        attempt_id: str,
        pick_date_utc: str,
        as_of: str,
        feed_source_raw: Optional[str] = None,
        outbox_decision_row: Optional[dict[str, Any]] = None,
    ) -> CommitBuildResult:
        return self._commit_build(
            attempt_id=attempt_id,
            pick_date_utc=pick_date_utc,
            as_of=as_of,
            kind="data_hold",
            netuid=None,
            feed_source_raw=feed_source_raw,
            outbox_decision_row=outbox_decision_row,
            scored_rows=[],
        )

    def commit_model_hold(
        self,
        *,
        attempt_id: str,
        pick_date_utc: str,
        as_of: str,
        feed_source_raw: Optional[str] = None,
        outbox_decision_row: Optional[dict[str, Any]] = None,
    ) -> CommitBuildResult:
        return self._commit_build(
            attempt_id=attempt_id,
            pick_date_utc=pick_date_utc,
            as_of=as_of,
            kind="model_hold",
            netuid=None,
            feed_source_raw=feed_source_raw,
            outbox_decision_row=outbox_decision_row,
            scored_rows=[],
        )

    def commit_published_long(
        self,
        *,
        attempt_id: str,
        pick_date_utc: str,
        as_of: str,
        netuid: int,
        prediction_id: str,
        feed_source_raw: Optional[str] = None,
        scored_rows: Optional[Sequence[dict[str, Any]]] = None,
        outbox_decision_row: Optional[dict[str, Any]] = None,
        is_cancelled: Optional[Callable[[], bool]] = None,
    ) -> CommitBuildResult:
        guard = owner_guard_reason()
        if guard is not None:
            return CommitBuildResult(ok=False, outcome="error", error=guard)
        if is_cancelled and is_cancelled():
            self.record_attempt_started(
                attempt_id=attempt_id,
                pick_date_utc=pick_date_utc,
                feed_source_raw=feed_source_raw,
            )
            self.finalize_attempt(attempt_id, outcome="cancelled")
            return CommitBuildResult(ok=False, outcome="cancelled")
        return self._commit_build(
            attempt_id=attempt_id,
            pick_date_utc=pick_date_utc,
            as_of=as_of,
            kind="published_long",
            netuid=netuid,
            prediction_id=prediction_id,
            feed_source_raw=feed_source_raw,
            outbox_decision_row=outbox_decision_row,
            scored_rows=scored_rows or [],
            is_cancelled=is_cancelled,
        )

    def _insert_scored_rows(
        self, build_id: str, scored_rows: Sequence[dict[str, Any]]
    ) -> None:
        for row in scored_rows:
            self._sql(
                """
                INSERT INTO scored_rows(
                  build_id, netuid, is_tradable,
                  expert_hype, expert_flow, expert_technical, expert_social,
                  value_boost, flow_boost, size_tilt, memory_adj,
                  pump_overlay_delta, recovery_adj,
                  total_score, net_direction, price_age_s, volume_24h
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    build_id,
                    int(row["netuid"]),
                    1 if row.get("is_tradable", True) else 0,
                    row.get("expert_hype"),
                    row.get("expert_flow"),
                    row.get("expert_technical"),
                    row.get("expert_social"),
                    row.get("value_boost"),
                    row.get("flow_boost"),
                    row.get("size_tilt"),
                    row.get("memory_adj"),
                    row.get("pump_overlay_delta"),
                    row.get("recovery_adj"),
                    row.get("total_score"),
                    row.get("net_direction"),
                    row.get("price_age_s"),
                    row.get("volume_24h"),
                ),
            )

    def _commit_build(
        self,
        *,
        attempt_id: str,
        pick_date_utc: str,
        as_of: str,
        kind: str,
        netuid: Optional[int],
        prediction_id: Optional[str] = None,
        feed_source_raw: Optional[str] = None,
        outbox_decision_row: Optional[dict[str, Any]] = None,
        scored_rows: Sequence[dict[str, Any]],
        is_cancelled: Optional[Callable[[], bool]] = None,
    ) -> CommitBuildResult:
        with self._lock:
            guard = owner_guard_reason()
            if guard is not None:
                return CommitBuildResult(ok=False, outcome="error", error=guard)
            if is_cancelled and is_cancelled():
                self.record_attempt_started(
                    attempt_id=attempt_id,
                    pick_date_utc=pick_date_utc,
                    feed_source_raw=feed_source_raw,
                )
                self.finalize_attempt(attempt_id, outcome="cancelled")
                return CommitBuildResult(ok=False, outcome="cancelled")
            self.record_attempt_started(
                attempt_id=attempt_id,
                pick_date_utc=pick_date_utc,
                feed_source_raw=feed_source_raw,
            )
            self._ensure_idle_transaction()
            self._begin()
            try:
                if is_cancelled and is_cancelled():
                    self._conn.rollback()
                    self.finalize_attempt(attempt_id, outcome="cancelled")
                    return CommitBuildResult(ok=False, outcome="cancelled")
                if owner_guard_reason() is not None:
                    self._conn.rollback()
                    return CommitBuildResult(ok=False, outcome="error", error="owner_guard_lost")

                refusal = self._refuse_terminal_if_needed(self._conn, pick_date_utc, kind)
                if refusal == "refused_terminal":
                    self._conn.rollback()
                    self.finalize_attempt(attempt_id, outcome="refused_terminal")
                    return CommitBuildResult(ok=False, outcome="refused_terminal")

                netuid_err = _non_long_netuid_error(kind, netuid)
                if netuid_err is not None:
                    self._conn.rollback()
                    self.finalize_attempt(attempt_id, outcome="error", error=netuid_err)
                    return CommitBuildResult(ok=False, outcome="error", error=netuid_err)

                if kind == "published_long":
                    if not _non_empty_prediction_id(prediction_id) or netuid is None or netuid <= 0:
                        self._conn.rollback()
                        err = "primary_prediction_required"
                        self.finalize_attempt(attempt_id, outcome="error", error=err)
                        return CommitBuildResult(ok=False, outcome="error", error=err)
                    if not scored_rows:
                        self._conn.rollback()
                        err = "scored_rows_required"
                        self.finalize_attempt(attempt_id, outcome="error", error=err)
                        return CommitBuildResult(ok=False, outcome="error", error=err)
                    if not _netuid_in_scored_rows(netuid, scored_rows):
                        self._conn.rollback()
                        err = "netuid_not_in_scored_rows"
                        self.finalize_attempt(attempt_id, outcome="error", error=err)
                        return CommitBuildResult(ok=False, outcome="error", error=err)

                build_id = str(uuid.uuid4())
                self._sql(
                    """
                    INSERT INTO builds(
                      build_id, attempt_id, pick_date_utc, as_of, started_at,
                      feed_source_raw
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (build_id, attempt_id, pick_date_utc, as_of, _utc_now_iso(), feed_source_raw),
                )
                self._insert_scored_rows(build_id, scored_rows)

                seq = _next_seq(self._conn, pick_date_utc)
                decision_id = str(uuid.uuid4())
                self._sql(
                    """
                    INSERT INTO daily_decisions(
                      pick_date_utc, seq, decision_id, kind, build_id, netuid, row_kind
                    ) VALUES (?, ?, ?, ?, ?, ?, 'published')
                    """,
                    (pick_date_utc, seq, decision_id, kind, build_id, netuid),
                )
                self._insert_display_blob(pick_date_utc, seq, outbox_decision_row)

                if kind == "published_long":
                    stored_prediction_id = str(prediction_id or "").strip()
                    self._sql(
                        """
                        INSERT INTO predictions(
                          prediction_id, pick_date_utc, decision_seq, netuid, kind,
                          horizon_type, status, row_kind, created_at
                        ) VALUES (?, ?, ?, ?, 'primary', 'day', 'pending', 'published', ?)
                        """,
                        (stored_prediction_id, pick_date_utc, seq, netuid, _utc_now_iso()),
                    )

                if outbox_decision_row:
                    self._insert_outbox_event(
                        pick_date_utc=pick_date_utc,
                        kind="mirror_decision",
                        payload={
                            "pick_date_utc": pick_date_utc,
                            "decision_seq": seq,
                            "daily_pick_row": outbox_decision_row,
                        },
                    )

                self._sql(
                    """
                    UPDATE build_attempts
                    SET finished_at = ?, outcome = 'committed', error = NULL
                    WHERE attempt_id = ?
                    """,
                    (_utc_now_iso(), attempt_id),
                )
                decision_row = self._sql(
                    "SELECT * FROM daily_decisions WHERE pick_date_utc = ? AND seq = ?",
                    (pick_date_utc, seq),
                ).fetchone()
                self._conn.commit()
                return CommitBuildResult(
                    ok=True,
                    outcome="committed",
                    decision=_row_to_decision(decision_row),
                )
            except Exception as exc:
                if self._conn.in_transaction:
                    self._conn.rollback()
                try:
                    self.finalize_attempt(attempt_id, outcome="error", error=str(exc))
                except Exception:
                    pass
                raise

    def insert_pending_prediction(
        self,
        *,
        prediction_id: str,
        pick_date_utc: str,
        decision_seq: int,
        netuid: int,
        kind: str,
        horizon_type: str,
        row_kind: str = "published",
    ) -> None:
        with self._lock:
            guard = owner_guard_reason()
            if guard is not None:
                raise LedgerWriteRefused(guard)
            self._begin()
            try:
                self._sql(
                    """
                    INSERT INTO predictions(
                      prediction_id, pick_date_utc, decision_seq, netuid, kind,
                      horizon_type, status, row_kind, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                    """,
                    (
                        prediction_id,
                        pick_date_utc,
                        decision_seq,
                        netuid,
                        kind,
                        horizon_type,
                        row_kind,
                        _utc_now_iso(),
                    ),
                )
                self._conn.commit()
            except Exception:
                if self._conn.in_transaction:
                    self._conn.rollback()
                raise

    def mark_stale_boot_hold(self, *, pick_date_utc: str, as_of: str, attempt_id: str) -> CommitBuildResult:
        """Stale boot path records data_hold (14e)."""
        return self.commit_data_hold(
            attempt_id=attempt_id, pick_date_utc=pick_date_utc, as_of=as_of
        )

    def retract_gate_recheck(
        self,
        *,
        pick_date_utc: str,
        successor_kind: str,
        successor_netuid: Optional[int],
        successor_attempt_id: str,
        successor_prediction_id: Optional[str],
        as_of: str,
        successor_scored_rows: Optional[Sequence[dict[str, Any]]] = None,
        feed_source_raw: Optional[str] = None,
        successor_outbox_decision_row: Optional[dict[str, Any]] = None,
        successor_outbox_prediction: Optional[dict[str, Any]] = None,
        successor_build_provenance: Optional[dict[str, Any]] = None,
        successor_decision_audit: Optional[dict[str, Any]] = None,
        horizon_hours: Optional[int] = None,
    ) -> CommitBuildResult:
        if successor_kind not in {"published_long", "model_hold"}:
            raise RetractionError("invalid_successor_kind")
        scored_rows = list(successor_scored_rows or [])
        if successor_kind == "model_hold" and successor_netuid is not None:
            raise RetractionError("successor_netuid_must_be_none_for_model_hold")
        if successor_kind == "published_long":
            if not scored_rows:
                raise RetractionError("successor_scored_rows_required")
            if not _non_empty_prediction_id(successor_prediction_id):
                raise RetractionError("successor_prediction_id_required")
            if successor_netuid is None or successor_netuid <= 0:
                raise RetractionError("successor_netuid_required")
            if not _netuid_in_scored_rows(successor_netuid, scored_rows):
                raise RetractionError("netuid_not_in_scored_rows")
        trimmed_prediction_id = (
            str(successor_prediction_id).strip()
            if successor_kind == "published_long" and successor_prediction_id is not None
            else successor_prediction_id
        )
        if horizon_hours is None:
            from internal.learning.pick_horizon import day_horizon_hours

            horizon_hours = day_horizon_hours()
        with self._lock:
            guard = owner_guard_reason()
            if guard is not None:
                return CommitBuildResult(ok=False, outcome="error", error=guard)
            self.record_attempt_started(
                attempt_id=successor_attempt_id,
                pick_date_utc=pick_date_utc,
                feed_source_raw=feed_source_raw,
            )
            self._ensure_idle_transaction()
            self._begin()
            try:
                if owner_guard_reason() is not None:
                    self._conn.rollback()
                    return CommitBuildResult(
                        ok=False, outcome="error", error="owner_guard_lost"
                    )
                terminal = _active_terminal(self._conn, pick_date_utc)
                if terminal is None or terminal["kind"] != "published_long":
                    raise RetractionError("no_active_published_long")
                pred = self._sql(
                    """
                    SELECT prediction_id FROM predictions
                    WHERE pick_date_utc = ? AND kind = 'primary' AND horizon_type = 'day'
                      AND retracted_at IS NULL
                    """,
                    (pick_date_utc,),
                ).fetchone()
                if pred is None:
                    raise RetractionError("no_primary_prediction")

                cur_dec = self._sql(
                    """
                    UPDATE daily_decisions SET retracted_at = ?
                    WHERE pick_date_utc = ? AND seq = ? AND retracted_at IS NULL
                    """,
                    (_utc_now_iso(), pick_date_utc, terminal["seq"]),
                )
                cur_pred = self._sql(
                    """
                    UPDATE predictions SET retracted_at = ?
                    WHERE prediction_id = ? AND retracted_at IS NULL
                    """,
                    (_utc_now_iso(), pred["prediction_id"]),
                )
                if cur_dec.rowcount != 1 or cur_pred.rowcount != 1:
                    self._conn.rollback()
                    raise RetractionError("retraction_assert_one_row")

                self._supersede_pending_outbox_for_decision_seq(
                    pick_date_utc, int(terminal["seq"])
                )

                seq_ret = _next_seq(self._conn, pick_date_utc)
                self._sql(
                    """
                    INSERT INTO daily_decisions(
                      pick_date_utc, seq, decision_id, kind, retraction_reason
                    ) VALUES (?, ?, ?, 'retraction', 'gate_recheck_failed')
                    """,
                    (pick_date_utc, seq_ret, str(uuid.uuid4())),
                )
                self._insert_display_blob(pick_date_utc, seq_ret, {})

                prov = successor_build_provenance or {}
                code_sha = str(prov.get("code_sha") or os.environ.get("DEPLOY_SHA") or "unknown")
                scorer_digest = str(prov.get("scorer_digest") or "")
                weights_json = _json_column(prov.get("weights_applied"), default={})
                da = successor_decision_audit or {}
                (
                    conf_raw,
                    conf_pre,
                    conf_post,
                    conf_components_json,
                    publish_gate_val,
                    blockers_json,
                    red_team_json,
                ) = (
                    da.get("confidence_raw") if da.get("confidence_raw") is not None else 0.0,
                    da.get("confidence_pre_audit")
                    if da.get("confidence_pre_audit") is not None
                    else 0.0,
                    da.get("confidence_post_audit")
                    if da.get("confidence_post_audit") is not None
                    else 0.0,
                    _json_column(da.get("confidence_components"), default={}),
                    float(da.get("publish_gate") if da.get("publish_gate") is not None else 0.5),
                    _json_column(da.get("blockers"), default=[]),
                    _json_column(da.get("red_team"), default={}),
                )

                build_id = str(uuid.uuid4())
                self._sql(
                    """
                    INSERT INTO builds(
                      build_id, attempt_id, pick_date_utc, as_of, started_at,
                      feed_source_raw, horizon_hours, code_sha, scorer_digest,
                      weights_applied_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        build_id,
                        successor_attempt_id,
                        pick_date_utc,
                        as_of,
                        _utc_now_iso(),
                        feed_source_raw,
                        int(horizon_hours),
                        code_sha,
                        scorer_digest,
                        weights_json,
                    ),
                )
                self._insert_scored_rows(build_id, scored_rows)
                self._insert_row_extras(build_id, scored_rows)

                seq = _next_seq(self._conn, pick_date_utc)
                decision_id = str(uuid.uuid4())
                self._sql(
                    """
                    INSERT INTO daily_decisions(
                      pick_date_utc, seq, decision_id, kind, build_id, netuid, row_kind,
                      confidence_raw, confidence_pre_audit, confidence_post_audit,
                      confidence_components_json, publish_gate, blockers_json, red_team_json
                    ) VALUES (?, ?, ?, ?, ?, ?, 'published', ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        pick_date_utc,
                        seq,
                        decision_id,
                        successor_kind,
                        build_id,
                        successor_netuid,
                        conf_raw,
                        conf_pre,
                        conf_post,
                        conf_components_json,
                        publish_gate_val,
                        blockers_json,
                        red_team_json,
                    ),
                )
                if successor_kind == "published_long":
                    self._sql(
                        """
                        INSERT INTO predictions(
                          prediction_id, pick_date_utc, decision_seq, netuid, kind,
                          horizon_type, status, row_kind, created_at
                        ) VALUES (?, ?, ?, ?, 'primary', 'day', 'pending', 'published', ?)
                        """,
                        (
                            trimmed_prediction_id,
                            pick_date_utc,
                            seq,
                            successor_netuid,
                            _utc_now_iso(),
                        ),
                    )

                self._sql(
                    """
                    UPDATE build_attempts
                    SET finished_at = ?, outcome = 'committed', error = NULL
                    WHERE attempt_id = ?
                    """,
                    (_utc_now_iso(), successor_attempt_id),
                )
                decision_row = self._sql(
                    "SELECT * FROM daily_decisions WHERE pick_date_utc = ? AND seq = ?",
                    (pick_date_utc, seq),
                ).fetchone()
                self._insert_outbox_event(
                    pick_date_utc=pick_date_utc,
                    kind="mirror_retraction_stamp",
                    payload={
                        "prediction_id": str(pred["prediction_id"]),
                        "pick_date_utc": pick_date_utc,
                    },
                )
                if successor_kind == "published_long" and trimmed_prediction_id:
                    pred_payload = dict(successor_outbox_prediction or {})
                    pred_payload.setdefault("id", trimmed_prediction_id)
                    pred_payload.setdefault("netuid", successor_netuid)
                    pred_payload.setdefault("horizon_type", "day")
                    pred_payload.setdefault("pick_date", pick_date_utc)
                    pred_payload.setdefault("status", "pending")
                    winner = next(
                        (
                            r
                            for r in scored_rows
                            if int(r.get("netuid") or 0) == int(successor_netuid or 0)
                        ),
                        {},
                    )
                    if isinstance(winner, dict):
                        pred_payload.setdefault("direction", winner.get("direction", "up"))
                        pred_payload.setdefault(
                            "predicted_pct", winner.get("predicted_pct", 0)
                        )
                        pred_payload.setdefault("name", winner.get("name"))
                        if winner.get("expert_weights") is not None:
                            pred_payload.setdefault("expert_weights", winner.get("expert_weights"))
                        if winner.get("signal_impact") is not None:
                            pred_payload.setdefault("signal_impact", winner.get("signal_impact"))
                    self._insert_outbox_event(
                        pick_date_utc=pick_date_utc,
                        kind="mirror_prediction_primary",
                        payload={
                            "pick_date_utc": pick_date_utc,
                            "decision_seq": seq,
                            "prediction_id": trimmed_prediction_id,
                            "prediction": pred_payload,
                            "open_positions": True,
                        },
                    )
                dec_row = successor_outbox_decision_row or {
                    "date": pick_date_utc,
                    "action": "LONG" if successor_kind == "published_long" else "HOLD",
                    "netuid": successor_netuid,
                }
                self._insert_display_blob(pick_date_utc, seq, successor_outbox_decision_row)
                self._insert_outbox_event(
                    pick_date_utc=pick_date_utc,
                    kind="mirror_decision",
                    payload={
                        "pick_date_utc": pick_date_utc,
                        "decision_seq": seq,
                        "daily_pick_row": dec_row,
                    },
                )
                self._conn.commit()
                return CommitBuildResult(
                    ok=True,
                    outcome="committed",
                    decision=_row_to_decision(decision_row),
                )
            except Exception as exc:
                if self._conn.in_transaction:
                    self._conn.rollback()
                try:
                    self.finalize_attempt(
                        successor_attempt_id, outcome="error", error=str(exc)
                    )
                except Exception:
                    pass
                raise

    def list_pending_outbox_events(self) -> List[dict[str, Any]]:
        with self._lock:
            rows = self._sql(
                """
                SELECT event_id, pick_date_utc, kind, payload_json, created_at, done_at, last_error
                FROM outbox_events
                WHERE done_at IS NULL
                ORDER BY created_at
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def mark_outbox_done(self, event_id: str, reason: str) -> bool:
        with self._lock:
            if owner_guard_reason() is not None:
                return False
            self._begin()
            try:
                self._sql(
                    """
                    UPDATE outbox_events
                    SET done_at = ?, last_error = ?
                    WHERE event_id = ? AND done_at IS NULL
                    """,
                    (_utc_now_iso(), f"done:{reason}", event_id),
                )
                self._conn.commit()
                return True
            except Exception:
                if self._conn.in_transaction:
                    self._conn.rollback()
                raise

    def mark_outbox_dead_letter(self, event_id: str, reason: str) -> bool:
        with self._lock:
            if owner_guard_reason() is not None:
                return False
            self._begin()
            try:
                self._sql(
                    """
                    UPDATE outbox_events
                    SET done_at = ?, last_error = ?
                    WHERE event_id = ? AND done_at IS NULL
                    """,
                    (_utc_now_iso(), f"dead_letter:{reason}", event_id),
                )
                self._conn.commit()
                return True
            except Exception:
                if self._conn.in_transaction:
                    self._conn.rollback()
                raise

    def mark_outbox_error(self, event_id: str, message: str) -> bool:
        with self._lock:
            if owner_guard_reason() is not None:
                return False
            self._begin()
            try:
                self._sql(
                    "UPDATE outbox_events SET last_error = ? WHERE event_id = ? AND done_at IS NULL",
                    (message, event_id),
                )
                self._conn.commit()
                return True
            except Exception:
                if self._conn.in_transaction:
                    self._conn.rollback()
                raise

    def ledger_health_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return _health_snapshot(self._sql)

    def _insert_row_extras(
        self,
        build_id: str,
        scored_rows: Sequence[dict[str, Any]],
    ) -> None:
        for row in scored_rows:
            netuid = int(row["netuid"])
            signals = row.get("signals") or []
            if isinstance(signals, dict):
                signals = [{"signal": k, "impact": v} for k, v in signals.items()]
            if isinstance(signals, list):
                for sig in signals:
                    if not isinstance(sig, dict):
                        continue
                    self._sql(
                        """
                        INSERT OR REPLACE INTO scored_row_signals(build_id, netuid, signal, impact)
                        VALUES (?, ?, ?, ?)
                        """,
                        (
                            build_id,
                            netuid,
                            str(sig.get("signal") or sig.get("name") or ""),
                            float(sig.get("impact") or 0.0),
                        ),
                    )
            inputs = row.get("inputs")
            if inputs is None:
                inputs = {k: v for k, v in row.items() if k not in ("signals",)}
            blob = zlib.compress(
                json.dumps(inputs, sort_keys=True, default=str).encode("utf-8")
            )
            self._sql(
                """
                INSERT INTO scored_row_inputs(build_id, netuid, inputs_blob)
                VALUES (?, ?, ?)
                """,
                (build_id, netuid, blob),
            )

    def _supersede_pending_outbox_for_decision_seq(
        self, pick_date_utc: str, decision_seq: int
    ) -> None:
        """Drop pending mirrors for a retracted decision so drain cannot publish stale rows."""
        kinds = {
            "mirror_prediction_primary",
            "mirror_prediction_shadow",
            "mirror_decision",
        }
        rows = self._sql(
            """
            SELECT event_id, kind, payload_json FROM outbox_events
            WHERE pick_date_utc = ? AND done_at IS NULL
            """,
            (pick_date_utc,),
        ).fetchall()
        now = _utc_now_iso()
        for row in rows:
            if str(row["kind"]) not in kinds:
                continue
            try:
                payload = json.loads(str(row["payload_json"] or "{}"))
            except json.JSONDecodeError:
                continue
            raw_seq = payload.get("decision_seq")
            if raw_seq is None:
                continue
            if int(raw_seq) != int(decision_seq):
                continue
            self._sql(
                """
                UPDATE outbox_events
                SET done_at = ?, last_error = ?
                WHERE event_id = ? AND done_at IS NULL
                """,
                (now, "superseded:retraction", str(row["event_id"])),
            )

    def _insert_outbox_event(
        self,
        *,
        pick_date_utc: str,
        kind: str,
        payload: dict[str, Any],
    ) -> str:
        event_id = str(uuid.uuid4())
        self._sql(
            """
            INSERT INTO outbox_events(
              event_id, pick_date_utc, kind, payload_json, created_at
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (
                event_id,
                pick_date_utc,
                kind,
                json.dumps(payload, sort_keys=True, default=str),
                _utc_now_iso(),
            ),
        )
        return event_id

    def commit_daily_build(
        self,
        *,
        attempt_id: str,
        pick_date_utc: str,
        as_of: str,
        kind: str,
        netuid: Optional[int],
        prediction_id: Optional[str],
        scored_rows: Sequence[dict[str, Any]],
        feed_source_raw: Optional[str] = None,
        snapshot_status: Optional[str] = None,
        snapshot_degraded: bool = False,
        outbox_decision_row: Optional[dict[str, Any]] = None,
        outbox_prediction: Optional[dict[str, Any]] = None,
        outbox_shadow_prediction: Optional[dict[str, Any]] = None,
        horizon_hours: int = 24,
        is_cancelled: Optional[Callable[[], bool]] = None,
        build_provenance: Optional[dict[str, Any]] = None,
        decision_audit: Optional[dict[str, Any]] = None,
    ) -> CommitBuildResult:
        """One BEGIN IMMEDIATE for build, scored rows, decision, prediction, and outbox."""
        with self._lock:
            guard = owner_guard_reason()
            if guard is not None:
                return CommitBuildResult(ok=False, outcome="error", error=guard)
            if is_cancelled and is_cancelled():
                self.record_attempt_started(
                    attempt_id=attempt_id,
                    pick_date_utc=pick_date_utc,
                    feed_source_raw=feed_source_raw,
                    snapshot_status=snapshot_status,
                    snapshot_degraded=snapshot_degraded,
                )
                self.finalize_attempt(attempt_id, outcome="cancelled")
                return CommitBuildResult(ok=False, outcome="cancelled")

            self.record_attempt_started(
                attempt_id=attempt_id,
                pick_date_utc=pick_date_utc,
                feed_source_raw=feed_source_raw,
                snapshot_status=snapshot_status,
                snapshot_degraded=snapshot_degraded,
            )
            self._ensure_idle_transaction()
            self._begin()
            try:
                if is_cancelled and is_cancelled():
                    self._conn.rollback()
                    self.finalize_attempt(attempt_id, outcome="cancelled")
                    return CommitBuildResult(ok=False, outcome="cancelled")
                if owner_guard_reason() is not None:
                    self._conn.rollback()
                    return CommitBuildResult(ok=False, outcome="error", error="owner_guard_lost")

                refusal = self._refuse_terminal_if_needed(self._conn, pick_date_utc, kind)
                if refusal == "refused_terminal":
                    self._conn.rollback()
                    self.finalize_attempt(attempt_id, outcome="refused_terminal")
                    return CommitBuildResult(ok=False, outcome="refused_terminal")

                netuid_err = _non_long_netuid_error(kind, netuid)
                if netuid_err is not None:
                    self._conn.rollback()
                    self.finalize_attempt(attempt_id, outcome="error", error=netuid_err)
                    return CommitBuildResult(ok=False, outcome="error", error=netuid_err)

                if kind == "published_long":
                    if not _non_empty_prediction_id(prediction_id) or netuid is None or netuid <= 0:
                        self._conn.rollback()
                        err = "primary_prediction_required"
                        self.finalize_attempt(attempt_id, outcome="error", error=err)
                        return CommitBuildResult(ok=False, outcome="error", error=err)
                    if not scored_rows:
                        self._conn.rollback()
                        err = "scored_rows_required"
                        self.finalize_attempt(attempt_id, outcome="error", error=err)
                        return CommitBuildResult(ok=False, outcome="error", error=err)
                    if not _netuid_in_scored_rows(netuid, scored_rows):
                        self._conn.rollback()
                        err = "netuid_not_in_scored_rows"
                        self.finalize_attempt(attempt_id, outcome="error", error=err)
                        return CommitBuildResult(ok=False, outcome="error", error=err)

                prov = build_provenance or {}
                code_sha = str(prov.get("code_sha") or os.environ.get("DEPLOY_SHA") or "unknown")
                scorer_digest = str(prov.get("scorer_digest") or "")
                weights_json = _json_column(prov.get("weights_applied"), default={})
                da = decision_audit or {}
                (
                    conf_raw,
                    conf_pre,
                    conf_post,
                    conf_components_json,
                    publish_gate_val,
                    blockers_json,
                    red_team_json,
                ) = (
                    da.get("confidence_raw") if da.get("confidence_raw") is not None else 0.0,
                    da.get("confidence_pre_audit")
                    if da.get("confidence_pre_audit") is not None
                    else 0.0,
                    da.get("confidence_post_audit")
                    if da.get("confidence_post_audit") is not None
                    else 0.0,
                    _json_column(da.get("confidence_components"), default={}),
                    float(da.get("publish_gate") if da.get("publish_gate") is not None else 0.5),
                    _json_column(da.get("blockers"), default=[]),
                    _json_column(da.get("red_team"), default={}),
                )

                build_id = str(uuid.uuid4())
                self._sql(
                    """
                    INSERT INTO builds(
                      build_id, attempt_id, pick_date_utc, as_of, started_at,
                      feed_source_raw, horizon_hours, code_sha, scorer_digest,
                      weights_applied_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        build_id,
                        attempt_id,
                        pick_date_utc,
                        as_of,
                        _utc_now_iso(),
                        feed_source_raw,
                        int(horizon_hours),
                        code_sha,
                        scorer_digest,
                        weights_json,
                    ),
                )
                self._insert_scored_rows(build_id, scored_rows)
                self._insert_row_extras(build_id, scored_rows)

                seq = _next_seq(self._conn, pick_date_utc)
                decision_id = str(uuid.uuid4())
                self._sql(
                    """
                    INSERT INTO daily_decisions(
                      pick_date_utc, seq, decision_id, kind, build_id, netuid, row_kind,
                      confidence_raw, confidence_pre_audit, confidence_post_audit,
                      confidence_components_json, publish_gate, blockers_json, red_team_json
                    ) VALUES (?, ?, ?, ?, ?, ?, 'published', ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        pick_date_utc,
                        seq,
                        decision_id,
                        kind,
                        build_id,
                        netuid,
                        conf_raw,
                        conf_pre,
                        conf_post,
                        conf_components_json,
                        publish_gate_val,
                        blockers_json,
                        red_team_json,
                    ),
                )
                self._insert_display_blob(pick_date_utc, seq, outbox_decision_row)

                if kind == "published_long":
                    stored_prediction_id = str(prediction_id or "").strip()
                    self._sql(
                        """
                        INSERT INTO predictions(
                          prediction_id, pick_date_utc, decision_seq, netuid, kind,
                          horizon_type, status, row_kind, created_at
                        ) VALUES (?, ?, ?, ?, 'primary', 'day', 'pending', 'published', ?)
                        """,
                        (
                            stored_prediction_id,
                            pick_date_utc,
                            seq,
                            netuid,
                            _utc_now_iso(),
                        ),
                    )
                    if outbox_prediction:
                        self._insert_outbox_event(
                            pick_date_utc=pick_date_utc,
                            kind="mirror_prediction_primary",
                            payload={
                                "pick_date_utc": pick_date_utc,
                                "decision_seq": seq,
                                "prediction_id": stored_prediction_id,
                                "prediction": outbox_prediction,
                                "open_positions": True,
                            },
                        )
                elif kind == "model_hold" and outbox_shadow_prediction:
                    self._insert_outbox_event(
                        pick_date_utc=pick_date_utc,
                        kind="mirror_prediction_shadow",
                        payload={
                            "pick_date_utc": pick_date_utc,
                            "decision_seq": seq,
                            "prediction": outbox_shadow_prediction,
                            "open_positions": False,
                        },
                    )

                if outbox_decision_row:
                    self._insert_outbox_event(
                        pick_date_utc=pick_date_utc,
                        kind="mirror_decision",
                        payload={
                            "pick_date_utc": pick_date_utc,
                            "decision_seq": seq,
                            "daily_pick_row": outbox_decision_row,
                        },
                    )

                self._sql(
                    """
                    UPDATE build_attempts
                    SET finished_at = ?, outcome = 'committed', error = NULL
                    WHERE attempt_id = ?
                    """,
                    (_utc_now_iso(), attempt_id),
                )
                decision_row = self._sql(
                    "SELECT * FROM daily_decisions WHERE pick_date_utc = ? AND seq = ?",
                    (pick_date_utc, seq),
                ).fetchone()
                self._conn.commit()
                return CommitBuildResult(
                    ok=True,
                    outcome="committed",
                    decision=_row_to_decision(decision_row),
                )
            except Exception as exc:
                if self._conn.in_transaction:
                    self._conn.rollback()
                try:
                    self.finalize_attempt(attempt_id, outcome="error", error=str(exc))
                except Exception:
                    pass
                raise

    def insert_outcome(
        self,
        *,
        build_id: str,
        pick_date_utc: str,
        netuid: int,
        horizon_days: int,
        rule_version: int,
        row_kind: str,
        grade_status: str,
        return_pct: Optional[float] = None,
        universe_median_low: Optional[float] = None,
        universe_median_high: Optional[float] = None,
    ) -> None:
        with self._lock:
            guard = owner_guard_reason()
            if guard is not None:
                raise LedgerWriteRefused(guard)
            self._begin()
            try:
                self._sql(
                    """
                    INSERT INTO daily_outcomes(
                      build_id, netuid, horizon_days, rule_version, pick_date_utc,
                      row_kind, grade_status, return_pct,
                      universe_median_low, universe_median_high
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        build_id,
                        netuid,
                        horizon_days,
                        rule_version,
                        pick_date_utc,
                        row_kind,
                        grade_status,
                        return_pct,
                        universe_median_low,
                        universe_median_high,
                    ),
                )
                self._conn.commit()
            except Exception:
                if self._conn.in_transaction:
                    self._conn.rollback()
                raise
