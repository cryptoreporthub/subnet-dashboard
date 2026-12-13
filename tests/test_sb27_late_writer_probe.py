"""SB-27: a shed daily-pick read must not leave a late SimiVision writer behind the test that caused it."""

from __future__ import annotations

import concurrent.futures
import threading
import time

import pytest
from fastapi.testclient import TestClient

from server import app


def test_shed_pick_read_leaves_no_late_writer_after_teardown(drain_simivision_refresh):
    import server as srv
    from internal.council.daily_pick_engine import _today_str

    assert drain_simivision_refresh(10), "an earlier test left a refresh running"
    real_cache = srv._SIMIVISION_CACHE
    real_cache_before = dict(real_cache)

    # The test's own setup and teardown, done inline so the assertions below run after the teardown.
    mp = pytest.MonkeyPatch()
    try:
        mp.setattr(srv, "_SIMIVISION_CACHE", {"at": 0.0, "payload": None})
        mp.setattr(srv, "_SIMIVISION_BG_REFRESHING", False)
        mp.setattr(srv, "_DAILY_PICK_FLIGHT", None)
        mp.setattr(srv, "_DAILY_PICK_STASH", {})
        mp.setattr(srv, "PICK_READ_TIMEOUT", 0.05)
        mp.setattr(
            "internal.council.daily_pick_engine._load",
            lambda _path=None: [{"date": _today_str(), "action": "HOLD", "pick": None}],
        )

        def _slow_names(payload):
            time.sleep(0.5)
            srv._kick_simivision_background_refresh()
            return payload

        mp.setattr("internal.subnet_names.refresh_daily_pick_names", _slow_names)
        mp.setattr(srv, "_simivision_build_inner", lambda: {"data": {"top": [], "marker": "late"}})

        started = time.monotonic()
        resp = TestClient(app).get("/api/daily-pick")
        elapsed = time.monotonic() - started

        # The reader gets today's stored pick right away instead of waiting on the slow hydrate.
        assert resp.status_code == 200
        assert resp.json()["date"] == _today_str()
        assert elapsed < 0.4

        flight = srv._DAILY_PICK_FLIGHT
        assert flight is not None, "the read must have started a hydrate flight"
        concurrent.futures.wait([flight], timeout=5.0)
        assert drain_simivision_refresh(5), "the late refresh never finished"
        # The late writer ran, and it wrote only into the test's private cache.
        assert srv._SIMIVISION_CACHE["payload"] == {"data": {"top": [], "marker": "late"}}
    finally:
        mp.undo()

    assert [t.name for t in threading.enumerate() if t.name == "simivision-cache-refresh"] == []
    assert srv._SIMIVISION_CACHE is real_cache
    assert srv._SIMIVISION_CACHE == real_cache_before
