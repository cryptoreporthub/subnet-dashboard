"""FastAPI read routes for the technical indicator layer (slice 7)."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, List

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from internal.indicators.convergence import build_indicators_convergence, indicators_convergence_error_payload

logger = logging.getLogger(__name__)

indicators_router = APIRouter(tags=["indicators"])


@indicators_router.get("/api/indicators-convergence")
async def api_indicators_convergence():
    """Return multi-indicator oversold/overbought convergence for top subnets."""
    try:
        from server import _get_subnets_hydrate

        subnets, _ = await asyncio.to_thread(_get_subnets_hydrate)
        return build_indicators_convergence(subnets)
    except Exception as exc:
        logger.error("Error fetching indicators convergence: %s", exc)
        return JSONResponse(
            content=indicators_convergence_error_payload(exc),
            headers={"Cache-Control": "no-store"},
        )