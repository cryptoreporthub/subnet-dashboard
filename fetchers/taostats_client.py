"""TaoStats API client — supplementary data source (Layer 2).

Free tier: 5 calls/min. Fetches derived metrics that Blockmachine can't provide:
- fear_and_greed index (proprietary TaoStats sentiment metric)
- seven_day_prices (pre-computed 7-day price array)
- root_prop, liquidity, buys_24hr, sells_24hr

Rotates through subnets so all 129 get covered over time.
Caches results in SQLite with 10-min TTL.
"""

import json
import logging
import os
import re
import sqlite3
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

import requests

from internal.ss58 import validate_ss58

logger = logging.getLogger(__name__)

TAOSTATS_API_BASE = os.environ.get("TAOSTATS_API_BASE", "https://api.taostats.io")
TAOSTATS_API_KEY = os.environ.get("TAOSTATS_API_KEY", "")
RATE_LIMIT_CALLS_PER_MIN = 5
CACHE_TTL = timedelta(minutes=10)
DB_PATH = os.environ.get("TAOSTATS_DB_PATH", "data/taostats_cache.db")
_call_timestamps: List[float] = []


def _init_db():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    from fetchers._sqlite import db_conn

    with db_conn(DB_PATH) as conn:
        c = conn.cursor()
        c.execute("""CREATE TABLE IF NOT EXISTS taostats_cache (
        netuid INTEGER PRIMARY KEY, data TEXT, last_updated TIMESTAMP)""")
        c.execute("""CREATE TABLE IF NOT EXISTS rotation_state (
        id INTEGER PRIMARY KEY DEFAULT 0, last_offset INTEGER DEFAULT 0,
        last_rotation TIMESTAMP, CONSTRAINT single_row CHECK (id = 0))""")
        c.execute("INSERT OR IGNORE INTO rotation_state (id, last_offset, last_rotation) VALUES (0, 0, '2025-01-01T00:00:00Z')")
        conn.commit()


def _get_cached(netuid):
    from fetchers._sqlite import db_conn

    with db_conn(DB_PATH) as conn:
        c = conn.cursor()
        c.execute("SELECT data, last_updated FROM taostats_cache WHERE netuid = ?", (netuid,))
        row = c.fetchone()
    if row:
        data_str, last_updated = row
        updated = datetime.fromisoformat(last_updated)
        if datetime.now() - updated < CACHE_TTL:
            return json.loads(data_str)
    return None


def _set_cache(netuid, data):
    from fetchers._sqlite import db_conn

    with db_conn(DB_PATH) as conn:
        c = conn.cursor()
        c.execute("INSERT OR REPLACE INTO taostats_cache (netuid, data, last_updated) VALUES (?, ?, ?)",
                  (netuid, json.dumps(data), datetime.now().isoformat()))
        conn.commit()


def _get_rotation_offset():
    from fetchers._sqlite import db_conn

    with db_conn(DB_PATH) as conn:
        c = conn.cursor()
        c.execute("SELECT last_offset FROM rotation_state WHERE id = 0")
        row = c.fetchone()
    return row[0] if row else 0


def _set_rotation_offset(offset):
    from fetchers._sqlite import db_conn

    with db_conn(DB_PATH) as conn:
        c = conn.cursor()
        c.execute("UPDATE rotation_state SET last_offset = ?, last_rotation = ? WHERE id = 0",
                  (offset, datetime.now().isoformat()))
        conn.commit()


def _rate_limit():
    global _call_timestamps
    now = time.time()
    _call_timestamps = [t for t in _call_timestamps if now - t < 60.0]
    if len(_call_timestamps) >= RATE_LIMIT_CALLS_PER_MIN:
        wait = 60.0 - (now - _call_timestamps[0]) + 0.1
        if wait > 0:
            logger.debug("TaoStats rate limit: waiting %.1fs", wait)
            time.sleep(wait)
    _call_timestamps.append(time.time())


