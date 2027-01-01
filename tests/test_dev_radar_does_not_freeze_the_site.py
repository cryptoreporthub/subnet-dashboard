"""One visit to the homepage asks for /api/dev-radar, so it may neither reread the ledger per subnet nor hold the loop."""

import asyncio
import threading
from datetime import datetime, timezone

import httpx
from fastapi import FastAPI

from internal.dev_radar import routes, service
from internal.learning import predictions_db, predictions_store

SUBNETS = [{"netuid": netuid, "name": f"SN{netuid}"} for netuid in range(1, 41)]


def test_every_ledger_row_is_read_once_at_most(tmp_path, monkeypatch):
    path = str(tmp_path / "predictions.json")
    now = datetime.now(timezone.utc).isoformat()
    graded = [
        {"id": f"p{i}", "netuid": 1 + i % 40, "created_at": now, "resolve_at": now, "horizon_type": "hour",
         "direction": "up", "outcome": "hit", "correct": True, "actual_pct": 1.5, "status": "resolved"}
        for i in range(200)
    ]
    predictions_store.save_predictions({"predictions": [], "resolved": graded, "stats": {}}, path=path)
    monkeypatch.setattr(predictions_store, "_resolved_predictions_path", lambda _path=None: path)
    read, rows_in = [], predictions_db.rows_in
    monkeypatch.setattr(predictions_db, "rows_in", lambda *args: (read.append(row) or row for row in rows_in(*args)))

    rows = service.build_dev_radar_rows(SUBNETS)

    assert {row["graded_snippet"] for row in rows} == {"Last call on this SN · Hit · +1.5% vs 1h · 5✓ / 0✗ (n=5)"}
    assert len(read) == len(graded)


def test_other_pages_answer_while_it_builds(monkeypatch):
    answered = threading.Event()
    monkeypatch.setattr(routes, "build_dev_radar_payload", lambda limit=None: {"others_answered": answered.wait(5)})
    app = FastAPI()
    app.include_router(routes.dev_radar_router)

    @app.get("/health")
    async def health():
        answered.set()

    async def visit():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
            slow, _ = await asyncio.gather(client.get("/api/dev-radar"), client.get("/health"))
            return slow.json()

    assert asyncio.run(visit()) == {"others_answered": True}
