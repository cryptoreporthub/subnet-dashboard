"""Phase N — calibration API routes."""

from __future__ import annotations

import hmac
import json
import os
from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse


from internal.api_errors import public_error
from internal.calibration.pipeline import (
    get_calibration_status,
    run_calibration_pipeline,
    start_retrain_async,
)
from internal.learning.freeze import learning_frozen
from internal.rate_limit import limit_or_noop, strict_limit
from internal.request_executor import shared_ledger_read
from internal.run_mode import require_worker_or_bg_web

calibration_router = APIRouter(tags=["calibration"])
_FLAGS = ("dry_run", False), ("force", False), ("async", True)


def _check_admin(request: Request) -> None:
    """Fail closed: no configured token means no caller is admin."""
    token = (os.environ.get("CALIBRATION_ADMIN_TOKEN") or "").strip()
    supplied = (request.headers.get("X-Calibration-Token") or "").strip()
    if not supplied:
        auth = request.headers.get("Authorization", "").strip()
        if auth[:7].lower() == "bearer ":
            supplied = auth[7:].strip()
    if not token or not supplied or not hmac.compare_digest(
        supplied.encode("utf-8"), token.encode("utf-8")
    ):
        raise HTTPException(status_code=403, detail="calibration admin token required")


@calibration_router.get("/api/calibration/status")
async def api_calibration_status() -> Dict[str, Any]:
    return await shared_ledger_read("calibration-status", get_calibration_status)


@calibration_router.post(
    "/api/calibration/retrain", dependencies=[Depends(require_worker_or_bg_web)]
)
@limit_or_noop(strict_limit(), override_defaults=True)
async def api_calibration_retrain(request: Request) -> Dict[str, Any]:
    _check_admin(request)
    raw = await request.body()
    body: Any = {}
    if raw.strip():
        try:
            body = json.loads(raw)
        except ValueError:
            body = None
    if not isinstance(body, dict):
        return JSONResponse(status_code=400, content=public_error("invalid_json"))
    if not all(isinstance(body.get(k, d), bool) for k, d in _FLAGS):
        return JSONResponse(status_code=400, content=public_error("invalid_flags"))

    dry_run = body.get("dry_run", False)
    force = body.get("force", False)
    async_mode = body.get("async", True)

    if not dry_run and learning_frozen():
        raise HTTPException(status_code=409, detail="learning_frozen")

    if async_mode and not dry_run:
        result = start_retrain_async(dry_run=False, force=force)
        if not result.get("started"):
            raise HTTPException(status_code=409, detail=result.get("reason", "in_progress"))
        return {"status": "started", **result}

    return run_calibration_pipeline(dry_run=dry_run, force=force)
