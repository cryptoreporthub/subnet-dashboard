"""Shared subnet feed for council picks, /api/subnets, and ops probes (§30-10, §33)."""

from __future__ import annotations

import json
import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from typing import Any, Dict, List, Tuple

logger = logging.getLogger(__name__)

SUBNETS_LOAD_TIMEOUT = float(os.environ.get("SUBNETS_LOAD_TIMEOUT_SECONDS", "25"))


def subnet_feed_meta(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Infer primary feed source for /api/subnets meta (§27-2)."""
    if not rows:
        return {"source": "registry", "sources": ["registry"]}
    live_bm = sum(
        1
        for r in rows
        if r.get("live") or str(r.get("source") or "").lower() == "blockmachine"
    )
    if live_bm > len(rows) // 2:
        sources = ["blockmachine"]
        if any(
            isinstance(r.get("sources"), list) and "taostats" in r["sources"] for r in rows
        ):
            sources.append("taostats")
        if any(
            isinstance(r.get("sources"), list) and "taomarketcap" in r["sources"] for r in rows
        ) or live_bm < len(rows):
            sources.append("taomarketcap")
        return {"source": "blockmachine", "sources": sources}
    stale_cache = sum(1 for r in rows if str(r.get("source") or "").lower() == "stale_cache")
    if stale_cache > len(rows) // 2:
        return {"source": "stale_cache", "sources": ["stale_cache"]}
    chain_only = sum(1 for r in rows if str(r.get("source") or "").lower() == "chain_only")
    if chain_only > len(rows) // 2:
        return {"source": "chain_only", "sources": ["chain_only"]}
    tmc = sum(
        1
        for r in rows
        if not r.get("stale")
        and (
            str(r.get("source") or "").lower() == "taomarketcap"
            or (
                isinstance(r.get("sources"), list) and "taomarketcap" in r["sources"]
            )
        )
    )
    if tmc > len(rows) // 2:
        return {"source": "taomarketcap", "sources": ["taomarketcap", "registry"]}
    return {"source": "registry", "sources": ["registry"]}


def subnet_enrichment_status(rows: List[Dict[str, Any]]) -> str:
    """Honest enrichment label — independent of membership source attribution."""
    if not rows:
        return "names_only"
    live_bm = sum(
        1
        for r in rows
        if r.get("live") or str(r.get("source") or "").lower() == "blockmachine"
    )
    if live_bm > len(rows) // 2:
        return "live"
    return "names_only"


def _registry_rows() -> List[Dict[str, Any]]:
    path = os.environ.get("REGISTRY_PATH", "config/registry.json")
    try:
        with open(path, "r") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return list(data.values())
    except Exception:
        pass
    return []


def registry_subnet_rows() -> List[Dict[str, Any]]:
    """Instant local subnet rows — no outbound network (hydrate / timeout fallback)."""
    return _registry_rows()


def _load_subnets_inner() -> List[Dict[str, Any]]:
    """Load subnet rows from live/TMC feeds (may hit network)."""
    from fetchers.taomarketcap import get_all_subnets
    from internal.subnet_names import enrich_subnet_rows

    live = get_all_subnets()
    if live:
        return enrich_subnet_rows(live)
    return enrich_subnet_rows(_registry_rows())


def _load_subnets_inner_with_rss() -> List[Dict[str, Any]]:
    """Worker-owned RSS bookends for timed subnet feed loads (#1538)."""
    import contextlib

    scope: contextlib.AbstractContextManager[None] = contextlib.nullcontext()
    try:
        from internal.process_memory import heavy_job_rss_scope

        scope = heavy_job_rss_scope("subnet_feed_load")
    except ImportError:
        pass
    with scope:
        return _load_subnets_inner()


def _registry_fallback_rows() -> List[Dict[str, Any]]:
    try:
        from internal.subnet_names import enrich_subnet_rows

        return enrich_subnet_rows(_registry_rows())
    except Exception:
        return _registry_rows()


def _on_pool_thread() -> bool:
    """True when already on a worker thread (e.g. asyncio.to_thread)."""
    return threading.current_thread() is not threading.main_thread()


def _read_snapshot_rows() -> Tuple[List[Dict[str, Any]], bool]:
    """One universe-snapshot read: (rows served, whether they are stale or degraded)."""
    try:
        from internal.subnet_universe import get_snapshot

        snap = get_snapshot()
        if snap.status == "emergency_registry" or not snap.rows:
            return [], False
        return [dict(row) for row in snap.rows], snap.status != "ok" or bool(snap.degraded)
    except Exception as exc:
        logger.debug("universe snapshot unavailable: %s", exc)
    return [], False


def load_subnets_snapshot_rows() -> List[Dict[str, Any]]:
    """Snapshot-first subnet rows from the shared universe (no outbound network)."""
    return _read_snapshot_rows()[0]


def load_subnets_source(timeout: float | None = None) -> List[Dict[str, Any]]:
    """Return subnets for /api/subnets with a hard timeout and registry fallback."""
    snapshot_rows = load_subnets_snapshot_rows()
    if snapshot_rows:
        return snapshot_rows
    limit = SUBNETS_LOAD_TIMEOUT if timeout is None else timeout
    if limit <= 0:
        try:
            return _load_subnets_inner()
        except Exception as exc:
            logger.warning("subnet feed load failed: %s; using registry fallback", exc)
            return _registry_fallback_rows()
    if _on_pool_thread():
        result: list[List[Dict[str, Any]]] = []
        exc_holder: list[BaseException] = []

        def _run() -> None:
            try:
                result.append(_load_subnets_inner_with_rss())
            except BaseException as exc:
                exc_holder.append(exc)

        worker = threading.Thread(target=_run, daemon=True)
        worker.start()
        worker.join(timeout=limit)
        if worker.is_alive():
            logger.warning(
                "subnet feed load timed out on worker thread after %.0fs; using registry fallback",
                limit,
            )
            return _registry_fallback_rows()
        if exc_holder:
            logger.warning(
                "subnet feed load failed on worker thread: %s; using registry fallback",
                exc_holder[0],
            )
            return _registry_fallback_rows()
        return result[0] if result else _registry_fallback_rows()
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        fut = pool.submit(_load_subnets_inner_with_rss)
        try:
            return fut.result(timeout=limit)
        except FuturesTimeoutError:
            logger.warning(
                "subnet feed load timed out after %.0fs; using registry fallback",
                limit,
            )
        except Exception as exc:
            logger.warning("subnet feed load failed: %s; using registry fallback", exc)
    finally:
        # wait=False: timed-out live fetch must not wedge hydrate APIs (Fly 1-worker).
        pool.shutdown(wait=False, cancel_futures=True)
    return _registry_fallback_rows()


def _feed_layers_from_freshness(remote: Dict[str, Any]) -> Dict[str, Any]:
    """Map worker /api/data-freshness into probe_feed_layers shape."""
    subnet_count = int(remote.get("subnet_count") or 0)
    tmc_count = int(remote.get("tmc_cache_count") or 0)
    registry_count = int(remote.get("registry_count") or 0)
    refresh_complete = remote.get("refresh_complete")
    from internal.live_subnets import resolve_live_row_count_from_remote

    live_row_count = resolve_live_row_count_from_remote(remote)
    stale = bool(remote.get("stale"))
    from internal.live_subnets import blockmachine_effective_source_active, live_cache_partial_refresh

    probe = {
        "exists": subnet_count > 0 or bool(remote.get("last_sync")),
        "stale": stale,
        "live_row_count": live_row_count,
        "refresh_complete": refresh_complete,
    }
    if blockmachine_effective_source_active(probe):
        effective = "blockmachine"
    elif tmc_count > 0:
        effective = "taomarketcap"
    elif registry_count > 0:
        effective = "registry"
    else:
        effective = "none"
    return {
        "effective_source": effective,
        "live_cache_partial_refresh": live_cache_partial_refresh(probe),
        "registry_count": registry_count,
        "live_cache": {
            "exists": subnet_count > 0 or bool(remote.get("last_sync")),
            "count": subnet_count,
            "live_row_count": live_row_count,
            "synced_at": remote.get("last_sync"),
            "stale": stale,
            "refresh_complete": refresh_complete,
        },
        "tmc_cache": {"exists": tmc_count > 0, "count": tmc_count},
        "likely_total": int(
            remote.get("effective_total") or max(subnet_count, tmc_count, registry_count)
        ),
    }


def probe_feed_layers() -> Dict[str, Any]:
    """Cheap, non-blocking probe of subnet feed layers (no outbound network)."""
    try:
        from internal.data_volume import worker_data_freshness

        remote = worker_data_freshness()
        if remote:
            return _feed_layers_from_freshness(remote)
    except Exception:
        pass
    from internal.live_subnets import (
        blockmachine_effective_source_active,
        live_cache_partial_refresh,
        read_live_cache_probe,
    )

    registry_count = len(_registry_rows())
    live_cache = read_live_cache_probe()

    tmc_cache = {"exists": False, "count": 0}
    try:
        from fetchers.taomarketcap import get_cached, init_db

        init_db()
        cached = get_cached("all_subnets")
        if cached:
            subs = cached.get("subnets") or []
            tmc_cache = {"exists": True, "count": len(subs)}
    except Exception as exc:
        logger.debug("tmc cache probe failed: %s", exc)

    if blockmachine_effective_source_active(live_cache):
        effective_source = "blockmachine"
    elif tmc_cache["count"] > 0:
        effective_source = "taomarketcap"
    elif registry_count > 0:
        effective_source = "registry"
    else:
        effective_source = "none"

    return {
        "effective_source": effective_source,
        "live_cache_partial_refresh": live_cache_partial_refresh(live_cache),
        "registry_count": registry_count,
        "live_cache": live_cache,
        "tmc_cache": tmc_cache,
        "likely_total": max(live_cache["count"], tmc_cache["count"], registry_count),
    }


def get_council_subnet_feed(timeout: float | None = None) -> Tuple[List[Dict[str, Any]], str]:
    """Publish-path feed: ok universe snapshot only. Display uses load_subnets_source.

    ``timeout`` is unused: the snapshot read is in-memory. Kept so callers that
    pass ``timeout=`` (cockpit, judges) stay valid.
    """
    try:
        from internal.subnet_universe import get_snapshot

        snap = get_snapshot()
        if snap.status != "ok" or bool(snap.degraded) or not snap.rows:
            return [], "none"
        # Only rows with live market data are admitted to scoring: no carried, chain-only
        # or registry-only rows.
        rows = [
            dict(row)
            for row in snap.rows
            if not row.get("stale") and str(row.get("source") or "").lower() not in ("registry", "none")
        ]
        if not rows:
            return [], "none"
        meta = subnet_feed_meta(rows)
        return rows, str(meta.get("source") or "none")
    except Exception as exc:
        logger.debug("council feed unavailable: %s", exc)
        return [], "none"


def load_subnets_for_display(timeout: float = 4.0) -> List[Dict[str, Any]]:
    """TMC/live enriched rows for pump desk + hydrate; registry fallback when feeds timeout."""
    from internal.subnet_names import enrich_subnet_rows

    try:
        rows = load_subnets_source(timeout=timeout)
    except Exception as exc:
        logger.warning("display subnet load failed: %s; using registry fallback", exc)
        rows = []
    if rows:
        return rows
    return enrich_subnet_rows(registry_subnet_rows())


def load_pick_subnets() -> List[Dict[str, Any]]:
    """Display/learning rows: TMC/live then registry. Publish uses get_council_subnet_feed."""
    from internal.subnet_names import enrich_subnet_rows

    try:
        rows = load_subnets_source()
    except Exception as exc:
        logger.warning("pick subnet load failed: %s; using registry fallback", exc)
        rows = []
    if rows:
        return rows
    return enrich_subnet_rows(registry_subnet_rows())


def warm_subnet_feed() -> None:
    """Boot-time warmup: prime TMC/live caches so first /api/subnets is fast."""
    try:
        rows = load_subnets_source()
        meta = subnet_feed_meta(rows)
        logger.info(
            "subnet feed warmup: %d rows source=%s",
            len(rows or []),
            meta.get("source"),
        )
    except Exception as exc:
        logger.warning("subnet feed warmup failed: %s", exc)
