import asyncio
import logging
import re
import time

import httpx

import server
from internal.analytics import report as report_mod

SUBNET = {
    "netuid": 1,
    "name": "Apex",
    "price": 0.5,
    "price_change_24h": 3.2,
    "apy": 18.0,
    "emission": 1.2,
    "total_stake": 1000,
}


def _stub_registry(monkeypatch, subnets=None, delay=0.0):
    rows = [SUBNET] if subnets is None else subnets

    def _fetch(*_args, **_kwargs):
        time.sleep(delay)
        return rows, "registry"

    monkeypatch.setattr(server, "_get_subnets_with_source", _fetch)
    monkeypatch.setattr(report_mod, "run_backtest", lambda limit=500: {"history": []})


def test_report_includes_numeric_judge_scores(monkeypatch):
    _stub_registry(monkeypatch)

    report = report_mod.build_subnet_report(1)

    judges = report["sections"]["judges"]
    for lane in ("oracle", "echo", "pulse"):
        assert isinstance(judges.get(lane), dict)
        assert re.search(rf"\*\*{lane.title()}\*\*: score -?\d", report["markdown"])
    assert "**Consensus**" not in report["markdown"]


def test_public_report_json_omits_consensus_verdict(monkeypatch):
    from fastapi.testclient import TestClient

    _stub_registry(monkeypatch)
    body = TestClient(server.app).get("/api/report/1").json()

    judges = body["sections"]["judges"]
    assert "consensus" not in judges
    assert isinstance(judges.get("oracle"), dict)


def test_score_failure_logs_one_warning_and_report_survives(monkeypatch, caplog):
    _stub_registry(monkeypatch, [{**SUBNET, "netuid": 77}])

    def _boom(*_args, **_kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(report_mod, "score_subnet", _boom)

    with caplog.at_level(logging.WARNING):
        report = report_mod.build_subnet_report(77)

    hits = [r for r in caplog.records if r.levelno == logging.WARNING and "77" in r.getMessage()]
    assert len(hits) == 1
    assert "boom" in hits[0].getMessage() or "RuntimeError" in hits[0].getMessage()
    assert report["status"] == "success"
    assert "**Oracle**: —" in report["markdown"]


def test_api_report_does_not_block_event_loop(monkeypatch):
    # build_subnet_report imports server._get_subnets_with_source at call time (report.py:81),
    # so patching it on `server` is what the route really hits.
    _stub_registry(monkeypatch)
    entered = []

    def _slow_fetch(*_args, **_kwargs):
        entered.append(time.monotonic())
        time.sleep(1.5)
        return [SUBNET], "registry"

    monkeypatch.setattr(server, "_get_subnets_with_source", _slow_fetch)
    result = {}

    async def _run():
        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:

            async def _report():
                resp = await client.get("/api/report/1")
                result["report"] = (resp.status_code, time.monotonic())

            report_task = asyncio.create_task(_report())
            planned = time.monotonic() + 0.1
            await asyncio.sleep(0.1)
            health = await client.get("/health")
            result["health"] = (health.status_code, time.monotonic())
            result["planned"] = planned
            await report_task

    asyncio.run(_run())

    assert entered, "report never reached the slow registry fetch"
    assert result["health"][0] == 200 and result["report"][0] == 200
    # A blocked loop cannot serve /health until the 1.5s fetch ends; a free loop answers fast.
    assert result["health"][1] - result["planned"] < 0.8
    assert result["health"][1] < result["report"][1]
