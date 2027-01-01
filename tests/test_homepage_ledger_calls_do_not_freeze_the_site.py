"""The homepage asks for these routes on every visit, so none of them may read the ledger on the event loop."""

import asyncio
import threading

import httpx
import pytest
from fastapi import FastAPI

from internal.analytics import routes as analytics
from internal.calibration import routes as calibration
from internal.council import formula_evolution, formula_lineage, resolver
from internal.dev_radar import routes as dev_radar
from internal.learning import predictions_store
from internal.learning import routes as learning

CALLS = {
    "/api/predictions/resolved?limit=200": (learning.learning_router, resolver, "get_resolved_predictions"),
    "/api/formula-lineage": (learning.learning_router, formula_lineage, "build_all_lineage"),
    "/api/formula-lineage/quant": (learning.learning_router, formula_lineage, "build_lane_lineage"),
    "/api/formula-lineage/dark_horse/evolution": (learning.learning_router, formula_evolution, "build_evolution_trail"),
    "/api/calibration/status": (calibration.calibration_router, calibration, "get_calibration_status"),
    "/api/backtest?limit=120": (analytics.analytics_router, analytics, "run_backtest"),
    "/api/dev-radar?limit=12": (dev_radar.dev_radar_router, dev_radar, "build_dev_radar_payload"),
}


@pytest.mark.parametrize("url", CALLS)
def test_ten_visitors_share_one_build_while_other_pages_answer(monkeypatch, url):
    router, module, name = CALLS[url]
    health_answered, builds = threading.Event(), []

    def build(*_args, **_kwargs):
        builds.append(health_answered.wait(0 if builds else 2))
        return {"subnets": [], "resolved": []}

    monkeypatch.setattr(module, name, build)
    app = FastAPI()
    app.include_router(router)

    @app.get("/health")
    async def health():
        health_answered.set()

    async def visit():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
            *slow, _ = await asyncio.gather(*(client.get(url) for _ in range(10)), client.get("/health"))
            return slow

    assert [response.status_code for response in asyncio.run(visit())] == [200] * 10
    assert builds == [True]


def test_the_page_gets_only_the_newest_results_it_asks_for(monkeypatch):
    monkeypatch.setattr(resolver, "get_resolved_predictions", lambda: {"resolved": [{"id": i} for i in range(500)], "stats": {}})
    app = FastAPI()
    app.include_router(learning.learning_router)

    async def ids(url):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
            return [row["id"] for row in (await client.get(url)).json()["resolved"]]

    assert asyncio.run(ids("/api/predictions/resolved?limit=200")) == list(range(300, 500))
    assert len(asyncio.run(ids("/api/predictions/resolved"))) == 500


def test_the_lineage_page_reads_the_ledger_once(monkeypatch):
    rows = [{"expert": "quant", "correct": True, "outcome": "hit"}, {"expert": "hype", "correct": False, "outcome": "miss"}]
    reads = []
    monkeypatch.setattr(predictions_store, "load_predictions", lambda *_a, **_k: reads.append(1) or {"resolved": rows})

    loops = {lane["id"]: lane["learning_loop"] for lane in formula_lineage.build_all_lineage()["lanes"]}

    assert reads == [1]
    assert (loops["quant"]["graded_n"], loops["quant"]["accuracy"], loops["hype"]["accuracy"]) == (1, 1.0, 0.0)


def test_one_visitor_who_leaves_does_not_cancel_the_build_for_the_others():
    from internal.request_executor import shared_ledger_read

    go = threading.Event()

    async def run():
        leaver = asyncio.create_task(shared_ledger_read("k", lambda: go.wait(5)))
        stayer = asyncio.create_task(shared_ledger_read("k", lambda: "second build"))
        await asyncio.sleep(0.05)
        leaver.cancel()
        await asyncio.sleep(0)
        go.set()
        return await stayer, await shared_ledger_read("k", lambda: "next build")

    assert asyncio.run(run()) == (True, "next build")
