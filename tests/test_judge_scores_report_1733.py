"""Issue #1733: subnet report and share page must show judge scores."""
import asyncio
import inspect
import logging
import time

import httpx
import pytest
from fastapi.testclient import TestClient

import internal.analytics.report as report_mod
import internal.share_pages.routes as share_routes
import server
from internal.judges.subnet_judges import score_subnet
from server import app

SUBNET = {"netuid": 5, "name": "Alpha", "price": 1.2, "price_change_24h": 3.0, "apy": 0.1}
SCORES = {"oracle": 0.8123, "echo": 0.6234, "pulse": 0.4345}


def _judges():
    out = {lane: {"score": s, "confidence": 0.5} for lane, s in SCORES.items()}
    out["consensus"] = {"score": 0.6, "verdict": "long", "contested": False}
    return out


@pytest.fixture
def registry(monkeypatch):
    monkeypatch.setattr(server, "_get_subnets_with_source", lambda timeout=None: ([SUBNET], "test"))
    monkeypatch.setattr(report_mod, "run_backtest", lambda limit=500: {"history": []})


@pytest.fixture
def signature_checked_scorer(monkeypatch):
    def fake(*args, **kwargs):
        inspect.signature(score_subnet).bind(*args, **kwargs)
        return _judges()

    monkeypatch.setattr(report_mod, "score_subnet", fake)


def test_report_includes_all_lane_scores(registry, signature_checked_scorer):
    report = report_mod.build_subnet_report(5)
    judges = report["sections"]["judges"]
    for lane, score in SCORES.items():
        assert judges[lane]["score"] == score
        assert f"- **{lane.title()}**: score {score}" in report["markdown"]


def test_consensus_verdict_stays_out_of_public_report(registry, signature_checked_scorer):
    report = report_mod.build_subnet_report(5)
    assert "consensus" not in report["sections"]["judges"]
    assert "consensus" not in report["markdown"].lower()


def test_scorer_failure_is_logged_once_and_report_survives(registry, monkeypatch, caplog):
    def boom(*args, **kwargs):
        raise RuntimeError("scorer-exploded")

    monkeypatch.setattr(report_mod, "score_subnet", boom)
    with caplog.at_level(logging.WARNING):
        report = report_mod.build_subnet_report(5)
    assert report["status"] == "success"
    assert report["sections"]["judges"] == {}
    assert "- **Oracle**: —" in report["markdown"]
    hits = [
        r for r in caplog.records
        if r.levelno == logging.WARNING and "scorer-exploded" in r.getMessage()
    ]
    assert len(hits) == 1
    assert "SN5" in hits[0].getMessage()


def test_report_scores_from_real_scorer(registry):
    report = report_mod.build_subnet_report(5)
    assert set(report["sections"]["judges"]) >= {"oracle", "echo", "pulse"}


def test_api_report_does_not_block_the_event_loop(monkeypatch, signature_checked_scorer):
    def slow_registry(timeout=None):
        time.sleep(1.0)
        return [SUBNET], "test"

    monkeypatch.setattr(server, "_get_subnets_with_source", slow_registry)
    monkeypatch.setattr(report_mod, "run_backtest", lambda limit=500: {"history": []})

    async def run():
        gaps = []
        stop = asyncio.Event()

        async def ticker():
            last = time.perf_counter()
            while not stop.is_set():
                await asyncio.sleep(0.02)
                now = time.perf_counter()
                gaps.append(now - last)
                last = now

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            tick_task = asyncio.create_task(ticker())
            await asyncio.sleep(0.1)
            started = time.perf_counter()
            resp = await c.get("/api/report/5")
            elapsed = time.perf_counter() - started
            stop.set()
            await tick_task
        return resp.status_code, elapsed, max(gaps)

    status, elapsed, worst_gap = asyncio.run(run())
    assert status == 200
    assert elapsed >= 0.9
    assert worst_gap < 0.5


@pytest.mark.parametrize("bad", ["-1", "abc"])
def test_api_report_rejects_invalid_netuid(bad):
    assert TestClient(app).get(f"/api/report/{bad}").status_code == 422


def test_share_page_shows_lane_scores_without_consensus_verdict(monkeypatch):
    async def fake_report(netuid):
        return {
            "status": "success",
            "netuid": netuid,
            "name": "Alpha",
            "markdown": "# Alpha (SN5)\n\n- Price: 1.2",
            "sections": {"judges": _judges(), "market_drivers": {}},
        }, None

    async def fake_explain(_netuid):
        return None, None

    monkeypatch.setattr(share_routes, "_timed_subnet_report", fake_report)
    monkeypatch.setattr(share_routes, "_timed_explain_subnet", fake_explain)
    resp = TestClient(app).get("/subnet/5")
    assert resp.status_code == 200
    for lane, score in SCORES.items():
        assert lane.title() in resp.text
        assert str(score) in resp.text
    assert "Consensus:" not in resp.text