def get_subnet_metrics(netuid):
    _check_netuid(netuid)
    cached = _get_cached(netuid)
    if cached:
        return cached
    if not TAOSTATS_API_KEY:
        logger.debug("TaoStats API key not set, skipping")
        return None
    _rate_limit()
    try:
        data = _api_get("/dtao/pool/latest/v1", {"netuid": netuid})
        if not data:
            return None
        if isinstance(data, dict):
            records = data.get("data", data.get("results", [data]))
        elif isinstance(data, list):
            records = data
        else:
            return None
        if not records:
            return None
        r = records[0] if isinstance(records, list) else records
        metrics = {
            "netuid": netuid,
            "fear_and_greed": float(r.get("fear_and_greed", 0) or 0),
            "seven_day_prices": r.get("seven_day_prices", r.get("seven_day_prices_arr", [])),
            "price_change_1h": float(r.get("price_change_1h", r.get("delta_1h", 0)) or 0),
            "price_change_1d": float(r.get("price_change_1d", r.get("delta_1d", r.get("price_difference", 0))) or 0),
            "price_change_7d": float(r.get("price_change_7d", r.get("delta_7d", r.get("price_difference_week", 0))) or 0),
            "price_change_30d": float(r.get("price_change_30d", r.get("delta_30d", 0)) or 0),
            "root_prop": float(r.get("root_prop", 0) or 0),
            "liquidity": float(r.get("liquidity", r.get("total_tao", 0)) or 0),
            "buys_24hr": int(r.get("buys_24hr", r.get("buys", 0)) or 0),
            "sells_24hr": int(r.get("sells_24hr", r.get("sells", 0)) or 0),
            "buy_volume_24h": float(r.get("buy_volume_24hr", r.get("buy_volume", 0)) or 0),
            "sell_volume_24h": float(r.get("sell_volume_24hr", r.get("sell_volume", 0)) or 0),
            "source": "taostats",
        }
        _set_cache(netuid, metrics)
        return metrics
    except Exception as exc:
        logger.debug("TaoStats fetch failed for netuid %d: %s", netuid, exc)
        return None


def get_top_subnet_metrics(netuids, limit=20, priority_netuids=None):
    if not TAOSTATS_API_KEY:
        logger.debug("TaoStats API key not set, skipping batch fetch")
        return {}
    if not netuids:
        return {}
    universe = []
    seen_u = set()
    for nu in netuids:
        try:
            n = int(nu)
        except (TypeError, ValueError):
            continue
        if n in seen_u:
            continue
        seen_u.add(n)
        universe.append(n)
    if not universe:
        return {}

    selected = []
    seen = set()
    for nu in list(priority_netuids or []):
        try:
            n = int(nu)
        except (TypeError, ValueError):
            continue
        if n not in seen_u or n in seen:
            continue
        seen.add(n)
        selected.append(n)
        if len(selected) >= limit:
            break

    if len(selected) < limit:
        offset = _get_rotation_offset()
        for i in range(len(universe)):
            if len(selected) >= limit:
                break
            n = universe[(offset + i) % len(universe)]
            if n in seen:
                continue
            seen.add(n)
            selected.append(n)
        _set_rotation_offset((offset + limit) % len(universe))

    results = {}
    for netuid in selected:
        metrics = get_subnet_metrics(netuid)
        if metrics:
            results[netuid] = metrics
    logger.info(
        "TaoStats batch: fetched %d/%d (priority_in=%d, universe=%d)",
        len(results),
        limit,
        len(list(priority_netuids or [])),
        len(universe),
    )
    return results


def get_cached_metrics(netuid):
    return _get_cached(netuid)


def is_available():
    return bool(TAOSTATS_API_KEY)


def _check_netuid(netuid: Any) -> int:
    if isinstance(netuid, bool) or not isinstance(netuid, int) or netuid < 0:
        raise ValueError("netuid must be a non-negative integer")
    return netuid


def _check_wallet(wallet: Any) -> str:
    return validate_ss58(wallet)


_BAD_PATH_CHARS = re.compile(r"[?#\\%\s\x00-\x1f\x7f]")


def _check_path(path: Any) -> str:
    if (
        not isinstance(path, str)
        or not path.startswith("/")
        or _BAD_PATH_CHARS.search(path)
        or ".." in path.split("/")
    ):
        raise ValueError("invalid TaoStats path")
    return path


