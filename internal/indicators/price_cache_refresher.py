"""Serial background refresh for data/price_cache.json (inline worker, issue #1765 PR1)."""

from __future__ import annotations

import logging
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


def _universe_netuids() -> List[str]:
    """Live subnets from subnet_universe (root excluded), or [] when it is unavailable."""
    try:
        from internal.subnet_universe import get_netuids

        ids = [str(n) for n in get_netuids() if n > 0]
    except Exception as exc:
        logger.warning("price cache refresh universe lookup failed; using pair keys only: %s", exc)
        return []
    if not ids:
        logger.warning("price cache refresh universe empty; using pair keys only")
    return ids


def _is_fresh_entry(existing: Any, now: float) -> bool:
    if not isinstance(existing, dict):
        return False
    from internal.indicators.price_fetcher import (
        _cache_entry_age_seconds,
        _entry_ttl_seconds,
        gecko_cache_entry_usable,
    )

    age = _cache_entry_age_seconds(existing, now)
    return (
        gecko_cache_entry_usable(existing)
        and age is not None
        and age < _entry_ttl_seconds(existing)
    )


def _netuids_stalest_first(
    pair_map: Dict[str, Any],
    cache_blob: Optional[Dict[str, Any]],
    extra_netuids: Optional[List[str]] = None,
) -> List[str]:
    """Order netuids stalest-first from one cache snapshot (issue #1771 Part C)."""
    blob = cache_blob if isinstance(cache_blob, dict) else {}

    def _sort_key(nid: str) -> tuple:
        entry = blob.get(str(nid))
        if not isinstance(entry, dict):
            return (0.0, 0, "", int(nid))
        try:
            cached_at = float(entry.get("cached_at", 0.0))
        except (TypeError, ValueError):
            cached_at = 0.0
        return (
            cached_at,
            1,
            str(entry.get("last_attempt_at") or ""),
            int(nid),
        )

    ids = set(_netuids_from_pairs(pair_map))
    if extra_netuids:
        ids.update(extra_netuids)
    return sorted(ids, key=_sort_key)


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
        DEFAULT_DAYS,
        _deadline_in_future,
        _effective_source_retry_after,
        _fetch_ohlcv_work,
        _price_sources_for_subnet,
    )

    tick = now if now is not None else time.time()
    sources = _price_sources_for_subnet(netuid, pair_map)
    if _is_fresh_entry(existing, tick):
        return None
    if sources and sources[0].get("source") == "geckoterminal":
        if not _deadline_in_future(
            _effective_source_retry_after(existing, "geckoterminal"), tick
        ):
            time.sleep(PRICE_CACHE_GECO_PACE_SECONDS)

    outcome = _fetch_ohlcv_work(
        netuid,
        days=DEFAULT_DAYS,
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
            _deadline_in_future,
            _load_price_pairs,
            _retry_after_blocks,
            update_price_cache,
        )
        from internal.store.soul_map_io import read_blob_checked

        if not USE_LIVE_PRICES:
            return {
                "ok": True,
                "skipped": False,
                "disabled": True,
                "total": 0,
                "updated": 0,
                "fresh": 0,
                "skipped_retry": 0,
                "rate_limited": 0,
                "failed": 0,
            }

        cache = cache_path or PRICE_CACHE_PATH
        pairs = pairs_path or PRICE_PAIRS_PATH
        pair_map = _load_price_pairs(pairs)
        if netuids is not None:
            ids = list(netuids)
        else:
            snapshot = read_blob_checked(cache)
            ids = _netuids_stalest_first(
                pair_map, snapshot.blob, extra_netuids=_universe_netuids()
            )
        chunk_size = batch_size or PRICE_CACHE_REFRESH_BATCH_SIZE
        updated = 0
        fresh = 0
        skipped_retry = 0
        rate_limited = 0
        failed = 0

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
                    existing_dict = existing if isinstance(existing, dict) else None
                    outcome = _refresh_netuid_entry(
                        netuid,
                        cache_path=cache,
                        pairs_path=pairs,
                        pair_map=pair_map,
                        existing=existing_dict,
                        now=now,
                    )
                except Exception as exc:
                    failed += 1
                    logger.warning(
                        "price cache refresh netuid %s skipped: %s", netuid, exc
                    )
                    continue
                if outcome is None:
                    if _is_fresh_entry(existing_dict, now):
                        fresh += 1
                    else:
                        rate_limited += 1
                    continue
                if not outcome.candles or outcome.source == "unavailable":
                    src_cd = (
                        outcome.entry.get("source_retry_after")
                        if isinstance(outcome.entry, dict)
                        else None
                    )
                    has_live_cd = isinstance(src_cd, dict) and any(
                        _deadline_in_future(v, now) for v in src_cd.values()
                    )
                    if has_live_cd or "429" in str(outcome.error or ""):
                        rate_limited += 1
                    else:
                        failed += 1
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
                    ):
                        changed = True
                        if outcome.candles and outcome.source != "unavailable":
                            chunk_updated[0] += 1
                return changed

            try:
                update_price_cache(cache, _merge)
                updated += chunk_updated[0]
            except (TimeoutError, OSError) as exc:
                failed += sum(
                    1 for o in outcomes if o.candles and o.source != "unavailable"
                )
                logger.warning(
                    "price cache refresh batch write skipped for %s: %s",
                    cache,
                    exc,
                )

        return {
            "ok": True,
            "skipped": False,
            "total": len(ids),
            "updated": updated,
            "fresh": fresh,
            "skipped_retry": skipped_retry,
            "rate_limited": rate_limited,
            "failed": failed,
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
        elif stats.get("disabled"):
            logger.info("price cache refresh disabled: INDICATOR_USE_LIVE_PRICES=false")
        else:
            logger.info(
                "price cache refresh total=%s updated=%s fresh=%s skipped_retry=%s rate_limited=%s failed=%s",
                stats.get("total", 0),
                stats.get("updated", 0),
                stats.get("fresh", 0),
                stats.get("skipped_retry", 0),
                stats.get("rate_limited", 0),
                stats.get("failed", 0),
            )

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
