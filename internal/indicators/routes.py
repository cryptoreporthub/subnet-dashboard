"""FastAPI read routes for the technical indicator layer (slice 7)."""

from __future__ import annotations

import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from internal.indicators.convergence import build_indicators_convergence, indicators_convergence_error_payload

logger = logging.getLogger(__name__)

indicators_router = APIRouter(tags=["indicators"])

_INDICATORS_CONVERGENCE_EXECUTOR = ThreadPoolExecutor(
    max_workers=1, thread_name_prefix="indicators-convergence"
)


@indicators_router.get("/api/indicators-convergence")
async def api_indicators_convergence():
    """Return multi-indicator oversold/overbought convergence for top subnets."""
    try:
        import server

        def _build():
            from server import _get_subnets_hydrate

            subnets, _ = _get_subnets_hydrate()
            return build_indicators_convergence(subnets)

        return await server._to_thread_timeout(
            _build,
            server.PICK_HANDLER_TIMEOUT,
            label="indicators-convergence",
            executor=_INDICATORS_CONVERGENCE_EXECUTOR,
        )
    except asyncio.TimeoutError as exc:
        logger.error("indicators convergence timed out: %s", exc)
        return JSONResponse(
            content=indicators_convergence_error_payload(exc),
            headers={"Cache-Control": "no-store"},
        )
    except Exception as exc:
        logger.error("Error fetching indicators convergence: %s", exc)
        return JSONResponse(
            content=indicators_convergence_error_payload(exc),
            headers={"Cache-Control": "no-store"},
        )