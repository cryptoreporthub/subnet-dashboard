"""Price fetcher for subnet token OHLCV candle data.

Tiered strategy:
1. TaoMarketCap (TMC) primary:
   - /public/v1/subnets/ -> subnet latest_snapshot.price (alpha price in TAO)
   - /public/v1/market/candle-data/ -> hourly TAO/USD candles
   - Derive subnet USD candles by scaling TAO/USD OHLC by the subnet alpha price.
2. GeckoTerminal fallback for explicitly mapped DEX pools:
   - config/price_pairs.json may contain "geckoterminal": {"network": ..., "pool": ...}
   - /networks/{network}/pools/{pool}/ohlcv/hour
3. Synthetic optional fallback (deterministic, tests only when allow_synthetic=True).
"""

import json
import logging
import math
import os
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Dict, List, Optional

import requests

logger = logging.getLogger(__name__)

try:
    from internal.chain_client import ChainClient
except Exception:
    ChainClient = None  # type: ignore

# Ensure the data directory exists at module load time.
os.makedirs('data', exist_ok=True)

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PRICE_PAIRS_PATH = os.environ.get(
    "PRICE_PAIRS_PATH", os.path.join(_PROJECT_ROOT, "config", "price_pairs.json")
)
PRICE_CACHE_PATH = os.environ.get(
    "PRICE_CACHE_PATH", os.path.join(_PROJECT_ROOT, "data", "price_cache.json")
)
TAO_MARKET_CAP_API = "https://api.taomarketcap.com"
GECKO_TERMINAL_API = "https://api.geckoterminal.com/api/v2"
DEFAULT_DAYS = int(os.environ.get("PRICE_LOOKBACK_DAYS", "7"))
CALIBRATION_HIST_MAX_DAYS = int(os.environ.get("CALIBRATION_HIST_MAX_DAYS", "30"))
OHLCV_MERGE_MAX_CANDLES = CALIBRATION_HIST_MAX_DAYS * 24
_DERIVED_PRICE_SOURCES = frozenset(
    {"taomarketcap", "taomarketcap_derived", "blockmachine", "blockmachine_derived"}
)
_MIN_PROTECTED_CANDLES = 30  # state_vector needs 30 closes
CACHE_TTL_SECONDS = int(os.environ.get("PRICE_CACHE_TTL_SECONDS", "300"))
# Empty fetches are a short negative cache. A 300s hold turns a blip into a
# five-minute hole for that subnet.
UNAVAILABLE_CACHE_TTL_SECONDS = 30
FAILURE_BACKOFF_CAP_SECONDS = int(os.environ.get("PRICE_CACHE_FAILURE_BACKOFF_SECONDS", "300"))
RETRY_AFTER_MAX_SECONDS = 3600.0
TMC_CACHE_TTL_SECONDS = int(os.environ.get("TMC_CACHE_TTL_SECONDS", "60"))
# Use live prices by default. TaoMarketCap is the primary source, GeckoTerminal
# is the fallback. Synthetic candles are opt-in only (tests / explicit flag).
USE_LIVE_PRICES = os.environ.get("INDICATOR_USE_LIVE_PRICES", "true").lower() == "true"
LIVE_PRICE_TIMEOUT = int(os.environ.get("LIVE_PRICE_TIMEOUT_SECONDS", "10"))
BLOCKMACHINE_RPC_URL = os.environ.get("BLOCKMACHINE_RPC_URL", "https://rpc.blockmachine.io")

# Deterministic anchor for synthetic candles so repeated calls produce identical
# output (required by the test suite and useful for reproducible local runs).
_SYNTHETIC_EPOCH = datetime(2024, 1, 1, 0, 0, 0, tzinfo=timezone.utc)

# Module-level caches for TaoMarketCap data so multiple subnet fetches share one
# subnets snapshot and one TAO/USD candle series within the TTL window.
_tmc_subnets_cache: Dict[str, Any] = {"data": None, "cached_at": 0.0}
_tmc_candles_cache: Dict[str, Any] = {"data": None, "cached_at": 0.0}

