"""
Whale Intelligence Service

Tracks wallet behavior across six dimensions:

1. **Ruggers** — fast flippers to avoid (sell within 6h/24h/72h)
2. **Alpha Whales** — highest win-rate + return % on closed trades
3. **Market Movers** — largest price impact on small/mid-cap subnets
4. **Early Movers** — enter before major moves (leading indicator)
5. **Conviction Holders** — long holds with positive outcomes (smart money)
6. **Rotators** — systematic cross-subnet capital rotation

All dimensions share one event ledger and per-wallet profile store.
"""

from __future__ import annotations

import functools
import hashlib
import json
import logging
import os
import sqlite3
import statistics
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from fetchers._sqlite import db_conn, ensure_schema, write_conn
from internal.whales.classifiers import classify_wallet, score_dimensions

_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY, event_key TEXT UNIQUE, netuid INTEGER, ts REAL, body TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS events_ts ON events(ts);
CREATE INDEX IF NOT EXISTS events_netuid_ts ON events(netuid, ts);
CREATE TABLE IF NOT EXISTS closed_trades (id INTEGER PRIMARY KEY, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS open_positions (key TEXT PRIMARY KEY, netuid INTEGER, body TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS open_positions_netuid ON open_positions(netuid);
CREATE TABLE IF NOT EXISTS profiles (wallet TEXT PRIMARY KEY, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, body TEXT NOT NULL);
"""

_logger = logging.getLogger(__name__)

DEFAULT_CONFIG_PATH = os.environ.get("WHALES_CONFIG_PATH", "config/whales.json")
DEFAULT_DATA_PATH = os.environ.get("WHALES_DATA_PATH", "data/whale_intelligence.json")

TRACKING_DIMENSIONS = [
    "ruggers",
    "alpha_whales",
    "market_movers",
    "early_movers",
    "conviction_holders",
    "rotators",
]


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _norm_side(side: str) -> str:
    s = (side or "").strip().lower()
    if s == "stake":
        return "buy"
    if s == "unstake":
        return "sell"
    return s


def _event_key(
    wallet: str,
    netuid: int,
    side: str,
    amount_tao: float,
    timestamp: str,
    tx_hash: Optional[str],
) -> str:
    w = (wallet or "").strip()
    s = _norm_side(side)
    amt = round(float(amount_tao or 0), 4)
    tx = str(tx_hash).strip().lower() if tx_hash is not None else ""
    if tx:
        return f"tx:{tx}|{w}|{netuid}|{s}|{amt}"
    raw = f"{w}|{netuid}|{s}|{amt}|{timestamp}"
    return "h:" + hashlib.sha1(raw.encode("utf-8"), usedforsecurity=False).hexdigest()


def _event_key_from_row(event: Dict[str, Any]) -> str:
    try:
        netuid = int(event.get("netuid"))
    except (TypeError, ValueError):
        netuid = -1
    try:
        amount = float(event.get("amount_tao") or 0)
    except (TypeError, ValueError):
        amount = 0.0
    return _event_key(
        str(event.get("wallet") or ""),
        netuid,
        str(event.get("side") or ""),
        amount,
        str(event.get("timestamp") or ""),
        event.get("tx_hash"),
    )


def get_whale_service(
    config_path: Optional[str] = None,
    data_path: Optional[str] = None,
) -> "WhaleIntelligenceService":
    """Process singleton for default prod paths; explicit paths for tests."""
    if config_path is not None or data_path is not None:
        return WhaleIntelligenceService(config_path=config_path, data_path=data_path)
    return WhaleIntelligenceService()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_iso(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def _hours_between(start: str, end: str) -> float:
    a = _parse_iso(start)
    b = _parse_iso(end)
    if not a or not b:
        return 0.0
    return max(0.0, (b - a).total_seconds() / 3600.0)


def _return_pct(entry_price: Optional[float], exit_price: Optional[float]) -> Optional[float]:
    if entry_price and exit_price and entry_price > 0:
        return round((exit_price - entry_price) / entry_price * 100.0, 2)
    return None


def _short_ss58(wallet: str, head: int = 4, tail: int = 4) -> str:
    w = (wallet or "").strip()
    if len(w) <= head + tail + 1:
        return w
    return f"{w[:head]}…{w[-tail:]}"


def _fmt_tao(amount: float) -> str:
    if amount >= 100:
        return f"{amount:,.0f}"
    if amount >= 10:
        return f"{amount:,.1f}"
    return f"{amount:,.2f}"


def _day_whale_chip(row: Dict[str, Any], *, include_slip: bool) -> str:
    side = str(row.get("side") or "buy")
    amt = _fmt_tao(float(row.get("amount_tao") or 0))
    short = row.get("wallet_short") or _short_ss58(str(row.get("wallet") or ""))
    base = f"Day whale · {amt}τ {side} · {short}"
    slip = row.get("slip_pct")
    if include_slip and slip is not None:
        return f"{base} · ~{float(slip):.2f}% float"
    return base


def _slip_day_chip(row: Dict[str, Any]) -> str:
    side = str(row.get("side") or "buy")
    amt = _fmt_tao(float(row.get("amount_tao") or 0))
    short = row.get("wallet_short") or _short_ss58(str(row.get("wallet") or ""))
    slip = row.get("slip_pct")
    if slip is not None:
        return f"Biggest slip · ~{float(slip):.2f}% float · {amt}τ {side} · {short}"
    return f"Biggest slip · {amt}τ {side} · {short}"


def _dumps(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"))


def _one_snapshot(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Every read inside ``fn`` sees the same state, also when the other process writes meanwhile."""
    @functools.wraps(fn)
    def wrapper(self: "WhaleIntelligenceService", *args: Any, **kwargs: Any) -> Any:
        with self._read():
            return fn(self, *args, **kwargs)

    return wrapper


class WhaleIntelligenceService:
    """Central whale tracking service with multi-dimensional leaderboards."""

    _singleton: Optional["WhaleIntelligenceService"] = None
    _singleton_lock = threading.Lock()

    def __new__(
        cls,
        config_path: Optional[str] = None,
        data_path: Optional[str] = None,
    ):
        if config_path is not None or data_path is not None:
            return super().__new__(cls)
        with cls._singleton_lock:
            if cls._singleton is None:
                cls._singleton = super().__new__(cls)
            return cls._singleton

    def __init__(
        self,
        config_path: Optional[str] = None,
        data_path: Optional[str] = None,
    ):
        custom_paths = config_path is not None or data_path is not None
        if not custom_paths:
            with self._singleton_lock:
                if getattr(self, "_whale_service_ready", False):
                    return
                self._init_store(config_path, data_path)
                self._whale_service_ready = True
            return
        self._init_store(config_path, data_path)
        self._whale_service_ready = True

    def _init_store(
        self,
        config_path: Optional[str],
        data_path: Optional[str],
    ) -> None:
        self.config_path = config_path or os.environ.get("WHALES_CONFIG_PATH", "config/whales.json")
        self.data_path = data_path or os.environ.get("WHALES_DATA_PATH", "data/whale_intelligence.json")
        self.db_path = os.path.abspath(os.path.splitext(self.data_path)[0] + ".db")
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        self._tx = threading.local()
        self.config = self._load_config()
        ensure_schema(self.db_path, lambda conn: conn.executescript(_SCHEMA))
        self._import_json_once()
        self._restore_tx_legs_once()

    def _restore_tx_legs_once(self) -> None:
        done = "SELECT 1 FROM meta WHERE key='tx_leg_keys'"
        hash_only = "SELECT id, body FROM events WHERE event_key LIKE 'tx:%' AND instr(event_key, '|') = 0"
        with self._read() as conn:
            marked = conn.execute(done).fetchone() is not None
            if marked and conn.execute(hash_only).fetchone() is None:
                return
        events: Any = []
        json_readable = True
        if not marked and os.path.exists(self.data_path):
            try:
                with open(self.data_path, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                if not isinstance(raw, dict):
                    raise ValueError(f"root must be a JSON object, got {type(raw).__name__}")
                events = raw.get("events")
            except (ValueError, OSError) as exc:
                _logger.error("whale ledger %s unreadable, event restore waits: %s", self.data_path, exc)
                json_readable = False
        with self.transaction():
            conn = self._tx.conn
            for row_id, body in conn.execute(hash_only).fetchall():
                new_key = _event_key_from_row(json.loads(body))
                cur = conn.execute(
                    "UPDATE OR IGNORE events SET event_key=? WHERE id=?",
                    (new_key, row_id),
                )
                if cur.rowcount == 0:
                    conn.execute("DELETE FROM events WHERE id=?", (row_id,))
            if not json_readable or conn.execute(done).fetchone():
                return
            cutoff = self._event_retention_cutoff()
            added = 0
            for ev in events if isinstance(events, list) else []:
                if not isinstance(ev, dict) or not str(ev.get("tx_hash") or "").strip():
                    continue
                ts = _parse_iso(ev.get("timestamp"))
                if cutoff is not None and ts is not None and ts < cutoff:
                    continue
                added += self._insert_event(conn, _event_key_from_row(ev), ev)
            conn.execute("INSERT INTO meta VALUES ('tx_leg_keys','true')")
        _logger.warning("whale events restored from %s: %d", self.data_path, added)

    def _load_config(self) -> Dict[str, Any]:
        defaults = {
            "flip_thresholds_hours": [6, 24, 72],
            "min_flip_count": 2,
            "min_tao_notional": 50.0,
            "rugger_risk_threshold": 0.65,
            "alert_before_exit_hours": 2.0,
            "small_cap_stake_threshold_tao": 400000,
            "small_cap_max_market_cap_rank": 80,
            "alpha_min_closed_trades": 3,
            "alpha_min_win_rate": 0.55,
            "market_mover_min_impact_score": 0.4,
            "early_mover_horizon_hours": 24,
            "early_mover_min_move_pct": 8.0,
            "conviction_min_hold_hours": 72,
            "rotator_min_subnets": 4,
            "rotator_window_days": 30,
            "leaderboard_limit": 50,
        }
        if os.path.exists(self.config_path):
            try:
                with open(self.config_path, "r") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    defaults.update(loaded)
            except Exception:
                pass
        return defaults

    def _import_json_once(self) -> None:
        """Load the old JSON ledger into rows once. The file itself stays as it was."""
        with self._read() as conn:
            if conn.execute("SELECT 1 FROM meta WHERE key='imported'").fetchone():
                return
        if not os.path.exists(self.data_path):
            return
        try:
            with open(self.data_path, "r", encoding="utf-8") as f:
                raw = json.load(f)
        except (ValueError, OSError) as exc:
            _logger.error("whale ledger %s is not valid JSON, starting empty: %s", self.data_path, exc)
            return
        if not isinstance(raw, dict):
            _logger.error(
                "whale ledger %s root must be a JSON object, got %s, starting empty",
                self.data_path,
                type(raw).__name__,
            )
            return
        events_raw = raw.get("events")
        closed_raw = raw.get("closed_trades")
        positions_raw = raw.get("open_positions")
        profiles_raw = raw.get("profiles")
        with self.transaction():
            conn = self._tx.conn
            if conn.execute("SELECT 1 FROM meta WHERE key='imported'").fetchone():
                return
            has_rows = conn.execute(
                "SELECT EXISTS(SELECT 1 FROM events) OR EXISTS(SELECT 1 FROM open_positions) "
                "OR EXISTS(SELECT 1 FROM closed_trades) OR EXISTS(SELECT 1 FROM profiles)"
            ).fetchone()[0]
            if has_rows:
                conn.execute("INSERT OR REPLACE INTO meta VALUES ('imported','true')")
                return
            if isinstance(events_raw, list):
                def _event_tuples():
                    for ev in events_raw:
                        if not isinstance(ev, dict):
                            continue
                        ts = _parse_iso(ev.get("timestamp"))
                        yield (_event_key_from_row(ev), ev.get("netuid"), ts.timestamp() if ts else None, _dumps(ev))
                conn.executemany(
                    "INSERT OR IGNORE INTO events(event_key,netuid,ts,body) VALUES (?,?,?,?)",
                    _event_tuples(),
                )
            if isinstance(closed_raw, list):
                conn.executemany(
                    "INSERT INTO closed_trades(body) VALUES (?)",
                    ((_dumps(t),) for t in closed_raw if isinstance(t, dict)),
                )
            if isinstance(positions_raw, dict):
                conn.executemany(
                    "INSERT INTO open_positions VALUES (?,?,?) "
                    "ON CONFLICT(key) DO UPDATE SET netuid=excluded.netuid, body=excluded.body",
                    (
                        (str(key), pos.get("netuid"), _dumps(pos))
                        for key, pos in positions_raw.items()
                        if isinstance(pos, dict)
                    ),
                )
            if isinstance(profiles_raw, dict):
                conn.executemany(
                    "INSERT INTO profiles VALUES (?,?) "
                    "ON CONFLICT(wallet) DO UPDATE SET body=excluded.body",
                    (
                        (str(wallet), _dumps(profile))
                        for wallet, profile in profiles_raw.items()
                        if isinstance(profile, dict)
                    ),
                )
            conn.execute("INSERT INTO meta VALUES ('imported','true')")
            conn.execute("INSERT OR REPLACE INTO meta VALUES ('updated_at',?)", (_dumps(raw.get("updated_at")),))

    @contextmanager
    def _read(self) -> Iterator[sqlite3.Connection]:
        """The open transaction's connection, else one read snapshot that nested reads share."""
        conn = getattr(self._tx, "conn", None) or getattr(self._tx, "reading", None)
        if conn is not None:
            yield conn
            return
        with db_conn(self.db_path) as conn:
            conn.execute("BEGIN")
            self._tx.reading = conn
            try:
                yield conn
            finally:
                self._tx.reading = None
                conn.rollback()

    @contextmanager
    def transaction(self) -> Iterator["WhaleIntelligenceService"]:
        """One BEGIN IMMEDIATE transaction. A nested call is a savepoint: if it fails, only its rows go."""
        outer = getattr(self._tx, "conn", None)
        if outer is not None:
            self._require_open(outer)
            prev_dirty = self._tx.dirty
            outer.execute("SAVEPOINT nested")
            try:
                yield self
            except BaseException:
                self._tx.dirty = prev_dirty
                if outer.in_transaction:
                    outer.execute("ROLLBACK TO nested")
                    outer.execute("RELEASE nested")
                raise
            self._require_open(outer)
            outer.execute("RELEASE nested")
            return
        with write_conn(self.db_path) as conn:
            self._tx.conn, self._tx.dirty = conn, False
            try:
                yield self
                self._require_open(conn)
                if self._tx.dirty:
                    cutoff = self._event_retention_cutoff()
                    if cutoff is not None:
                        conn.execute("DELETE FROM events WHERE ts < ?", (cutoff.timestamp(),))
                    conn.execute("INSERT OR REPLACE INTO meta VALUES ('updated_at',?)", (_dumps(_now_iso()),))
            finally:
                self._tx.conn = None

    batch = transaction

    @staticmethod
    def _require_open(conn: sqlite3.Connection) -> None:
        """A full disk makes SQLite drop the whole transaction. Nothing may be saved after that."""
        if not conn.in_transaction:
            raise sqlite3.OperationalError("the whale write was rolled back by SQLite")

    def _event_retention_cutoff(self) -> Optional[datetime]:
        days = _env_int("WHALE_EVENT_RETENTION_DAYS", 90)
        if days <= 0:
            return None
        return datetime.now(timezone.utc) - timedelta(days=days)

    def _insert_event(self, conn: sqlite3.Connection, key: str, event: Dict[str, Any]) -> bool:
        ts = _parse_iso(event.get("timestamp"))
        cur = conn.execute(
            "INSERT OR IGNORE INTO events(event_key,netuid,ts,body) VALUES (?,?,?,?)",
            (key, event.get("netuid"), ts.timestamp() if ts else None, _dumps(event)),
        )
        self._tx.dirty = self._tx.dirty or cur.rowcount > 0
        return cur.rowcount > 0

    def _put_position(self, conn: sqlite3.Connection, key: str, pos: Dict[str, Any]) -> None:
        conn.execute(
            "INSERT INTO open_positions VALUES (?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET netuid=excluded.netuid, body=excluded.body",
            (key, pos.get("netuid"), _dumps(pos)),
        )
        self._tx.dirty = True

    def _put_profile(self, conn: sqlite3.Connection, wallet: str, profile: Dict[str, Any]) -> None:
        conn.execute(
            "INSERT INTO profiles VALUES (?,?) ON CONFLICT(wallet) DO UPDATE SET body=excluded.body",
            (wallet, _dumps(profile)),
        )
        self._tx.dirty = True

    def events_since(self, since: datetime, netuid: Optional[int] = None) -> List[Dict[str, Any]]:
        where, args = ("ts >= ?", [since.timestamp()])
        if netuid is not None:
            where, args = where + " AND netuid = ?", args + [int(netuid)]
        with self._read() as conn:
            rows = conn.execute(f"SELECT body FROM events WHERE {where} ORDER BY id", args)  # nosec B608
            return [json.loads(body) for (body,) in rows]

    def _positions(self, netuid: Optional[int] = None) -> List[Dict[str, Any]]:
        where, args = ("1", ()) if netuid is None else ("netuid = ?", (int(netuid),))
        with self._read() as conn:
            rows = conn.execute(f"SELECT body FROM open_positions WHERE {where} ORDER BY rowid", args)  # nosec B608
            return [json.loads(body) for (body,) in rows]

    def _profiles(self) -> Dict[str, Dict[str, Any]]:
        with self._read() as conn:
            return {w: json.loads(b) for w, b in conn.execute("SELECT wallet, body FROM profiles ORDER BY rowid")}

    def _position_key(self, wallet: str, netuid: int) -> str:
        return f"{wallet}:{netuid}"

    def record_event(
        self,
        wallet: str,
        netuid: int,
        side: str,
        amount_tao: float,
        timestamp: Optional[str] = None,
        source: str = "manual",
        tx_hash: Optional[str] = None,
        subnet_name: Optional[str] = None,
        entry_price: Optional[float] = None,
        exit_price: Optional[float] = None,
        market_cap_rank: Optional[int] = None,
        total_stake_tao: Optional[float] = None,
        price_change_after_hours: Optional[float] = None,
        slippage_pct: Optional[float] = None,
        min_notional: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Record a buy/sell event and update wallet intelligence."""
        with self.transaction():
            return self._record_event_impl(
                wallet=wallet,
                netuid=netuid,
                side=side,
                amount_tao=amount_tao,
                timestamp=timestamp,
                source=source,
                tx_hash=tx_hash,
                subnet_name=subnet_name,
                entry_price=entry_price,
                exit_price=exit_price,
                market_cap_rank=market_cap_rank,
                total_stake_tao=total_stake_tao,
                price_change_after_hours=price_change_after_hours,
                slippage_pct=slippage_pct,
                min_notional=min_notional,
            )

    def _record_event_impl(
        self,
        wallet: str,
        netuid: int,
        side: str,
        amount_tao: float,
        timestamp: Optional[str] = None,
        source: str = "manual",
        tx_hash: Optional[str] = None,
        subnet_name: Optional[str] = None,
        entry_price: Optional[float] = None,
        exit_price: Optional[float] = None,
        market_cap_rank: Optional[int] = None,
        total_stake_tao: Optional[float] = None,
        price_change_after_hours: Optional[float] = None,
        slippage_pct: Optional[float] = None,
        min_notional: Optional[float] = None,
    ) -> Dict[str, Any]:
        side_norm = _norm_side(side)
        if side_norm not in ("buy", "sell"):
            raise ValueError("side must be buy or sell")

        wallet = wallet.strip()
        if not wallet:
            raise ValueError("wallet is required")

        ts = timestamp or _now_iso()
        retention_cutoff = self._event_retention_cutoff()
        if retention_cutoff is not None:
            event_ts = _parse_iso(ts)
            if event_ts is not None and event_ts < retention_cutoff:
                return {
                    "status": "ignored",
                    "reason": "older_than_retention",
                    "timestamp": ts,
                }
        try:
            floor = float(min_notional) if min_notional is not None else float(
                self.config.get("min_tao_notional", 50.0)
            )
        except (TypeError, ValueError):
            floor = float(self.config.get("min_tao_notional", 50.0))
        if amount_tao < floor:
            return {"status": "ignored", "reason": "below_min_notional", "amount_tao": amount_tao}

        ev_key = _event_key(
            wallet, int(netuid), side_norm, round(float(amount_tao), 4), ts, tx_hash
        )
        event = {
            "wallet": wallet,
            "netuid": int(netuid),
            "side": side_norm,
            "amount_tao": round(float(amount_tao), 4),
            "timestamp": ts,
            "source": source,
            "tx_hash": tx_hash,
            "subnet_name": subnet_name,
            "entry_price": entry_price,
            "exit_price": exit_price,
            "market_cap_rank": market_cap_rank,
            "total_stake_tao": total_stake_tao,
            "price_change_after_hours": price_change_after_hours,
            "slippage_pct": round(float(slippage_pct), 4) if slippage_pct is not None else None,
        }
        conn = self._tx.conn
        if not self._insert_event(conn, ev_key, event):
            return {"status": "ignored", "reason": "duplicate", "event_key": ev_key}

        closed_trade = None
        pos_key = self._position_key(wallet, netuid)

        if side_norm == "buy":
            self._put_position(conn, pos_key, {
                "wallet": wallet,
                "netuid": int(netuid),
                "entry_ts": ts,
                "amount_tao": round(float(amount_tao), 4),
                "subnet_name": subnet_name,
                "entry_price": entry_price,
                "market_cap_rank": market_cap_rank,
                "total_stake_tao": total_stake_tao,
            })
        else:
            found = conn.execute("SELECT body FROM open_positions WHERE key=?", (pos_key,)).fetchone()
            if found:
                entry = json.loads(found[0])
                conn.execute("DELETE FROM open_positions WHERE key=?", (pos_key,))
                hold_hours = _hours_between(entry.get("entry_ts", ts), ts)
                ep = entry.get("entry_price") or entry_price
                xp = exit_price
                ret = _return_pct(ep, xp)
                stake = float(entry.get("total_stake_tao") or total_stake_tao or 0)
                amt = float(entry.get("amount_tao") or amount_tao)
                impact = self._compute_impact_score(amt, stake, market_cap_rank or entry.get("market_cap_rank"))
                closed_trade = {
                    "wallet": wallet,
                    "netuid": int(netuid),
                    "subnet_name": subnet_name or entry.get("subnet_name"),
                    "entry_ts": entry.get("entry_ts"),
                    "exit_ts": ts,
                    "hold_hours": round(hold_hours, 2),
                    "amount_tao": round(amt, 4),
                    "entry_price": ep,
                    "exit_price": xp,
                    "return_pct": ret,
                    "won": ret > 0 if ret is not None else None,
                    "market_cap_rank": market_cap_rank or entry.get("market_cap_rank"),
                    "impact_score": impact,
                    "price_change_after_entry": price_change_after_hours,
                    "source": source,
                }
                conn.execute("INSERT INTO closed_trades(body) VALUES (?)", (_dumps(closed_trade),))
                self._update_profile(wallet, closed_trade)

        return {
            "status": "recorded",
            "event": event,
            "closed_trade": closed_trade,
            "profile": self.get_profile(wallet),
        }

    def _compute_impact_score(
        self,
        amount_tao: float,
        total_stake_tao: float,
        market_cap_rank: Optional[int],
    ) -> float:
        """Estimate how much a wallet moves a small-cap subnet."""
        rank = market_cap_rank or 999
        max_rank = int(self.config.get("small_cap_max_market_cap_rank", 80))
        if rank > max_rank:
            return 0.0
        if total_stake_tao > 0:
            stake_ratio = min(1.0, amount_tao / total_stake_tao)
        else:
            stake_ratio = min(1.0, amount_tao / float(self.config.get("small_cap_stake_threshold_tao", 400000)))
        rank_factor = max(0.0, 1.0 - (rank / max_rank))
        return round(min(1.0, stake_ratio * 0.6 + rank_factor * 0.4), 3)

    def _update_profile(self, wallet: str, trade: Dict[str, Any]) -> None:
        profile = self.get_profile(wallet) or (
            {
                "wallet": wallet,
                "first_seen": trade.get("entry_ts"),
                "last_seen": trade.get("exit_ts"),
                "closed_trades": 0,
                "wins": 0,
                "losses": 0,
                "win_rate": 0.0,
                "avg_return_pct": None,
                "returns_pct": [],
                "hold_hours": [],
                "impact_scores": [],
                "early_moves": 0,
                "subnets": [],
                "subnet_timeline": [],
                "total_volume_tao": 0.0,
                "classifications": [],
                "scores": {},
                "tags": [],
            }
        )

        profile["closed_trades"] = int(profile.get("closed_trades", 0)) + 1
        profile["last_seen"] = trade.get("exit_ts")
        profile["total_volume_tao"] = round(
            float(profile.get("total_volume_tao", 0)) + float(trade.get("amount_tao", 0)), 2
        )

        hold = float(trade.get("hold_hours", 0))
        profile.setdefault("hold_hours", []).append(hold)
        profile["hold_hours"] = profile["hold_hours"][-100:]

        ret = trade.get("return_pct")
        if ret is not None:
            profile.setdefault("returns_pct", []).append(float(ret))
            profile["returns_pct"] = profile["returns_pct"][-100:]
            if ret > 0:
                profile["wins"] = int(profile.get("wins", 0)) + 1
            else:
                profile["losses"] = int(profile.get("losses", 0)) + 1

        impact = trade.get("impact_score", 0)
        if impact:
            profile.setdefault("impact_scores", []).append(float(impact))
            profile["impact_scores"] = profile["impact_scores"][-50:]

        pca = trade.get("price_change_after_entry")
        horizon = float(self.config.get("early_mover_horizon_hours", 24))
        min_move = float(self.config.get("early_mover_min_move_pct", 8.0))
        if hold <= horizon and pca is not None and abs(float(pca)) >= min_move:
            if (ret is not None and ret > 0) or (float(pca) > 0 and trade.get("entry_price")):
                profile["early_moves"] = int(profile.get("early_moves", 0)) + 1

        nuid = trade.get("netuid")
        subnets = profile.setdefault("subnets", [])
        if nuid is not None and nuid not in subnets:
            subnets.append(nuid)

        timeline = profile.setdefault("subnet_timeline", [])
        timeline.append({"netuid": nuid, "ts": trade.get("exit_ts"), "side": "sell"})
        profile["subnet_timeline"] = timeline[-200:]

        closed = profile["closed_trades"]
        wins = profile.get("wins", 0)
        profile["win_rate"] = round(wins / closed, 3) if closed else 0.0
        rets = profile.get("returns_pct", [])
        profile["avg_return_pct"] = round(statistics.mean(rets), 2) if rets else None
        profile["median_hold_hours"] = round(statistics.median(profile["hold_hours"]), 2) if profile["hold_hours"] else None
        profile["avg_impact_score"] = (
            round(statistics.mean(profile["impact_scores"]), 3) if profile.get("impact_scores") else 0.0
        )

        profile["scores"] = score_dimensions(profile, self.config)
        profile["classifications"] = classify_wallet(profile, self.config)
        profile["tags"] = profile["classifications"]
        profile["is_rugger"] = "ruggers" in profile["classifications"]
        profile["is_alpha_whale"] = "alpha_whales" in profile["classifications"]
        profile["is_market_mover"] = "market_movers" in profile["classifications"]
        profile["is_early_mover"] = "early_movers" in profile["classifications"]
        profile["is_conviction_holder"] = "conviction_holders" in profile["classifications"]
        profile["is_rotator"] = "rotators" in profile["classifications"]
        self._put_profile(self._tx.conn, wallet, profile)

    def get_leaderboard(self, category: str, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        return self._rank(list(self._profiles().values()), category, limit)

    def _rank(
        self, everyone: List[Dict[str, Any]], category: str, limit: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        limit = limit or int(self.config.get("leaderboard_limit", 50))
        if category not in TRACKING_DIMENSIONS:
            raise ValueError(f"Unknown category: {category}")

        profiles = [
            p for p in everyone
            if category in p.get("classifications", [])
        ]

        sort_keys = {
            "ruggers": lambda p: (p.get("scores", {}).get("rugger_risk", 0), p.get("closed_trades", 0)),
            "alpha_whales": lambda p: (p.get("win_rate", 0), p.get("avg_return_pct") or 0),
            "market_movers": lambda p: (p.get("avg_impact_score", 0), p.get("total_volume_tao", 0)),
            "early_movers": lambda p: (p.get("early_moves", 0), p.get("win_rate", 0)),
            "conviction_holders": lambda p: (p.get("median_hold_hours") or 0, p.get("win_rate", 0)),
            "rotators": lambda p: (len(p.get("subnets", [])), p.get("win_rate", 0)),
        }
        profiles.sort(key=sort_keys[category], reverse=True)
        return profiles[:limit]

    def get_all_leaderboards(self, limit: Optional[int] = None) -> Dict[str, List[Dict[str, Any]]]:
        everyone = list(self._profiles().values())
        return {cat: self._rank(everyone, cat, limit) for cat in TRACKING_DIMENSIONS}

    def get_profile(self, wallet: str) -> Optional[Dict[str, Any]]:
        with self._read() as conn:
            found = conn.execute("SELECT body FROM profiles WHERE wallet=?", ((wallet or "").strip(),)).fetchone()
        return json.loads(found[0]) if found else None

    def log_subnet_owner(self, wallet: str, netuid: int) -> None:
        """Upsert owner wallet profile with last-owned subnet tracking."""
        with self.transaction():
            self._log_subnet_owner_impl(wallet, netuid)

    def _log_subnet_owner_impl(self, wallet: str, netuid: int) -> None:
        wallet = (wallet or "").strip()
        if not wallet:
            return
        touch_seconds = _env_int("WHALE_PROFILE_TOUCH_SECONDS", 3600)
        profile = self.get_profile(wallet) or (
            {
                "wallet": wallet,
                "first_seen": _now_iso(),
                "last_seen": _now_iso(),
                "rug_count": 0,
                "owner_netuids": [],
            }
        )
        nu = int(netuid)
        owner_netuids = profile.setdefault("owner_netuids", [])
        already = nu in owner_netuids
        last_seen = _parse_iso(profile.get("last_seen"))
        now = datetime.now(timezone.utc)
        touch_due = (
            last_seen is None
            or (now - last_seen).total_seconds() >= float(touch_seconds)
        )
        if already and not touch_due:
            return

        profile["last_owner_netuid"] = nu
        if not already:
            owner_netuids.append(nu)
        profile["last_seen"] = _now_iso()
        self._put_profile(self._tx.conn, wallet, profile)

    def log_subnet_owners(self, pairs: List[Tuple[str, int]]) -> None:
        """Batch owner upserts for pump-style scans (one save when nested in batch())."""
        with self.transaction():
            for wallet, netuid in pairs:
                self._log_subnet_owner_impl(wallet, netuid)

    def record_rug_alert(self, wallet: str, netuid: int) -> int:
        """Increment rug_count on owner profile; simple per-evaluation bump."""
        with self.transaction():
            return self._record_rug_alert_impl(wallet, netuid)

    def _record_rug_alert_impl(self, wallet: str, netuid: int) -> int:
        wallet = (wallet or "").strip()
        if not wallet:
            return 0
        profile = self.get_profile(wallet) or (
            {
                "wallet": wallet,
                "first_seen": _now_iso(),
                "last_seen": _now_iso(),
                "rug_count": 0,
            }
        )
        profile["rug_count"] = int(profile.get("rug_count") or 0) + 1
        profile["last_seen"] = _now_iso()
        self._put_profile(self._tx.conn, wallet, profile)
        return int(profile["rug_count"])

    def get_rug_count(self, wallet: str) -> int:
        profile = self.get_profile(wallet)
        if not profile:
            return 0
        return int(profile.get("rug_count") or 0)

    def get_rugger_watchlist(self, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        return self.get_leaderboard("ruggers", limit)

    @_one_snapshot
    def get_active_alerts(self) -> Dict[str, Any]:
        """Alerts: rugger exits imminent + alpha whale new entries."""
        now = datetime.now(timezone.utc)
        rugger_alerts = []
        follow_alerts = []
        with self._read() as conn:
            joined = conn.execute(
                "SELECT op.body, p.body FROM open_positions op "
                "LEFT JOIN profiles p ON p.wallet = TRIM(json_extract(op.body, '$.wallet')) "
                "ORDER BY op.rowid"
            ).fetchall()

        for pos_body, prof_body in joined:
            pos = json.loads(pos_body)
            wallet = pos.get("wallet")
            profile = json.loads(prof_body) if prof_body else {}
            classifications = profile.get("classifications", [])
            entry_ts = _parse_iso(pos.get("entry_ts"))
            hold_so_far = (now - entry_ts).total_seconds() / 3600.0 if entry_ts else 0.0

            base = {
                "wallet": wallet,
                "netuid": pos.get("netuid"),
                "subnet_name": pos.get("subnet_name"),
                "entry_ts": pos.get("entry_ts"),
                "amount_tao": pos.get("amount_tao"),
                "hold_hours_so_far": round(hold_so_far, 2),
            }

            if "ruggers" in classifications:
                median_hold = profile.get("median_hold_hours") or 24.0
                alert_before = float(self.config.get("alert_before_exit_hours", 2.0))
                estimated_exit_in = max(0.0, median_hold - hold_so_far)
                rugger_alerts.append({
                    **base,
                    "type": "rugger_exit_warning",
                    "median_hold_hours": median_hold,
                    "estimated_exit_in_hours": round(estimated_exit_in, 2),
                    "urgency": "high" if estimated_exit_in <= alert_before else "medium",
                    "recommendation": "do_not_follow",
                })
            elif "alpha_whales" in classifications or "early_movers" in classifications:
                follow_alerts.append({
                    **base,
                    "type": "smart_money_entry",
                    "classifications": classifications,
                    "win_rate": profile.get("win_rate"),
                    "avg_return_pct": profile.get("avg_return_pct"),
                    "recommendation": "consider_following",
                })

        rugger_alerts.sort(key=lambda a: a.get("estimated_exit_in_hours", 999))
        return {
            "rugger_alerts": rugger_alerts,
            "follow_alerts": follow_alerts,
            "total": len(rugger_alerts) + len(follow_alerts),
        }

    def _ledger_has_data(self) -> bool:
        with self._read() as conn:
            return bool(conn.execute("SELECT EXISTS(SELECT 1 FROM events) OR EXISTS(SELECT 1 FROM profiles)").fetchone()[0])

    def _ledger_honesty(self) -> Dict[str, Any]:
        has_data = self._ledger_has_data()
        return {
            "data_available": has_data,
            "source": "ledger",
            "reason": None if has_data else "no_events",
        }

    @_one_snapshot
    def get_subnet_flow(self, netuid: int) -> Dict[str, Any]:
        by_class: Dict[str, List[Dict[str, Any]]] = {c: [] for c in TRACKING_DIMENSIONS}
        with self._read() as conn:
            joined = conn.execute(
                "SELECT op.body, p.body FROM open_positions op "
                "LEFT JOIN profiles p ON p.wallet = TRIM(json_extract(op.body, '$.wallet')) "
                "WHERE op.netuid = ? ORDER BY op.rowid",
                (int(netuid),),
            ).fetchall()

        for pos_body, prof_body in joined:
            pos = json.loads(pos_body)
            wallet = pos.get("wallet")
            profile = json.loads(prof_body) if prof_body else {}
            entry = {
                "wallet": wallet,
                "amount_tao": pos.get("amount_tao"),
                "entry_ts": pos.get("entry_ts"),
                "classifications": profile.get("classifications", []),
                "win_rate": profile.get("win_rate"),
            }
            for cls in profile.get("classifications", []):
                if cls in by_class:
                    by_class[cls].append(entry)

        flow: Dict[str, Any] = {
            "netuid": int(netuid),
            "open_positions": sum(len(v) for v in by_class.values()),
            "by_classification": by_class,
            **self._ledger_honesty(),
        }
        if flow["data_available"]:
            flow["avoid_follow"] = len(by_class.get("ruggers", [])) > 0
            flow["smart_money_present"] = bool(
                by_class.get("alpha_whales") or by_class.get("early_movers") or by_class.get("conviction_holders")
            )
        return flow

    @_one_snapshot
    def day_move_highlights(
        self,
        netuid: int,
        liquidity_tao: Optional[float] = None,
        hours: float = 24.0,
    ) -> Dict[str, Any]:
        """Biggest single whale tx in the window, plus largest by slippage proxy.

        No AMM slippage in the ledger — proxy is amount_tao / liquidity
        (caller liquidity, else event total_stake_tao). Honest-empty when no events.
        Falls back to the newest event within 7d when the 24h window is empty
        (TaoStats sometimes returns fills just outside a strict day cut).
        """
        honesty = self._ledger_honesty()
        empty: Dict[str, Any] = {
            "status": "success",
            **honesty,
            "netuid": int(netuid),
            "hours": hours,
            "biggest_tao": None,
            "biggest_slip": None,
            "same_event": False,
            "chips": [],
        }
        if not honesty["data_available"]:
            return empty

        primary = self._day_move_window(
            int(netuid), liquidity_tao=liquidity_tao, hours=float(hours)
        )
        if primary.get("chips"):
            return primary
        # Soft fallback — still label as Day whale when the newest fill is recent.
        return self._day_move_window(
            int(netuid), liquidity_tao=liquidity_tao, hours=max(float(hours), 168.0)
        )

    def _day_move_window(
        self,
        netuid: int,
        liquidity_tao: Optional[float] = None,
        hours: float = 24.0,
    ) -> Dict[str, Any]:
        honesty = self._ledger_honesty()
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(hours=float(hours))
        try:
            min_notional = float(self.config.get("min_tao_notional", 50.0))
        except (TypeError, ValueError):
            min_notional = 50.0
        # Chip floor tracks scan ingest (10τ) so newly warmed fills aren't hidden.
        min_notional = min(min_notional, 10.0)
        try:
            liq_override = float(liquidity_tao) if liquidity_tao is not None else 0.0
        except (TypeError, ValueError):
            liq_override = 0.0

        best_tao: Optional[Dict[str, Any]] = None
        best_slip: Optional[Dict[str, Any]] = None
        best_tao_amt = -1.0
        best_slip_ratio = -1.0

        for ev in self.events_since(cutoff, netuid):
            ts = _parse_iso(ev.get("timestamp"))
            if not ts or ts < cutoff:
                continue
            try:
                amt = float(ev.get("amount_tao") or 0)
            except (TypeError, ValueError):
                continue
            if amt < min_notional:
                continue
            side = (ev.get("side") or "").lower()
            if side not in ("buy", "sell"):
                continue

            try:
                ev_stake = float(ev.get("total_stake_tao") or 0)
            except (TypeError, ValueError):
                ev_stake = 0.0
            # Rank by event-time float when known (thin-name hits win); else live liquidity.
            rank_liq = ev_stake if ev_stake > 0 else liq_override
            # Display % of float prefers live liquidity when the caller supplied it.
            disp_liq = liq_override if liq_override > 0 else ev_stake
            slip_ratio = (amt / rank_liq) if rank_liq > 0 else None
            api_slip = None
            try:
                if ev.get("slippage_pct") is not None:
                    api_slip = float(ev.get("slippage_pct"))
            except (TypeError, ValueError):
                api_slip = None
            slip_pct = api_slip
            if slip_pct is None and disp_liq > 0:
                slip_pct = round((amt / disp_liq) * 100.0, 2)
            # Prefer TaoStats-reported slippage for "biggest slip" ranking.
            rank_slip = (api_slip / 100.0) if api_slip is not None else slip_ratio

            row = {
                "wallet": ev.get("wallet"),
                "wallet_short": _short_ss58(str(ev.get("wallet") or "")),
                "side": side,
                "amount_tao": round(amt, 4),
                "timestamp": ev.get("timestamp"),
                "tx_hash": ev.get("tx_hash"),
                "slip_pct": slip_pct,
            }
            if amt > best_tao_amt:
                best_tao_amt = amt
                best_tao = row
            if rank_slip is not None and rank_slip > best_slip_ratio:
                best_slip_ratio = rank_slip
                best_slip = row

        same = bool(
            best_tao
            and best_slip
            and best_tao.get("wallet") == best_slip.get("wallet")
            and best_tao.get("timestamp") == best_slip.get("timestamp")
            and best_tao.get("amount_tao") == best_slip.get("amount_tao")
            and best_tao.get("side") == best_slip.get("side")
        )
        chips: List[str] = []
        if best_tao and same:
            chips.append(_day_whale_chip(best_tao, include_slip=True))
        else:
            if best_tao:
                chips.append(_day_whale_chip(best_tao, include_slip=False))
            if best_slip:
                chips.append(_slip_day_chip(best_slip))

        return {
            "status": "success",
            "data_available": True,
            "source": "ledger",
            "reason": None,
            "netuid": int(netuid),
            "hours": hours,
            "biggest_tao": best_tao,
            "biggest_slip": best_slip,
            "same_event": same,
            "chips": chips,
        }

    @_one_snapshot
    def detect_flow_signals(self, hours: int = 24, netuid: Optional[int] = None) -> Dict[str, Any]:
        """Per-subnet flow flips and volume surges from the event ledger."""
        honesty = self._ledger_honesty()
        if not honesty["data_available"]:
            return {
                "status": "success",
                **honesty,
                "hours": hours,
                "signals": [],
                "summary": {
                    "accumulation": 0,
                    "distribution": 0,
                    "flips": 0,
                    "surges": 0,
                    "total_net_flow_tao": 0.0,
                },
            }

        from internal.subnet_names import resolve_subnet_name

        now = datetime.now(timezone.utc)
        cur_start = now - timedelta(hours=hours)
        prev_start = now - timedelta(hours=hours * 2)
        min_notional = float(self.config.get("min_tao_notional", 50.0))

        # ponytail: O(events) scan — fine for ledger scale; upgrade path: pre-aggregate windows
        cur: Dict[int, Dict[str, float]] = {}
        prev: Dict[int, Dict[str, float]] = {}
        names: Dict[int, str] = {}

        for ev in self.events_since(prev_start, netuid):
            ts = _parse_iso(ev.get("timestamp"))
            if not ts:
                continue
            nuid = ev.get("netuid")
            if nuid is None:
                continue
            nuid = int(nuid)
            amt = float(ev.get("amount_tao") or 0)
            if amt < min_notional:
                continue
            side = (ev.get("side") or "").lower()
            signed = amt if side == "buy" else -amt if side == "sell" else 0.0
            if not signed:
                continue
            if ev.get("subnet_name"):
                names[nuid] = str(ev["subnet_name"])

            if ts >= cur_start:
                bucket = cur.setdefault(nuid, {"net": 0.0, "vol": 0.0, "buys": 0, "sells": 0})
                bucket["net"] += signed
                bucket["vol"] += amt
                if side == "buy":
                    bucket["buys"] += 1
                else:
                    bucket["sells"] += 1
            elif ts >= prev_start:
                bucket = prev.setdefault(nuid, {"net": 0.0, "vol": 0.0, "buys": 0, "sells": 0})
                bucket["net"] += signed
                bucket["vol"] += amt

        all_netuids = set(cur) | set(prev)
        rugger_counts: Dict[int, int] = {}
        if all_netuids:
            op_where, op_args = ("", ()) if netuid is None else (" WHERE op.netuid = ?", (int(netuid),))
            with self._read() as conn:
                for op_nuid, cls_raw in conn.execute(
                    "SELECT op.netuid, json_extract(p.body, '$.classifications') "
                    "FROM open_positions op "
                    "LEFT JOIN profiles p ON p.wallet = TRIM(json_extract(op.body, '$.wallet'))"
                    + op_where,
                    op_args,
                ):
                    if op_nuid is not None and cls_raw:
                        cls_list = json.loads(cls_raw)
                        if isinstance(cls_list, list):
                            rc = cls_list.count("ruggers")
                            if rc:
                                rugger_counts[int(op_nuid)] = rugger_counts.get(int(op_nuid), 0) + rc
        signals: List[Dict[str, Any]] = []
        acc_count = dist_count = flip_count = surge_count = 0
        total_net = 0.0

        for nuid in all_netuids:
            c = cur.get(nuid, {"net": 0.0, "vol": 0.0, "buys": 0, "sells": 0})
            p = prev.get(nuid, {"net": 0.0, "vol": 0.0})
            net = round(c["net"], 4)
            total_net += net
            prev_net = round(p["net"], 4)
            vol = round(c["vol"], 4)
            prev_vol = round(p["vol"], 4)

            flip_dir = None
            if prev_net < 0 <= net or prev_net <= 0 < net:
                flip_dir = "accumulation"
                flip_count += 1
            elif prev_net > 0 >= net or prev_net >= 0 > net:
                flip_dir = "distribution"
                flip_count += 1

            surge = prev_vol > 0 and vol >= prev_vol * 2 and vol >= min_notional * 2
            if surge:
                surge_count += 1

            if net > 0:
                acc_count += 1
            elif net < 0:
                dist_count += 1

            if flip_dir is None and not surge and abs(net) < min_notional:
                continue

            rugger_count = rugger_counts.get(nuid, 0)
            strength = min(100, int(abs(net) / max(min_notional, 1) * 10 + (20 if flip_dir else 0) + (15 if surge else 0)))

            sig: Dict[str, Any] = {
                "netuid": nuid,
                "subnet_name": resolve_subnet_name(nuid, row_name=names.get(nuid)),
                "net_flow_tao": net,
                "prev_net_flow_tao": prev_net,
                "volume_tao": vol,
                "buy_wallets": c.get("buys", 0),
                "sell_wallets": c.get("sells", 0),
                "strength": strength,
                "rugger_count": rugger_count,
                "avoid_follow": rugger_count > 0,
            }
            if flip_dir:
                sig["kind"] = "flow_flip"
                sig["flip_direction"] = flip_dir
                sig["label"] = (
                    f"24h flow flipped green · +{net}τ"
                    if flip_dir == "accumulation"
                    else f"24h flow flipped red · {net}τ"
                )
            elif surge:
                sig["kind"] = "volume_surge"
                sig["label"] = f"Volume surge · {vol}τ"
            else:
                sig["kind"] = "net_flow"
                sig["label"] = f"Net {'buying' if net > 0 else 'selling'} · {net:+}τ"

            signals.append(sig)

        signals.sort(key=lambda s: s.get("strength", 0), reverse=True)
        return {
            "status": "success",
            "data_available": True,
            "source": "ledger",
            "hours": hours,
            "signals": signals,
            "summary": {
                "accumulation": acc_count,
                "distribution": dist_count,
                "flips": flip_count,
                "surges": surge_count,
                "total_net_flow_tao": round(total_net, 4),
            },
        }

    @_one_snapshot
    def discount_score(self, netuid: int, base_score: float) -> Tuple[float, Dict[str, Any]]:
        flow = self.get_subnet_flow(netuid)
        ruggers = flow.get("by_classification", {}).get("ruggers", [])
        if not ruggers:
            return base_score, {"adjusted": False, "reason": "no_rugger_exposure"}

        max_risk = max(
            ((self.get_profile(r["wallet"]) or {}).get("scores", {}).get("rugger_risk", 0.5) for r in ruggers),
            default=0.5,
        )
        penalty = min(0.35, 0.15 + max_risk * 0.25)
        adjusted = round(max(0.0, base_score * (1.0 - penalty)), 4)
        return adjusted, {
            "adjusted": True,
            "penalty": round(penalty, 3),
            "rugger_count": len(ruggers),
            "max_risk_score": max_risk,
        }

    @_one_snapshot
    def summary(self) -> Dict[str, Any]:
        counts = {cat: 0 for cat in TRACKING_DIMENSIONS}
        with self._read() as conn:
            stats = {
                table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]  # nosec B608
                for table in ("profiles", "open_positions", "closed_trades", "events")
            }
            updated = conn.execute("SELECT body FROM meta WHERE key='updated_at'").fetchone()
            for (cls_raw,) in conn.execute("SELECT json_extract(body, '$.classifications') FROM profiles"):
                if not cls_raw:
                    continue
                cls_list = json.loads(cls_raw)
                if isinstance(cls_list, list):
                    for cat in counts:
                        if cat in cls_list:
                            counts[cat] += 1
        return {
            "status": "success",
            "service": "whale_intelligence",
            "updated_at": json.loads(updated[0]) if updated else None,
            "dimensions": TRACKING_DIMENSIONS,
            "config": self.config,
            **self._ledger_honesty(),
            "stats": {
                "total_wallets_tracked": stats["profiles"],
                "open_positions": stats["open_positions"],
                "closed_trades": stats["closed_trades"],
                "total_events": stats["events"],
                "by_classification": counts,
            },
        }
