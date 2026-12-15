"""SB-27: a shed daily-pick read must not leave a late SimiVision writer behind the test that caused it.

The pick read is held open by an Event the probe owns, so the hydrate flight outlives the request
no matter how fast the machine is. Only the teardown drain in conftest ``_reset_daily_pick_flight``
can let that flight finish while the real teardown fixtures run. The drain waits with
``Future.result``, so the probe's Future releases the Event when something waits on it, and never
otherwise. ``_late_writer_probe`` is requested first, so it tears down last and sees what the real
fixtures leave behind.
"""

from __future__ import annotations

import concurrent.futures
import threading
import time

import pytest
from fastapi.testclient import TestClient

from server import app

REFRESH_THREAD = "simivision-cache-refresh"


def _refresh_threads() -> list[str]:
    return [t.name for t in threading.enumerate() if t.name == REFRESH_THREAD]


def _wait_refresh_idle(srv, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and (srv._SIMIVISION_BG_REFRESHING or _refresh_threads()):
        time.sleep(0.02)
    return not (srv._SIMIVISION_BG_REFRESHING or _refresh_threads())


@pytest.fixture
def _late_writer_probe():
    import server as srv
    from internal.council.daily_pick_engine import _today_str

    assert _wait_refresh_idle(srv, 10), "an earlier test left a refresh running"
    real_cache = srv._SIMIVISION_CACHE
    real_cache_before = dict(real_cache)
    release = threading.Event()

    class _ReleasedOnWait(concurrent.futures.Future):
        """Finishes only once something waits for it, which is what the teardown drain does."""

        def result(self, timeout=None):
            release.set()
            return super().result(timeout)

        def exception(self, timeout=None):
            release.set()
            return super().exception(timeout)

    class _ProbeExecutor:
        def submit(self, fn, *args):
            fut = _ReleasedOnWait()

            def _run():
                try:
                    fut.set_result(fn(*args))
                except BaseException as exc:
                    fut.set_exception(exc)

            threading.Thread(target=_run, name="probe-pick-read", daemon=True).start()
            return fut

    def _blocked_names(payload):
        # 30s only bounds a broken run. The probe or the drain releases this long before.
        release.wait(30)
        srv._kick_simivision_background_refresh()
        return payload

    state = {}
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(srv, "PICK_READ_TIMEOUT", 0.05)
        mp.setattr(srv, "_PICK_READ_EXECUTOR", _ProbeExecutor())
        mp.setattr(
            "internal.council.daily_pick_engine._load",
            lambda _path=None: [{"date": _today_str(), "action": "HOLD", "pick": None}],
        )
        mp.setattr("internal.subnet_names.refresh_daily_pick_names", _blocked_names)
        mp.setattr(srv, "_simivision_build_inner", lambda: {"data": {"top": [], "marker": "late"}})

        yield state

        # The real teardown fixtures have run. Record what they left, then clean up so a failure
        # here cannot leak a blocked worker or a stub payload into later tests.
        flight = state.get("flight") or srv._DAILY_PICK_FLIGHT
        if flight is None:
            return
        flight_done = flight.done()
        threads_at_teardown = _refresh_threads()
        cache_is_real = srv._SIMIVISION_CACHE is real_cache
        release.set()
        try:
            flight.result(timeout=10)
        except Exception:
            pass
        idle = _wait_refresh_idle(srv, 10)
        late_write = dict(real_cache) != real_cache_before
        real_cache.clear()
        real_cache.update(real_cache_before)

    assert flight_done, "teardown returned while the hydrate flight was still running"
    assert threads_at_teardown == [], "a refresh thread was alive after teardown"
    assert cache_is_real, "the real SimiVision cache was not reinstalled"
    assert idle, "the refresh thread outlived the test"
    assert not late_write, "a late writer reached the real SimiVision cache"


def _shed_pick_read(probe):
    import server as srv
    from internal.council.daily_pick_engine import _today_str

    resp = TestClient(app).get("/api/daily-pick")

    assert resp.status_code == 200
    assert resp.json()["date"] == _today_str()
    flight = srv._DAILY_PICK_FLIGHT
    assert flight is not None, "the read must have started a hydrate flight"
    assert not flight.done(), "the reader was served only after the hydrate finished, so nothing was shed"
    probe["flight"] = flight


def test_shed_pick_read_leaves_no_late_writer_after_teardown(
    _late_writer_probe, _private_simivision_cache, _reset_daily_pick_flight
):
    _shed_pick_read(_late_writer_probe)


def test_shed_pick_read_leaves_no_late_writer_when_flight_fixture_is_requested_first(
    _late_writer_probe, _reset_daily_pick_flight, _private_simivision_cache
):
    _shed_pick_read(_late_writer_probe)


def test_refresh_writes_the_cache_it_was_kicked_for(monkeypatch):
    """Requests no drain fixture, so it also runs on main, where it fails."""
    import server as srv

    assert _wait_refresh_idle(srv, 10), "an earlier test left a refresh running"
    release = threading.Event()
    marker = {"data": {"top": [], "marker": "kicked_for_a"}}

    def _build():
        release.wait(30)
        return marker

    cache_a = {"at": 0.0, "payload": None}
    cache_b = {"at": 0.0, "payload": None}
    monkeypatch.setattr(srv, "_simivision_build_inner", _build)
    monkeypatch.setattr(srv, "_SIMIVISION_CACHE", cache_a)

    before = set(threading.enumerate())
    try:
        srv._kick_simivision_background_refresh()
        started = [t for t in threading.enumerate() if t not in before and t.name == REFRESH_THREAD]
        assert len(started) == 1, "the kick must start exactly one refresh thread"
        monkeypatch.setattr(srv, "_SIMIVISION_CACHE", cache_b)
    finally:
        release.set()
    started[0].join(10)

    assert not started[0].is_alive(), "the refresh thread did not finish"
    assert cache_b == {"at": 0.0, "payload": None}, "the refresh wrote the cache installed when it finished"
    assert cache_a["payload"] == marker, "the refresh did not write the cache it was kicked for"
