"""Middleware: proxy volume-backed APIs to worker when split_v2 web has no volume."""

from __future__ import annotations

import os

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from typing import Mapping, Optional

from starlette.responses import JSONResponse, Response


def worker_peer_loop_block_response(headers: Mapping) -> Optional[JSONResponse]:
    """Block split_v2 web from re-entering worker peer routes (X-Worker-Proxy loop guard)."""
    flag = os.environ.get("DISABLE_WORKER_PROXY", "").strip().lower()
    if flag in ("1", "true", "yes", "on"):
        return None
    from internal.data_volume import needs_worker_volume_proxy
    from internal.rate_limit import _header_ci

    if needs_worker_volume_proxy() and _header_ci(headers, "x-worker-proxy"):
        return JSONResponse(
            status_code=404,
            content={"detail": "worker_peer_only_on_worker_machine"},
        )
    return None


class WorkerVolumeProxyMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next) -> Response:
        flag = os.environ.get("DISABLE_WORKER_PROXY", "").strip().lower()
        if flag in ("1", "true", "yes", "on"):
            return await call_next(request)
        blocked = worker_peer_loop_block_response(request.headers)
        if blocked is not None:
            return blocked
        from internal.worker_proxy import (
            proxy_get_to_worker,
            proxy_post_to_worker,
            should_proxy_path,
            should_proxy_write_path,
        )

        path = request.url.path
        if request.method == "GET" and should_proxy_path(path):
            return await proxy_get_to_worker(request)
        if should_proxy_write_path(request.method, path):
            return await proxy_post_to_worker(request)
        return await call_next(request)