def _api_get(
    path: str,
    params: Optional[Dict[str, Any]] = None,
    *,
    api_prefix: str = "/api/v1",
    timeout: float = 20.0,
) -> Optional[Any]:
    """Shared GET for TaoStats REST.

    Most pool/subnet routes live under ``/api/v1/...``. Delegation + transfer
    docs use ``/api/delegation/v1`` (no v1 segment before the resource) — pass
    ``api_prefix='/api'`` for those.
    """
    _check_path(path)
    if not TAOSTATS_API_KEY:
        return None
    _rate_limit()
    try:
        base = TAOSTATS_API_BASE.rstrip("/")
        prefix = (api_prefix or "/api/v1").rstrip("/")
        if not prefix.startswith("/"):
            prefix = "/" + prefix
        url = f"{base}{prefix}{path}"
        # Docs: Authorization API key header. Some tenants accept raw key;
        # Bearer works for /api/v1 pool routes — try Bearer first.
        headers = {
            "Authorization": f"Bearer {TAOSTATS_API_KEY}",
            "Accept": "application/json",
        }
        resp = requests.get(url, params=params, headers=headers, timeout=timeout)
        if resp.status_code == 401:
            headers["Authorization"] = TAOSTATS_API_KEY
            resp = requests.get(url, params=params, headers=headers, timeout=timeout)
        if resp.status_code == 429:
            logger.warning("TaoStats rate limited on %s", path)
            return None
        if resp.status_code != 200:
            logger.warning("TaoStats %s returned %d body=%s", path, resp.status_code, resp.text[:180])
            return None
        return resp.json()
    except Exception as exc:
        logger.warning("TaoStats GET %s failed: %s", path, exc)
        return None


def get_subnet_identity(netuid: int) -> Optional[Any]:
    _check_netuid(netuid)
    return _api_get(f"/subnets/{netuid}/identity")


def get_subnet_owner(netuid: int) -> Optional[Any]:
    _check_netuid(netuid)
    return _api_get(f"/subnets/{netuid}/owner")


def get_delegation_events(
    *,
    netuid: Optional[int] = None,
    nominator: Optional[str] = None,
    action: str = "all",
    limit: int = 50,
    order: str = "timestamp_desc",
    amount_min_rao: Optional[int] = None,
    timestamp_start: Optional[int] = None,
) -> Optional[Any]:
    """Staking/delegation events — path is ``/api/delegation/v1`` (not /api/v1/...)."""
    if netuid is not None:
        _check_netuid(netuid)
    if nominator is not None:
        nominator = _check_wallet(nominator)
    params: Dict[str, Any] = {"limit": limit, "action": action, "order": order}
    if netuid is not None:
        params["netuid"] = netuid
    if nominator:
        params["nominator"] = nominator
    if amount_min_rao is not None:
        params["amount_min"] = str(int(amount_min_rao))
    if timestamp_start is not None:
        params["timestamp_start"] = int(timestamp_start)
    return _api_get("/delegation/v1", params, api_prefix="/api", timeout=35.0)


def get_transfers(
    *,
    from_wallet: Optional[str] = None,
    to_wallet: Optional[str] = None,
    limit: int = 50,
) -> Optional[Any]:
    if from_wallet is not None:
        from_wallet = _check_wallet(from_wallet)
    if to_wallet is not None:
        to_wallet = _check_wallet(to_wallet)
    params: Dict[str, Any] = {"limit": limit}
    if from_wallet:
        params["from"] = from_wallet
    if to_wallet:
        params["to"] = to_wallet
    return _api_get("/transfer/v1", params, api_prefix="/api")


def get_account(wallet: str) -> Optional[Any]:
    wallet = _check_wallet(wallet)
    return _api_get(f"/account/{wallet}", api_prefix="/api")


def get_subnet_delegation_flow(netuid: int, limit: int = 50) -> Optional[Any]:
    _check_netuid(netuid)
    return _api_get(f"/subnets/{netuid}/delegations", {"limit": limit})


def get_dtao_pool_latest(netuid: int) -> Optional[Any]:
    _check_netuid(netuid)
    return _api_get("/dtao/pool/latest/v1", {"netuid": netuid})


def get_subnet_registration_cost(netuid: int) -> Optional[Any]:
    _check_netuid(netuid)
    return _api_get(f"/subnets/{netuid}/registration")


def get_tao_price() -> Optional[Any]:
    return _api_get("/tao/price")


def get_tao_price_history(limit: int = 168) -> Optional[Any]:
    return _api_get("/tao/price/history", {"limit": limit})


_init_db()
