"""SB-27: a shed daily-pick read must not leave a late SimiVision writer behind the test that caused it.

The probe uses the real teardown fixtures from conftest. ``_probe_after_teardown`` is requested first, so it
tears down last and sees the state the real fixtures leave behind.
"""

from __future__ import annotations

import threading
import time

import pytest
from fastapi.testclient import TestClient

from server import app


@pytest.fixture
def _probe_after_teardown(drain_simivision_refresh):
    import server as srv

    assert drain_simivision_refresh(10), "an earlier test left a refresh running"
    real_cache = srv._SIMIVISION_CACHE
    real_cache_before = dict(real_cache)
    seen = {}
    yield seen
    # Runs after _reset_daily_pick_flight and _private_simivision_cache have torn down, so the real
    # cache is back in place.
    assert seen["flight"].done(), "teardown left the hydrate flight running"
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and any(t.name == "simivision-cache-refresh" for t in threading.enumerate()):
        time.sleep(0.02)
    assert [t.name for t in threading.enumerate() if t.name == "simivision-cache-refresh"] == []
    assert srv._SIMIVISION_CACHE is real_cache, "the real SimiVision cache was not reinstalled"
    assert real_cache == real_cache_before, "a late writer reached the real SimiVision cache"


def test_shed_pick_read_leaves_no_late_writer_after_teardown(
    _probe_after_teardown, _private_simivision_cache, _reset_daily_pick_flight, monkeypatch
):
    import server as srv
    from internal.council.daily_pick_engine import _today_str

    monkeypatch.setattr(srv, "PICK_READ_TIMEOUT", 0.05)
    monkeypatch.setattr(
        "internal.council.daily_pick_engine._load",
        lambda _path=None: [{"date": _today_str(), "action": "HOLD", "pick": None}],
    )

    def _slow_names(payload):
        time.sleep(0.5)
        srv._kick_simivision_background_refresh()
        return payload

    monkeypatch.setattr("internal.subnet_names.refresh_daily_pick_names", _slow_names)
    monkeypatch.setattr(srv, "_simivision_build_inner", lambda: {"data": {"top": [], "marker": "late"}})

    started = time.monotonic()
    resp = TestClient(app).get("/api/daily-pick")
    elapsed = time.monotonic() - started

    # The reader gets today's stored pick right away instead of waiting on the slow hydrate.
    assert resp.status_code == 200
    assert resp.json()["date"] == _today_str()
    assert elapsed < 0.4

    assert srv._DAILY_PICK_FLIGHT is not None, "the read must have started a hydrate flight"
    # Hand the flight to the probe and return while it is still sleeping, so only teardown can drain it.
    _probe_after_teardown["flight"] = srv._DAILY_PICK_FLIGHT
