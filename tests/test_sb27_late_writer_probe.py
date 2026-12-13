"""SB-27: a shed daily-pick read must not leave a late SimiVision writer behind the test that caused it."""

from __future__ import annotations

import concurrent.futures
import threading
import time

from fastapi.testclient import TestClient

from server import app
from tests.test_api_handler_timeouts import _private_simivision_cache, _reset_daily_pick_flight  # noqa: F401

_LATE = {}


def test_slow_pick_read_serves_stored_pick_without_waiting(monkeypatch):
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

    assert resp.status_code == 200
    assert resp.json()["date"] == _today_str()
    assert elapsed < 0.4
    _LATE["flight"] = srv._DAILY_PICK_FLIGHT


def test_shed_read_leaves_no_late_writer_behind():
    import server as srv

    flight = _LATE.get("flight")
    assert flight is not None, "the shedding test must run first"
    concurrent.futures.wait([flight], timeout=5.0)

    refreshers = [t.name for t in threading.enumerate() if t.name == "simivision-cache-refresh" and t.is_alive()]
    assert refreshers == []
    assert srv._SIMIVISION_CACHE == {"at": 0.0, "payload": None}
