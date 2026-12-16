"""Optional GET /api/cockpit/sections — mount via learning_router or server (Agent B)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from fastapi import APIRouter, Query, Request
from starlette.responses import StreamingResponse

from internal.cockpit.picks_snapshot import _load_day_snapshot, build_picks_snapshot
from internal.cockpit.sections import get_cockpit_sections

logger = logging.getLogger(__name__)

cockpit_router = APIRouter(tags=["cockpit"])

_PICKS_BUILD_TIMEOUT = float(os.environ.get("COCKPIT_PICKS_TIMEOUT", "3"))
_SECTIONS_BUILD_TIMEOUT = float(os.environ.get("COCKPIT_SECTIONS_TIMEOUT", "3"))
_SECTIONS_TTL = float(os.environ.get("COCKPIT_SECTIONS_CACHE_SECONDS", "60"))
_SECTIONS_LOCK = threading.Lock()
_SECTIONS_CACHE: dict = {"at": 0.0, "payload": None}
_SECTIONS_SEM = threading.Semaphore(int(os.environ.get("COCKPIT_HEAVY_CONCURRENCY", "2")))
_SECTIONS_BG_LOCK = threading.Lock()
_SECTIONS_BG_REFRESHING = False
# Own pool: the default executor can be full of orphaned hour builds.
_DAY_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cockpit-day")
_PICKS_BUILD_LOCK = threading.Lock()


def _kick_sections_background_refresh() -> None:
    global _SECTIONS_BG_REFRESHING
    with _SECTIONS_BG_LOCK:
        if _SECTIONS_BG_REFRESHING:
            return
        _SECTIONS_BG_REFRESHING = True

    def _run() -> None:
        global _SECTIONS_BG_REFRESHING
        try:
            if not _SECTIONS_LOCK.acquire(blocking=False):
                return
            try:
                if not _SECTIONS_SEM.acquire(blocking=False):
                    return
                try:
                    payload = get_cockpit_sections()
                    _SECTIONS_CACHE["payload"] = payload
                    _SECTIONS_CACHE["at"] = time.time()
                finally:
                    _SECTIONS_SEM.release()
            finally:
                _SECTIONS_LOCK.release()
        except Exception as exc:
            logger.warning("cockpit sections background refresh failed: %s", exc)
        finally:
            with _SECTIONS_BG_LOCK:
                _SECTIONS_BG_REFRESHING = False

    threading.Thread(target=_run, name="cockpit-sections-refresh", daemon=True).start()


def _emitted_at_z() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _build_sections_payload_sync() -> dict:
    now = time.time()
    cached = _SECTIONS_CACHE.get("payload")
    if isinstance(cached, dict) and now - float(_SECTIONS_CACHE.get("at") or 0) < _SECTIONS_TTL:
        return cached
    if isinstance(cached, dict):
        _kick_sections_background_refresh()
        return cached
    if not _SECTIONS_LOCK.acquire(blocking=False):
        return {"status": "busy", "sections": []}
    try:
        now = time.time()
        cached = _SECTIONS_CACHE.get("payload")
        if isinstance(cached, dict) and now - float(_SECTIONS_CACHE.get("at") or 0) < _SECTIONS_TTL:
            return cached
        if not _SECTIONS_SEM.acquire(blocking=False):
            return {"status": "busy", "sections": []}
        try:
            payload = get_cockpit_sections()
            _SECTIONS_CACHE["payload"] = payload
            _SECTIONS_CACHE["at"] = time.time()
            return payload
        finally:
            _SECTIONS_SEM.release()
    finally:
        _SECTIONS_LOCK.release()


async def _build_sections_payload() -> dict:
    # get_cockpit_sections() runs 12 synchronous file/HTTP builders (including
    # _build_council_picks -> summarize_picks_lite(), which is file-backed and
    # does not score the subnet universe). A live py-spy dump caught this work
    # (via the SSE stream below) holding the event loop in production — dispatch
    # off-thread with a bounded wait, same pattern as _build_picks_payload() above.
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(_build_sections_payload_sync),
            timeout=_SECTIONS_BUILD_TIMEOUT,
        )
    except asyncio.TimeoutError:
        logger.warning("cockpit.sections build timed out after %.1fs", _SECTIONS_BUILD_TIMEOUT)
        cached = _SECTIONS_CACHE.get("payload")
        if isinstance(cached, dict):
            stale = dict(cached)
            stale["status"] = "stale"
            return stale
        return {"status": "timeout", "sections": []}


async def _format_sections_event(emitted_at: str) -> str:
    payload = await _build_sections_payload()
    data = {
        "type": "cockpit.sections",
        "version": 1,
        "status": payload.get("status", "success"),
        "emitted_at": emitted_at,
        "sections": payload.get("sections", []),
    }
    body = json.dumps(data, separators=(",", ":"))
    return f"event: cockpit.sections\nid: {emitted_at}\ndata: {body}\n\n"


def _build_picks_single_flight() -> dict:
    try:
        return build_picks_snapshot()
    finally:
        _PICKS_BUILD_LOCK.release()


async def _build_picks_payload() -> dict:
    try:
        if not _PICKS_BUILD_LOCK.acquire(blocking=False):
            raise asyncio.TimeoutError
        # shield: cancelling a queued build would skip its finally and leak the lock.
        build = asyncio.get_running_loop().run_in_executor(None, _build_picks_single_flight)
        return await asyncio.wait_for(asyncio.shield(build), timeout=_PICKS_BUILD_TIMEOUT)
    except asyncio.TimeoutError:
        logger.warning("cockpit.picks build timed out after %.1fs", _PICKS_BUILD_TIMEOUT)
        day = {"action": "HOLD", "published": False, "reason": "snapshot timeout"}
        try:
            day = await asyncio.wait_for(
                asyncio.get_running_loop().run_in_executor(_DAY_EXECUTOR, _load_day_snapshot),
                timeout=_PICKS_BUILD_TIMEOUT,
            )
        except Exception as exc:
            logger.warning("cockpit.picks day read failed: %r", exc)
        return {
            "type": "cockpit.picks",
            "version": 1,
            "emitted_at": _emitted_at_z(),
            "status": "timeout",
            "hour": {"picks": [], "meta": {"quiet_reason": "Hour watch delayed — retry shortly"}},
            "day": day,
        }


def _format_picks_event(data: dict, emitted_at: str) -> str:
    data = dict(data)
    data["emitted_at"] = data.get("emitted_at") or emitted_at
    body = json.dumps(data, separators=(",", ":"))
    return f"event: cockpit.picks\nid: {emitted_at}\ndata: {body}\n\n"


async def _cockpit_stream(request: Request, once: bool):
    yield f"retry: 15000\n"
    yield f": open {_emitted_at_z()}\n\n"
    emitted_at = _emitted_at_z()
    picks = await _build_picks_payload()
    yield _format_picks_event(picks, emitted_at)
    if once:
        return
    yield await _format_sections_event(emitted_at)

    elapsed = 0
    while True:
        if await request.is_disconnected():
            break
        try:
            await asyncio.sleep(1)
        except asyncio.CancelledError:
            break
        elapsed += 1
        if elapsed % 15 == 0:
            yield f": heartbeat {_emitted_at_z()}\n\n"
        if elapsed % 60 == 0:
            picks = await _build_picks_payload()
            yield _format_picks_event(picks, _emitted_at_z())
        if elapsed % 300 == 0:
            yield await _format_sections_event(_emitted_at_z())


@cockpit_router.get("/api/cockpit/sections")
async def api_cockpit_sections():
    """Return all 12 Premium Cockpit sections with live summaries."""
    return await _build_sections_payload()


@cockpit_router.get("/api/cockpit/stream")
async def api_cockpit_stream(
    request: Request,
    once: int | None = Query(None),
):
    """SSE stream: cockpit.picks every 60s, cockpit.sections every 300s."""
    headers = {
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
    }
    return StreamingResponse(
        _cockpit_stream(request, once == 1),
        media_type="text/event-stream",
        headers=headers,
    )