def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()

def _load_json(path: str) -> Dict[str, Any]:
    if os.path.exists(path):
        try:
            with open(path, "r") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}

def _entry_ttl_seconds(entry: Dict[str, Any]) -> int:
    if entry.get("source") == "unavailable":
        return UNAVAILABLE_CACHE_TTL_SECONDS
    return CACHE_TTL_SECONDS


def _cache_entry_age_seconds(entry: Dict[str, Any], now: float) -> Optional[float]:
    """Seconds since cached_at; None when cached_at is missing or not numeric."""
    raw = entry.get("cached_at", 0)
    if raw is None:
        return None
    try:
        cached_at = float(raw)
    except (TypeError, ValueError):
        return None
    return now - cached_at


def _parse_retry_after_header(value: Any) -> Optional[float]:
    """Parse Retry-After to seconds; capped and finite (no inf / HTTP-date fallback to None)."""
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    seconds: Optional[float] = None
    try:
        candidate = float(raw)
        if math.isfinite(candidate):
            seconds = candidate
    except (TypeError, ValueError):
        seconds = None
    if seconds is None:
        try:
            when = parsedate_to_datetime(raw)
        except (TypeError, ValueError, OverflowError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        seconds = max(0.0, when.timestamp() - time.time())
    if seconds is None or not math.isfinite(seconds):
        return None
    return min(max(0.0, seconds), RETRY_AFTER_MAX_SECONDS)


def _compute_retry_after(
    now: float,
    *,
    retry_after_header: Optional[float] = None,
) -> float:
    if retry_after_header is not None and math.isfinite(retry_after_header):
        return now + min(max(0.0, retry_after_header), RETRY_AFTER_MAX_SECONDS)
    return now + min(FAILURE_BACKOFF_CAP_SECONDS, CACHE_TTL_SECONDS)


def _merge_ohlcv_candles(
    existing: List[Dict[str, Any]],
    incoming: List[Dict[str, Any]],
    *,
    max_candles: int = OHLCV_MERGE_MAX_CANDLES,
) -> List[Dict[str, Any]]:
    """Union by timestamp; incoming wins overlaps; keep only the newest ``max_candles``."""
    by_ts: Dict[str, Dict[str, Any]] = {}
    for candle in (*existing, *incoming):
        ts = candle.get("timestamp")
        if ts is not None:
            by_ts[str(ts)] = candle
    merged = sorted(by_ts.items(), key=lambda pair: pair[0])
    if max_candles > 0 and len(merged) > max_candles:
        merged = merged[-max_candles:]
    return [row for _, row in merged]


def _tmc_candles_cache_fresh(now: Optional[float] = None) -> bool:
    tick = time.time() if now is None else now
    cached = _tmc_candles_cache["data"]
    if cached is None:
        return False
    return (tick - float(_tmc_candles_cache["cached_at"])) < TMC_CACHE_TTL_SECONDS


def _incoming_cache_older_than_existing(existing: Any, entry: Dict[str, Any]) -> bool:
    if not isinstance(existing, dict):
        return False
    try:
        ex_ca = existing.get("cached_at")
        in_ca = entry.get("cached_at")
        if ex_ca is not None and in_ca is not None:
            return float(ex_ca) > float(in_ca)
    except (TypeError, ValueError):
        return False
    return False


def _deadline_in_future(raw: Any, now: float) -> bool:
    if raw is None:
        return False
    try:
        deadline = float(raw)
    except (TypeError, ValueError):
        return False
    return math.isfinite(deadline) and deadline > now


def _retry_after_blocks(entry: Any, now: float) -> bool:
    if not isinstance(entry, dict):
        return False
    return _deadline_in_future(entry.get("retry_after"), now)


def _source_retry_after_from_entry(entry: Any) -> Dict[str, float]:
    if not isinstance(entry, dict):
        return {}
    raw = entry.get("source_retry_after")
    if not isinstance(raw, dict):
        return {}
    out: Dict[str, float] = {}
    for key, value in raw.items():
        try:
            deadline = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(deadline):
            out[str(key)] = deadline
    return out


def _merge_source_retry_after(*entries: Any) -> Dict[str, float]:
    merged: Dict[str, float] = {}
    for entry in entries:
        for key, deadline in _source_retry_after_from_entry(entry).items():
            merged[key] = max(merged.get(key, 0.0), deadline)
    return merged


# ponytail: process-local ceiling; other worker/web OS processes need file-backed cooldown (#1765 follow-up).
_SOURCE_COOLDOWNS: Dict[str, float] = {}
_SOURCE_COOLDOWNS_LOCK = threading.Lock()


def reset_source_cooldowns() -> None:
    """Clear process-wide provider cooldown deadlines (used by tests)."""
    with _SOURCE_COOLDOWNS_LOCK:
        _SOURCE_COOLDOWNS.clear()


def _record_source_cooldown(src_name: str, deadline: float) -> None:
    """Record a process-wide provider cooldown; keeps the later finite deadline."""
    try:
        value = float(deadline)
    except (TypeError, ValueError):
        return
    if not math.isfinite(value):
        return
    key = str(src_name)
    with _SOURCE_COOLDOWNS_LOCK:
        prev = _SOURCE_COOLDOWNS.get(key)
        if prev is None or value > prev:
            _SOURCE_COOLDOWNS[key] = value


def _effective_source_retry_after(entry: Any, src_name: str) -> Optional[float]:
    """Later of row and process-wide cooldown deadlines (read-only; never writes the row)."""
    key = str(src_name)
    row_deadline = _source_retry_after_from_entry(entry).get(key)
    with _SOURCE_COOLDOWNS_LOCK:
        mod_deadline = _SOURCE_COOLDOWNS.get(key)
    if row_deadline is None:
        return mod_deadline
    if mod_deadline is None:
        return row_deadline
    return max(row_deadline, mod_deadline)


def _apply_price_cache_update(
    data: Dict[str, Any],
    cache_key: str,
    entry: Dict[str, Any],
    *,
    candles: List[Dict[str, Any]],
    source: str,
    error: Optional[str],
    now: float,
    merge_candles: bool = True,
) -> bool:
    existing = data.get(cache_key)
    merged_src = _merge_source_retry_after(existing, entry)
    is_unavailable = not candles and source == "unavailable"
    if _incoming_cache_older_than_existing(existing, entry):
        if not _source_retry_after_from_entry(entry):
            return False
        row = dict(existing)
    elif is_unavailable and _price_cache_entry_usable_for_preserve(existing):
        row = dict(existing)
        row["last_attempt_at"] = _now_iso()
        row["last_error"] = error
        row["retry_after"] = _compute_retry_after(now)
    elif _usable_native_gecko_row(existing) and source != "geckoterminal":
        row = dict(existing)
        row["last_attempt_at"] = _now_iso()
        if error is not None:
            row["last_error"] = error
    else:
        row = dict(entry)
        if is_unavailable:
            row["retry_after"] = _compute_retry_after(now)
        elif (
            merge_candles
            and candles
            and source == "geckoterminal"
            and _price_cache_entry_usable_for_preserve(existing)
            and existing.get("source") == source
        ):
            row["candles"] = _merge_ohlcv_candles(existing["candles"], candles)
    if merged_src:
        row["source_retry_after"] = merged_src
    data[cache_key] = row
    return True


@dataclass
class OhlcvFetchOutcome:
    candles: List[Dict[str, Any]]
    cache_key: str
    source: str
    entry: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    response_at: float = 0.0
    dispatched: bool = False


def _price_cache_entry_usable_for_preserve(existing: Any) -> bool:
    if not isinstance(existing, dict):
        return False
    source = existing.get("source")
    if source in ("synthetic", "unavailable", None):
        return False
    if not gecko_cache_entry_usable(existing):
        return False
    candles = existing.get("candles")
    return isinstance(candles, list) and bool(candles)


def _usable_native_gecko_row(existing: Any) -> bool:
    return (
        _price_cache_entry_usable_for_preserve(existing)
        and existing.get("source") == "geckoterminal"
        and len(existing["candles"]) >= _MIN_PROTECTED_CANDLES
    )


def _derived_row_fetch_days(existing: Any, requested_days: int) -> int:
    requested = max(1, int(requested_days))
    candles = existing.get("candles") if isinstance(existing, dict) else None
    if not isinstance(candles, list) or not candles:
        return min(requested, CALIBRATION_HIST_MAX_DAYS)
    parsed: List[float] = []
    for candle in candles:
        raw = candle.get("timestamp") if isinstance(candle, dict) else None
        if not raw:
            continue
        try:
            dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            parsed.append((dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp())
        except (TypeError, ValueError, OSError):
            continue
    span = (max(parsed) - min(parsed)) / 86400.0 if len(parsed) >= 2 else len(candles) / 24
    return min(max(requested, max(1, math.ceil(span))), CALIBRATION_HIST_MAX_DAYS)


def gecko_cache_entry_usable(entry: Any) -> bool:
    """GeckoTerminal cache rows must carry unit=tao; legacy USD rows are never valid."""
    if not isinstance(entry, dict):
        return False
    if entry.get("source") != "geckoterminal":
        return True
    return entry.get("unit") == "tao"


def gecko_ohlcv_guarantees_alpha_in_tao(gt: Dict[str, Any]) -> bool:
    """True when Gecko OHLCV params yield subnet alpha priced in TAO (not USD).

    config/price_pairs.json geckoterminal block may set:
      - base_is_alpha: true|false (alpha is pool base token)
      - price_token: \"base\"|\"quote\" (Gecko ``token`` selector; default base)

    ``base_is_alpha`` must be set explicitly in price_pairs.json (see
    ``scripts/gecko_pool_orientation_audit.py`` + ``docs/gecko-pool-orientation-audit.json``);
    unknown orientation fails closed (no unit=tao stamp, gecko tier skipped).
    """
    if not isinstance(gt, dict) or not gt.get("network") or not gt.get("pool"):
        return False
    price_token = str(gt.get("price_token") or "base").strip().lower()
    if price_token not in ("base", "quote"):
        return False
    base_is_alpha = gt.get("base_is_alpha")
    if base_is_alpha is False:
        return price_token == "quote"
    if base_is_alpha is True:
        return price_token == "base"
    return False


def update_price_cache(
    cache_path: str,
    mutate: Callable[[Dict[str, Any]], bool],
    *,
    lock_timeout: float = 5.0,
) -> None:
    """Locked read-modify-write for the price cache file."""
    from internal.file_utils import file_lock, safe_write_json
    from internal.store.soul_map_io import read_blob_checked

    with file_lock(cache_path, timeout_seconds=lock_timeout):
        checked = read_blob_checked(cache_path)
        quarantined = False
        if checked.kind == "missing":
            data: Dict[str, Any] = {}
        elif checked.kind == "unreadable":
            corrupt_path = cache_path + ".corrupt"
            os.replace(cache_path, corrupt_path)
            logger.warning(
                "price cache unreadable; quarantined %s as %s",
                cache_path,
                corrupt_path,
            )
            data = {}
            quarantined = True
        elif checked.kind == "transient":
            logger.warning(
                "price cache transient read error for %s: %s",
                cache_path,
                checked.error,
            )
            return
        else:
            data = checked.blob or {}
        if mutate(data):
            safe_write_json(cache_path, data, indent=None, separators=(",", ":"))
        elif quarantined:
            safe_write_json(cache_path, {}, indent=None, separators=(",", ":"))

def _load_price_pairs(path: str = PRICE_PAIRS_PATH) -> Dict[str, Any]:
    return _load_json(path)

def _price_sources_for_subnet(
    subnet_id: str,
    pairs: Dict[str, Any],
    *,
    include_synthetic: bool = False,
) -> List[Dict[str, Any]]:
    """Return ordered list of price sources to attempt for a subnet."""
    info = pairs.get(str(subnet_id)) or pairs.get(subnet_id) or {}
    sources: List[Dict[str, Any]] = []
    netuid = info.get("taomarketcap_netuid", subnet_id)

    # Native pool OHLCV first when mapped (#1375).
    gt = info.get("geckoterminal")
    if isinstance(gt, dict) and gt.get("network") and gt.get("pool"):
        if gecko_ohlcv_guarantees_alpha_in_tao(gt):
            sources.append(
                {
                    "source": "geckoterminal",
                    "network": str(gt["network"]),
                    "pool": str(gt["pool"]),
                    "gecko_cfg": gt,
                }
            )

    sources.append({"source": "taomarketcap", "netuid": str(netuid)})
    sources.append({"source": "blockmachine", "netuid": str(netuid)})

    if include_synthetic:
        sources.append({"source": "synthetic", "key": f"subnet-{subnet_id}"})
    return sources

def _fetch_tmc_subnets(timeout: int = LIVE_PRICE_TIMEOUT) -> Dict[str, Dict[str, Any]]:
    """Fetch and cache the TaoMarketCap subnets snapshot keyed by netuid."""
    now = time.time()
    cached = _tmc_subnets_cache["data"]
    if cached is not None and (now - _tmc_subnets_cache["cached_at"]) < TMC_CACHE_TTL_SECONDS:
        return cached

    url = f"{TAO_MARKET_CAP_API}/public/v1/subnets/"
    params = {"limit": 200}
    response = requests.get(url, params=params, timeout=timeout)
    response.raise_for_status()
    data = response.json()
    results = data.get("results", []) if isinstance(data, dict) else data
    if not isinstance(results, list):
        raise RuntimeError("TaoMarketCap /subnets/ returned unexpected shape")

    mapping = {str(item["netuid"]): item for item in results if "netuid" in item}
    _tmc_subnets_cache["data"] = mapping
    _tmc_subnets_cache["cached_at"] = now
    return mapping

def _fetch_tmc_candles(timeout: int = LIVE_PRICE_TIMEOUT) -> List[Dict[str, Any]]:
    """Fetch and cache the global hourly TAO/USD candle series."""
    now = time.time()
    cached = _tmc_candles_cache["data"]
    if cached is not None and (now - _tmc_candles_cache["cached_at"]) < TMC_CACHE_TTL_SECONDS:
        return cached

    url = f"{TAO_MARKET_CAP_API}/public/v1/market/candle-data/"
    response = requests.get(url, timeout=timeout)
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, list):
        raise RuntimeError("TaoMarketCap /market/candle-data/ returned unexpected shape")

    _tmc_candles_cache["data"] = data
    _tmc_candles_cache["cached_at"] = now
    return data

def _derive_subnet_candles(alpha_price: float, days: int, tao_candles: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Scale TAO/USD OHLCV by a subnet alpha price to derive subnet USD candles."""
    if alpha_price <= 0:
        raise RuntimeError("Invalid alpha price for subnet candle derivation")
    if len(tao_candles) < 2:
        raise RuntimeError("Insufficient TAO/USD candles for subnet derivation")

    needed = days * 24
    if len(tao_candles) > needed:
        tao_candles = tao_candles[-needed:]

    derived: List[Dict[str, Any]] = []
    for candle in tao_candles:
        derived.append(
            {
                "timestamp": candle["timestamp"],
                "open": round(float(candle["open"]) * alpha_price, 6),
                "high": round(float(candle["high"]) * alpha_price, 6),
                "low": round(float(candle["low"]) * alpha_price, 6),
                "close": round(float(candle["close"]) * alpha_price, 6),
                "volume": round(float(candle.get("volume", 0.0)), 6),
            }
        )
    return derived


_chain_client: Optional[Any] = None


def _get_chain_client() -> Optional[Any]:
    """Lazy singleton for the Blockmachine JSON-RPC client."""
    global _chain_client
    if _chain_client is None and ChainClient is not None:
        try:
            _chain_client = ChainClient(endpoint=BLOCKMACHINE_RPC_URL)
        except Exception:
            _chain_client = None
    return _chain_client


def _fetch_rpc_subnet_candles(netuid: str, days: int = DEFAULT_DAYS) -> List[Dict[str, Any]]:
    """Derive hourly USD candles from Blockmachine RPC alpha price + TAO/USD history."""
    client = _get_chain_client()
    if client is None:
        raise RuntimeError("Blockmachine RPC client is not available")
    if not client.is_healthy():
        raise RuntimeError("Blockmachine RPC client is unhealthy")

    alpha_price = client.get_alpha_price(int(netuid))
    if alpha_price is None or alpha_price <= 0:
        raise RuntimeError(f"Blockmachine RPC returned invalid alpha price for netuid {netuid}")

    tao_candles = _fetch_tmc_candles()
    return _derive_subnet_candles(alpha_price, days, tao_candles)


def _fetch_tmc_subnet_candles(netuid: str, days: int = DEFAULT_DAYS) -> List[Dict[str, Any]]:
    """Derive hourly USD candles for a subnet from TAO/USD * alpha price."""
    subnets = _fetch_tmc_subnets()
    snapshot = subnets.get(str(netuid))
    if not snapshot:
        raise RuntimeError(f"TaoMarketCap has no snapshot for netuid {netuid}")

    latest = snapshot.get("latest_snapshot", {})
    alpha_price = float(latest.get("price", 0.0))
    if alpha_price <= 0:
        raise RuntimeError(f"TaoMarketCap returned invalid alpha price for netuid {netuid}")

    tao_candles = _fetch_tmc_candles()
    return _derive_subnet_candles(alpha_price, days, tao_candles)

def _fetch_geckoterminal_ohlcv(
    network: str,
    pool: str,
    days: int = DEFAULT_DAYS,
    timeout: int = LIVE_PRICE_TIMEOUT,
    *,
    gecko_cfg: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Fetch hourly OHLCV from a GeckoTerminal pool (alpha price in TAO when configured)."""
    url = f"{GECKO_TERMINAL_API}/networks/{network}/pools/{pool}/ohlcv/hour"
    gt = gecko_cfg if isinstance(gecko_cfg, dict) else {}
    params: Dict[str, Any] = {"limit": days * 24, "currency": "token"}
    price_token = gt.get("price_token")
    if price_token in ("base", "quote"):
        params["token"] = str(price_token)
    response = requests.get(url, params=params, timeout=timeout)
    response.raise_for_status()
    data = response.json()
    ohlcv_list = (
        data.get("data", {}).get("attributes", {}).get("ohlcv_list", [])
        if isinstance(data, dict)
        else []
    )
    if len(ohlcv_list) < 2:
        raise RuntimeError(f"GeckoTerminal returned empty OHLCV for {network}/{pool}")

    candles: List[Dict[str, Any]] = []
    for item in ohlcv_list:
        ts, o, h, l, c, v = item
        candles.append(
            {
                "timestamp": datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat(),
                "open": float(o),
                "high": float(h),
                "low": float(l),
                "close": float(c),
                "volume": float(v),
            }
        )
    candles.sort(key=lambda row: row["timestamp"])
    return candles

def _synthetic_candles(source_key: str, days: int = DEFAULT_DAYS) -> List[Dict[str, Any]]:
    """Generate deterministic synthetic OHLCV candles when no live source exists."""
    candles: List[Dict[str, Any]] = []
    seed = sum(ord(ch) for ch in source_key)
    price = 1.0 + (seed % 100) / 10.0
    hours = days * 24
    for i in range(1, hours + 1):
        ts = _SYNTHETIC_EPOCH + timedelta(hours=i - 1)
        change = ((i * 7 + seed) % 11 - 5) / 100.0
        o = price
        c = price * (1 + change)
        h = max(o, c) * (1 + abs(change) * 0.3)
        l = min(o, c) * (1 - abs(change) * 0.3)
        v = float((i * 13 + seed) % 10000)
        candles.append(
            {
                "timestamp": ts.isoformat(),
                "open": round(o, 6),
                "high": round(h, 6),
                "low": round(l, 6),
                "close": round(c, 6),
                "volume": round(v, 2),
            }
        )
        price = c
    return candles

def _fetch_ohlcv_work(
    subnet_id: str,
    days: int = DEFAULT_DAYS,
    use_cache: bool = True,
    cache_path: Optional[str] = None,
    pairs_path: Optional[str] = None,
    *,
    allow_synthetic: bool = False,
    ignore_ttl: bool = False,
) -> OhlcvFetchOutcome:
    """Fetch OHLCV and build the cache entry that a write would apply (if any)."""
    cache_path = cache_path or PRICE_CACHE_PATH
    pairs = _load_price_pairs(pairs_path or PRICE_PAIRS_PATH)
    sources = _price_sources_for_subnet(subnet_id, pairs, include_synthetic=allow_synthetic)
    cache_key = str(subnet_id)
    now = time.time()
    cached: Any = None

    def _preserved_outcome() -> OhlcvFetchOutcome:
        if _price_cache_entry_usable_for_preserve(cached):
            return OhlcvFetchOutcome(
                candles=cached.get("candles", []),
                cache_key=cache_key,
                source=str(cached.get("source") or "cached"),
            )
        return OhlcvFetchOutcome(candles=[], cache_key=cache_key, source="unavailable")

    if use_cache:
        from internal.store.soul_map_io import read_blob_checked

        checked = read_blob_checked(cache_path)
        cached = (checked.blob or {}).get(cache_key)
        if isinstance(cached, dict) and str(cached.get("source") or "") in _DERIVED_PRICE_SOURCES:
            days = _derived_row_fetch_days(cached, days)
        if isinstance(cached, dict) and not (
            cached.get("source") == "synthetic" and not allow_synthetic
        ):
            age = _cache_entry_age_seconds(cached, now)
            if (
                not ignore_ttl
                and gecko_cache_entry_usable(cached)
                and age is not None
                and age < _entry_ttl_seconds(cached)
            ):
                return OhlcvFetchOutcome(
                    candles=cached.get("candles", []),
                    cache_key=cache_key,
                    source=str(cached.get("source") or "cached"),
                )
            if _retry_after_blocks(cached, now):
                return _preserved_outcome()

    candles: List[Dict[str, Any]] = []
    source = "unknown"
    error: Optional[str] = None
    retry_after_header: Optional[float] = None
    gecko_cfg_used: Dict[str, Any] = {}
    source_retry_after = (
        _source_retry_after_from_entry(cached) if isinstance(cached, dict) else {}
    )
    response_at = now
    dispatched = False

    if USE_LIVE_PRICES:
        for src in sources:
            tick = time.time()
            src_name = str(src["source"])
            if _usable_native_gecko_row(cached) and src_name != "geckoterminal":
                continue
            if _deadline_in_future(_effective_source_retry_after(cached, src_name), tick):
                continue
            if src_name == "blockmachine" and _deadline_in_future(
                _effective_source_retry_after(cached, "taomarketcap"), tick
            ) and not _tmc_candles_cache_fresh(tick):
                continue
            dispatched = True
            try:
                if src_name == "geckoterminal":
                    gecko_cfg_used = src.get("gecko_cfg") or {}
                    candles = _fetch_geckoterminal_ohlcv(
                        src["network"],
                        src["pool"],
                        days=days,
                        gecko_cfg=gecko_cfg_used,
                    )
                    source = "geckoterminal"
                    response_at = time.time()
                    break
                if src_name == "taomarketcap":
                    candles = _fetch_tmc_subnet_candles(src["netuid"], days=days)
                    source = "taomarketcap_derived"
                    response_at = time.time()
                    break
                if src_name == "blockmachine":
                    candles = _fetch_rpc_subnet_candles(src["netuid"], days=days)
                    source = "blockmachine_derived"
                    response_at = time.time()
                    break
            except requests.HTTPError as exc:
                response_at = time.time()
                error = str(exc)
                if exc.response is not None and exc.response.status_code == 429:
                    retry_after_header = _parse_retry_after_header(
                        exc.response.headers.get("Retry-After")
                    )
                    cooldown_src = (
                        "taomarketcap" if src_name == "blockmachine" else src_name
                    )
                    deadline = _compute_retry_after(
                        response_at, retry_after_header=retry_after_header
                    )
                    source_retry_after[cooldown_src] = deadline
                    _record_source_cooldown(cooldown_src, deadline)
            except Exception as exc:
                response_at = time.time()
                error = str(exc)

        if (
            USE_LIVE_PRICES
            and not dispatched
            and not candles
            and not allow_synthetic
            and use_cache
            and _price_cache_entry_usable_for_preserve(cached)
        ):
            return _preserved_outcome()

    if not candles and allow_synthetic:
        synthetic_key = f"subnet-{subnet_id}"
        candles = _synthetic_candles(synthetic_key, days=days)
        source = "synthetic"
    elif not candles:
        source = "unavailable"

    entry: Optional[Dict[str, Any]] = None
    if use_cache and (candles or (source == "unavailable" and dispatched)):
        entry = {
            "source": source,
            "cached_at": now,
            "fetched_at": _now_iso(),
            "error": error,
            "candles": candles,
        }
        if source == "geckoterminal" and gecko_ohlcv_guarantees_alpha_in_tao(
            gecko_cfg_used
        ):
            entry["unit"] = "tao"
        if source_retry_after:
            entry["source_retry_after"] = source_retry_after

    return OhlcvFetchOutcome(
        candles=candles,
        cache_key=cache_key,
        entry=entry,
        source=source,
        error=error,
        response_at=response_at,
        dispatched=dispatched,
    )


def _fetch_ohlcv_and_maybe_write(
    subnet_id: str,
    days: int = DEFAULT_DAYS,
    use_cache: bool = True,
    cache_path: Optional[str] = None,
    pairs_path: Optional[str] = None,
    *,
    allow_synthetic: bool = False,
    ignore_ttl: bool = False,
) -> OhlcvFetchOutcome:
    cache_path = cache_path or PRICE_CACHE_PATH
    outcome = _fetch_ohlcv_work(
        subnet_id,
        days=days,
        use_cache=use_cache,
        cache_path=cache_path,
        pairs_path=pairs_path,
        allow_synthetic=allow_synthetic,
        ignore_ttl=ignore_ttl,
    )
    if use_cache and outcome.entry is not None:

        def _merge(data: Dict[str, Any]) -> bool:
            return _apply_price_cache_update(
                data,
                outcome.cache_key,
                outcome.entry,
                candles=outcome.candles,
                source=outcome.source,
                error=outcome.error,
                now=outcome.response_at or time.time(),
            )

        try:
            update_price_cache(cache_path, _merge)
        except (TimeoutError, OSError) as exc:
            logger.warning(
                "price cache write skipped for %s: %s; returning fetched candles",
                outcome.cache_key,
                exc,
            )
    return outcome


def fetch_ohlcv(
    subnet_id: str,
    days: int = DEFAULT_DAYS,
    use_cache: bool = True,
    cache_path: Optional[str] = None,
    pairs_path: Optional[str] = None,
    *,
    allow_synthetic: bool = False,
) -> List[Dict[str, Any]]:
    """
    Fetch OHLCV candles for a subnet token.

    When INDICATOR_USE_LIVE_PRICES=true, tries GeckoTerminal for mapped pools
    first, then TaoMarketCap, then Blockmachine RPC alpha price. Returns [] when
    no live source succeeds unless allow_synthetic=True.
    """
    outcome = _fetch_ohlcv_and_maybe_write(
        subnet_id,
        days=days,
        use_cache=use_cache,
        cache_path=cache_path,
        pairs_path=pairs_path,
        allow_synthetic=allow_synthetic,
    )
    return outcome.candles
