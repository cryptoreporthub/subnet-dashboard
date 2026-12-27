"""Serial background refresh for data/price_cache.json (inline worker, issue #1765 PR1)."""

from __future__ import annotations

import logging
import math
import os
import threading
import time
from typing import Any, Dict, List, Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from internal.indicators.price_fetcher import OhlcvFetchOutcome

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


def _netuids_from_pairs(pair_map: Dict[str, Any]) -> List[str]:
    keys: List[str] = []
    for key in pair_map:
        text = str(key)
        if text.isdigit() or (text.startswith("-") and text[1:].isdigit()):
            keys.append(text)
    return sorted(keys, key=lambda item: int(item))


def _refresh_netuid_entry(
    netuid: str,
    *,
    cache_path: str,
    pairs_path: str,
    pair_map: Dict[str, Any],
    existing: Optional[Dict[str, Any]] = None,
    now: Optional[float] = None,
) -> Optional["OhlcvFetchOutcome"]:
    from internal.indicators.price_fetcher import (
        CALIBRATION_HIST_MAX_DAYS,
        DEFAULT_DAYS,
        _cache_entry_age_seconds,
        _deadline_in_future,
        _entry_ttl_seconds,
        _fetch_ohlcv_work,
        _price_sources_for_subnet,
        _source_retry_after_from_entry,
        gecko_cache_entry_usable,
    )

    tick = now if now is not None else time.time()
    sources = _price_sources_for_subnet(netuid, pair_map)
    if isinstance(existing, dict):
        age = _cache_entry_age_seconds(existing, tick)
        if (
            gecko_cache_entry_usable(existing)
            and age is not None
            and age < _entry_ttl_seconds(existing)
        ):
            return None
    if sources and sources[0].get("source") == "geckoterminal":
        cooldowns = _source_retry_after_from_entry(existing)
        if not _deadline_in_future(cooldowns.get("geckoterminal"), tick):
            time.sleep(PRICE_CACHE_GECO_PACE_SECONDS)

    fetch_days = DEFAULT_DAYS
    if isinstance(existing, dict) and str(existing.get("source") or "").endswith("_derived"):
        candles = existing.get("candles")
        if isinstance(candles, list) and candles:
            fetch_days = min(
                max(DEFAULT_DAYS, math.ceil(len(candles) / 24)),
                CALIBRATION_HIST_MAX_DAYS,
            )
    outcome = _fetch_ohlcv_work(
        netuid,
        days=fetch_days,
        cache_path=cache_path,
        pairs_path=pairs_path,
        use_cache=True,
    )
    return outcome if outcome.entry is not None else None


def run_refresh_cycle(
    *,
    cache_path: Optional[str] = None,
    pairs_path: Optional[str] = None,
    netuids: Optional[List[str]] = None,
    batch_size: Optional[int] = None,
) -> Dict[str, Any]:
    """Run one refresh cycle; returns stats (``skipped`` when a cycle is already running)."""
    if not _cycle_lock.acquire(blocking=False):
        return {"ok": False, "skipped": True, "updated": 0}

    try:
        from internal.indicators.price_fetcher import (
            PRICE_CACHE_PATH,
            PRICE_PAIRS_PATH,
            USE_LIVE_PRICES,
            OhlcvFetchOutcome,
            _apply_price_cache_update,
            _load_price_pairs,
            _retry_after_blocks,
            update_price_cache,
        )
        from internal.store.soul_map_io import read_blob_checked

        if not USE_LIVE_PRICES:
            return {
                "ok": True,
                "skipped": False,
                "updated": 0,
                "skipped_retry": 0,
            }

        cache = cache_path or PRICE_CACHE_PATH
        pairs = pairs_path or PRICE_PAIRS_PATH
        pair_map = _load_price_pairs(pairs)
        ids = list(netuids) if netuids is not None else _netuids_from_pairs(pair_map)
        chunk_size = batch_size or PRICE_CACHE_REFRESH_BATCH_SIZE
        updated = 0
        skipped_retry = 0

        for offset in range(0, len(ids), chunk_size):
            chunk = ids[offset : offset + chunk_size]
            outcomes: List[OhlcvFetchOutcome] = []
            for netuid in chunk:
                now = time.time()
                try:
                    checked = read_blob_checked(cache)
                    existing = (checked.blob or {}).get(str(netuid))
                    if _retry_after_blocks(existing, now):
                        skipped_retry += 1
                        continue
                    outcome = _refresh_netuid_entry(
                        netuid,
                        cache_path=cache,
                        pairs_path=pairs,
                        pair_map=pair_map,
                        existing=existing if isinstance(existing, dict) else None,
                        now=now,
                    )
                except Exception as exc:
                    logger.warning(
                        "price cache refresh netuid %s skipped: %s", netuid, exc
                    )
                    continue
                if outcome is None:
                    continue
                outcomes.append(outcome)

            if not outcomes:
                continue

            chunk_updated = [0]

            def _merge(
                data: Dict[str, Any],
                batch: List[OhlcvFetchOutcome] = outcomes,
            ) -> bool:
                changed = False
                for outcome in batch:
                    if _apply_price_cache_update(
                        data,
                        outcome.cache_key,
                        outcome.entry,
                        candles=outcome.candles,
                        source=outcome.source,
                        error=outcome.error,
                        now=outcome.response_at or time.time(),
                        merge_candles=True,
                    ):
                        changed = True
                        if outcome.candles and outcome.source != "unavailable":
                            chunk_updated[0] += 1
                return changed

            try:
                update_price_cache(cache, _merge)
                updated += chunk_updated[0]
            except (TimeoutError, OSError) as exc:
                logger.warning(
                    "price cache refresh batch write skipped for %s: %s",
                    cache,
                    exc,
                )

        return {
            "ok": True,
            "skipped": False,
            "updated": updated,
            "skipped_retry": skipped_retry,
        }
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
        if stats.get("skipped"):
            logger.info("price cache refresh skipped: cycle in flight")
        else:
            logger.info("price cache refresh updated %s netuids", stats.get("updated", 0))

    try:
        schedule_interval_seconds(
            "price-cache-refresher",
            _tick,
            interval,
            start_delay_seconds=delay,
        )
    except Exception:
        with _start_lock:
            _started = False
        raise
    return {"started": True, "interval_seconds": interval, "start_delay_seconds": delay}
