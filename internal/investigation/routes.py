"""FastAPI routes for on-chain investigation."""

from __future__ import annotations

import asyncio
import os
from typing import Any, Callable, List, Optional

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StrictInt, ValidationError, field_validator

from internal.investigation.service import (
    build_investigation_report,
    investigate_owner_check,
    investigate_subnet_sellers,
    investigate_wallet,
    trace_wallet_flow,
)
from internal.rate_limit import limit_or_noop, strict_limit
from internal.request_executor import to_thread_timeout
from internal.ss58 import validate_ss58

investigation_router = APIRouter(tags=["investigation"])

INVESTIGATION_HANDLER_TIMEOUT = float(
    os.environ.get("INVESTIGATION_HANDLER_TIMEOUT_SECONDS", "8")
)


def require_wallet(value: str) -> str:
    try:
        return validate_ss58(value)
    except ValueError:
        raise HTTPException(status_code=422, detail="invalid wallet address") from None


def require_netuid(netuid: int) -> int:
    if netuid < 0:
        raise HTTPException(status_code=422, detail="netuid must be 0 or greater")
    return netuid


class InvestigateAskIn(BaseModel):
    question: str = Field(min_length=1, max_length=1000)
    netuid: Optional[StrictInt] = Field(None, ge=0)
    wallet: Optional[str] = Field(None, max_length=128)

    @field_validator("wallet")
    @classmethod
    def _wallet_valid(cls, v: Optional[str]) -> Optional[str]:
        if v is None or not v.strip():
            return None
        return validate_ss58(v)

    @field_validator("question")
    @classmethod
    def _question_not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("question must not be blank")
        return v


async def _offload(fn: Callable[[], Any], *, label: str) -> Any:
    try:
        return await to_thread_timeout(fn, INVESTIGATION_HANDLER_TIMEOUT, label=label)
    except asyncio.TimeoutError:
        return {"status": "error", "error": "timeout"}


@investigation_router.get("/api/investigate/subnet/{netuid}/sellers")
async def api_subnet_sellers(netuid: int, days: int = Query(7, ge=1, le=90), limit: int = Query(50, ge=1, le=200)):
    require_netuid(netuid)

    def _work():
        result = investigate_subnet_sellers(netuid, limit=limit)
        result["days_requested"] = days
        return result

    return await _offload(_work, label="investigate-sellers")


@investigation_router.get("/api/investigate/wallet/{wallet}")
async def api_wallet_activity(wallet: str, days: int = Query(30, ge=1, le=365), limit: int = Query(50, ge=1, le=200)):
    wallet = require_wallet(wallet)

    def _work():
        result = investigate_wallet(wallet, limit=limit)
        result["days_requested"] = days
        return result

    return await _offload(_work, label="investigate-wallet")


@investigation_router.get("/api/investigate/wallet/{wallet}/flow")
async def api_wallet_flow(
    wallet: str,
    counterparty: Optional[str] = Query(None, description="Optional second wallet to trace against"),
    days: int = Query(30, ge=1, le=365),
    limit: int = Query(50, ge=1, le=200),
):
    wallet = require_wallet(wallet)
    if counterparty is not None and counterparty.strip():
        counterparty = require_wallet(counterparty)
    else:
        counterparty = None

    def _work():
        result = trace_wallet_flow(wallet, counterparty=counterparty, limit=limit)
        result["days_requested"] = days
        return result

    return await _offload(_work, label="investigate-flow")


@investigation_router.get("/api/investigate/subnet/{netuid}/owner-check")
async def api_owner_check(netuid: int, wallets: str = Query("", description="Comma-separated SS58 addresses")):
    require_netuid(netuid)
    parsed: List[str] = [require_wallet(w.strip()) for w in wallets.split(",") if w.strip()]

    def _work():
        return investigate_owner_check(netuid, parsed)

    return await _offload(_work, label="investigate-owner-check")


@investigation_router.post(
    "/api/investigate/ask",
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": InvestigateAskIn.model_json_schema()}},
        }
    },
    responses={
        422: {
            "description": "Validation Error",
            "content": {
                "application/json": {"schema": {"$ref": "#/components/schemas/HTTPValidationError"}}
            },
        }
    },
)
@limit_or_noop(strict_limit(), override_defaults=True)
async def api_investigate_ask(request: Request):
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    try:
        ask_in = InvestigateAskIn.model_validate(payload)
    except ValidationError as exc:
        return JSONResponse(
            {"detail": jsonable_encoder(exc.errors(include_url=False, include_input=False))},
            status_code=422,
        )

    def _work():
        return build_investigation_report(ask_in.question, netuid=ask_in.netuid, wallet=ask_in.wallet)

    return await _offload(_work, label="investigate-ask")
