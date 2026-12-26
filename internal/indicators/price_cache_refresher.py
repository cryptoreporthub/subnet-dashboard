"""Serial background refresh for data/price_cache.json (inline worker, issue #1765 PR1)."""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

_cycle_lock = threading.Lock()
_started = False
_start_lock = threading.Lock()

PRICE_CACHE_REFRESH_MINUTES = int(os.environ.get("PRICE_CACHE_REFRESH_MINUTES", "30"))
PRICE_CACHE_REFRESH_BOOT_DEFER_SECONDS = int(
    os.environ.get("PRICE_CACHE_REFRESH_BOOT_DEFER_SECONDS", "180")
)
PRICE_CACHE_REFRESH_BATCH_SIZE = int(os.environ.get("PRICE_CACHE_REFRESH_BATCH_SIZE", "8"))
PRICE_CACHE_GECO_PACE_SECONDS = float(os.environ.get("PRICE_CACHE_GECO_PACE_SECONDS", "2.0"))


def _load_price_pairs(pairs_path: str) -> Dict[str, Any]:
    from internal.indicators.price_fetcher import _load_price_pairs as _load

    return _load(pairs_path)


def _netuids_from_pairs(pairs_path: str) -> List[str]:
    pairs = _load_price_pairs(pairs_path)
    keys: List[str] = []
    for key in pairs:
        text = str(key)
        if text.isdigit() or (text.startswith("-") and text[1:].isdigit()):
            keys.append(text)
    return sorted(keys, key=lambda item: int(item))


def _fetch_ohlcv_for_refresher(
    netuid: str,
    *,
    cache_path: str,
    pairs_path: str,
) -> List[Dict[str, Any]]:
    from internal.indicators.price_fetcher import fetch_ohlcv

    return fetch_ohlcv(
        netuid,
        cache_path=cache_path,
        pairs_path=pairs_path,
        use_cache=True,
        write_cache=False,
    )


def _build_cache_entry(candles: List[Dict[str, Any]], source: str) -> Dict[str, Any]:
    from internal.indicators.price_fetcher import _now_iso

    now = time.time()
    return {
        "source": source,
        "cached_at": now,
        "fetched_at": _now_iso(),
        "candles": candles,
    }


def run_refresh_cycle(
    *,
    cache_path: Optional[str] = None,
    pairs_path: Optional[str] = None,
    netuids: Optional[List[str]] = None,
    batch_size: Optional[int] = None,
    fetcher: Optional[Callable[[], None]] = None,
) -> bool | Dict[str, Any]:
    """Run one refresh cycle. Returns bool when ``fetcher`` is set, else stats dict."""
    if not _cycle_lock.acquire(blocking=False):
        return False if fetcher else {"ok": False, "skipped": True, "updated": 0}
    try:
        if fetcher is not None:
            fetcher()
            return True

        from internal.indicators.price_fetcher import (
            PRICE_CACHE_PATH,
            PRICE_PAIRS_PATH,
            _price_sources_for_subnet,
            update_price_cache,
        )

        cache = cache_path or PRICE_CACHE_PATH
        pairs = pairs_path or PRICE_PAIRS_PATH
        ids = list(netuids) if netuids is not None else _netuids_from_pairs(pairs)
        chunk_size = batch_size or PRICE_CACHE_REFRESH_BATCH_SIZE
        pair_map = _load_price_pairs(pairs)
        updated = 0

        for offset in range(0, len(ids), chunk_size):
            chunk = ids[offset : offset + chunk_size]
            batch_entries: Dict[str, Dict[str, Any]] = {}
            for netuid in chunk:
                sources = _price_sources_for_subnet(netuid, pair_map)
                if sources and sources[0].get("source") == "geckoterminal":
                    time.sleep(PRICE_CACHE_GECO_PACE_SECONDS)
                candles = _fetch_ohlcv_for_refresher(
                    netuid, cache_path=cache, pairs_path=pairs
                )
                if not candles:
                    continue
                source = "refresher"
                for src in sources:
                    if src.get("source") in (
                        "geckoterminal",
                        "taomarketcap",
                        "blockmachine",
                    ):
                        source = src["source"]
                        if source == "taomarketcap":
                            source = "taomarketcap_derived"
                        elif source == "blockmachine":
                            source = "blockmachine_derived"
                        break
                batch_entries[str(netuid)] = _build_cache_entry(candles, source)
                updated += 1

            if not batch_entries:
                continue

            def _merge(data: Dict[str, Any], entries: Dict[str, Dict[str, Any]] = batch_entries) -> bool:
                for key, entry in entries.items():
                    data[key] = entry
                return True

            update_price_cache(cache, _merge)

        return {"ok": True, "skipped": False, "updated": updated}
    finally:
        _cycle_lock.release()


def start_price_cache_refresher(*, immediate: bool = False) -> Dict[str, Any]:
    """Register the interval job on the shared background scheduler."""
    global _started
    with _start_lock:
        if _started:
            return {"started": False, "reason": "already running"}
        _started = True

    from internal.job_scheduler import schedule_interval_seconds

    delay = 0 if immediate else max(15, PRICE_CACHE_REFRESH_BOOT_DEFER_SECONDS)
    interval = max(60, PRICE_CACHE_REFRESH_MINUTES * 60)

    def _tick() -> None:
        stats = run_refresh_cycle()
        if isinstance(stats, dict) and stats.get("skipped"):
            logger.info("price cache refresh skipped: cycle in flight")
        elif isinstance(stats, dict):
            logger.info("price cache refresh updated %s netuids", stats.get("updated", 0))

    schedule_interval_seconds(
        "price-cache-refresher",
        _tick,
        interval,
        start_delay_seconds=delay,
    )
    return {"started": True, "interval_seconds": interval, "start_delay_seconds": delay}