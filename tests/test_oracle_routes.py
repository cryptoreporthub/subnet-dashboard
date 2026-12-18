"""HTTP tests for the Oracle snapshot stub (slice 9)."""

import asyncio
import time

import httpx

from fastapi.testclient import TestClient

import server
from server import app


def test_oracle_returns_snapshot():
    with TestClient(app) as client:
        response = client.get("/api/oracle")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] in ("success", "stub")
    assert "data" in body
    assert isinstance(body["data"], list)


def test_api_oracle_does_not_block_event_loop(monkeypatch):
    entered = []

    def _slow_display():
        entered.append(time.monotonic())
        time.sleep(1.5)
        return ([{"netuid": 1, "name": "A", "price": 1.0}], "registry")

    monkeypatch.setattr(server, "_display_subnets", _slow_display)
    result = {}

    async def _run():
        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:

            async def _oracle():
                resp = await client.get("/api/oracle")
                result["oracle"] = (resp.status_code, time.monotonic())

            oracle_task = asyncio.create_task(_oracle())
            planned = time.monotonic() + 0.1
            await asyncio.sleep(0.1)
            health = await client.get("/health")
            result["health"] = (health.status_code, time.monotonic())
            result["planned"] = planned
            await oracle_task

    asyncio.run(_run())

    assert entered, "oracle never reached the slow display fetch"
    assert result["health"][0] == 200 and result["oracle"][0] == 200
    assert result["health"][1] - result["planned"] < 0.8
    assert result["health"][1] < result["oracle"][1]