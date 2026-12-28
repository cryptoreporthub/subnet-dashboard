"""The worker owns the pump scan. The web process shares its files and must never start one."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

import server
from internal import background_boot
from internal.pump import scheduler


@pytest.fixture
def scheduled(monkeypatch):
    jobs = []
    monkeypatch.setattr(scheduler, "_scheduler", None)
    monkeypatch.setattr(scheduler, "schedule_in_seconds", lambda job_id, *_a: jobs.append(job_id))
    return jobs


@pytest.fixture
def web(monkeypatch, tmp_path, scheduled):
    monkeypatch.setenv("RUN_MODE", "web")
    monkeypatch.setenv("BACKGROUND_ON_WEB", "off")
    ladder = tmp_path / "pump_ladder.json"
    monkeypatch.setenv("PUMP_LADDER_STATE_PATH", str(ladder))
    monkeypatch.setattr("internal.pump.constants.STATE_PATH", str(ladder))
    monkeypatch.setattr("internal.pump.pattern_ledger.STATE_PATH", str(tmp_path / "patterns.json"))
    monkeypatch.setattr("internal.analytics.trail_cursor.CURSOR_PATH", str(tmp_path / "cursor.json"))
    ladder.write_text(
        json.dumps(
            {
                "version": "1.0",
                "subnets": {"7": {"netuid": 7, "name": "SN7", "phase": "STIRRING", "composite_score": 0.31}},
                "meta": {"scheduler_last_run_at": "2026-12-28T20:00:00Z"},
            }
        ),
        encoding="utf-8",
    )
    return TestClient(server.app)


def test_reading_the_ladder_returns_saved_data_and_starts_nothing(web, scheduled):
    body = web.get("/api/pump-ladder/state").json()
    assert [row["netuid"] for row in body["subnets"]] == [7]
    assert body["scheduler"]["running"] is False
    assert body["scheduler"]["last_run_at"] == "2026-12-28T20:00:00Z"
    assert scheduled == []


def test_reading_pump_analytics_starts_nothing(web, scheduled):
    resp = web.get("/api/pump-analytics")
    assert resp.status_code == 200
    assert resp.json()["status"] == "success"
    assert scheduled == []


def test_manual_scan_runs_only_in_the_worker(web, scheduled, monkeypatch):
    scans = []
    monkeypatch.setattr("internal.pump.routes.scan_all_subnets", lambda: scans.append(1) or {"ok": True})
    assert web.post("/api/pump-ladder/scan").status_code == 503
    assert scans == []
    monkeypatch.setenv("RUN_MODE", "worker")
    assert web.post("/api/pump-ladder/scan").status_code == 200
    assert scans == [1]
    assert scheduled == []


def test_worker_boot_still_starts_the_scan_loop(scheduled, monkeypatch):
    monkeypatch.setenv("RUN_MODE", "worker")
    monkeypatch.setenv("INLINE_WORKER", "0")
    monkeypatch.setenv("PUMP_LADDER_BOOT_IMMEDIATE", "off")
    monkeypatch.setattr(background_boot, "defer_boot", lambda _name, start, delay=0: start())
    background_boot._start_pump_ladder()
    assert scheduled == [scheduler.JOB_ID]
