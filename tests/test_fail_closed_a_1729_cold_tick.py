"""#1729: a cockpit.picks tick that times out must still show a valid published daily LONG,
and cold ticks must not stack hourly build threads."""

from __future__ import annotations

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from internal.cockpit import routes
from tests.fail_closed_testutil import install_daily_picks, published_row, stub_ok_council_publish_feed


@pytest.fixture
def valid_daily_long(tmp_path, monkeypatch):
    install_daily_picks(tmp_path, monkeypatch, [published_row()])
    stub_ok_council_publish_feed(monkeypatch)
    monkeypatch.setattr(routes, "_PICKS_BUILD_TIMEOUT", 0.05)


def _blocking_builder(release: threading.Event, counter: dict | None = None):
    def build():
        if counter is not None:
            with counter["lock"]:
                counter["now"] += 1
                counter["peak"] = max(counter["peak"], counter["now"])
        try:
            release.wait(5)
            return {"type": "cockpit.picks", "status": "late"}
        finally:
            if counter is not None:
                with counter["lock"]:
                    counter["now"] -= 1

    return build


def test_cold_timeout_keeps_valid_daily_long(valid_daily_long, monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(routes, "build_picks_snapshot", _blocking_builder(release))

    async def run():
        try:
            return await routes._build_picks_payload()
        finally:
            release.set()

    payload = asyncio.run(run())
    assert payload["status"] == "timeout"
    assert payload["hour"]["picks"] == []
    assert payload["day"]["action"] == "LONG"
    assert payload["day"]["published"] is True


def test_day_long_survives_a_saturated_default_executor(valid_daily_long, monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(routes, "build_picks_snapshot", _blocking_builder(release))

    async def run():
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=6))
        blockers = [loop.run_in_executor(None, release.wait, 5) for _ in range(6)]
        try:
            return await routes._build_picks_payload()
        finally:
            release.set()
            await asyncio.gather(*blockers)

    payload = asyncio.run(run())
    assert payload["status"] == "timeout"
    assert payload["hour"]["picks"] == []
    assert payload["day"]["action"] == "LONG"
    assert payload["day"]["published"] is True


def test_cold_ticks_do_not_stack_build_threads(valid_daily_long, monkeypatch):
    release = threading.Event()
    counter = {"lock": threading.Lock(), "now": 0, "peak": 0}
    monkeypatch.setattr(routes, "build_picks_snapshot", _blocking_builder(release, counter))

    async def run():
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=16))
        try:
            return await asyncio.gather(*(routes._build_picks_payload() for _ in range(8)))
        finally:
            release.set()

    payloads = asyncio.run(run())
    assert counter["peak"] <= 1
    for payload in payloads:
        assert payload["status"] == "timeout"
        assert payload["hour"]["picks"] == []
        assert payload["day"]["action"] == "LONG"
        assert payload["day"]["published"] is True


def _fast_hour_payload():
    return {
        "type": "cockpit.picks",
        "status": "success",
        "hour": {"picks": [{"subnet": {"netuid": 7}}], "meta": {}},
        "day": {"action": "HOLD", "published": False},
    }


def test_overlapping_cold_calls_both_get_hour_picks(valid_daily_long, monkeypatch):
    monkeypatch.setattr(routes, "_PICKS_BUILD_TIMEOUT", 2.0)

    def fast_build():
        time.sleep(0.2)
        return _fast_hour_payload()

    monkeypatch.setattr(routes, "build_picks_snapshot", fast_build)

    async def run():
        first = asyncio.ensure_future(routes._build_picks_payload())
        await asyncio.sleep(0.05)
        second = asyncio.ensure_future(routes._build_picks_payload())
        return await asyncio.gather(first, second)

    for payload in asyncio.run(run()):
        assert payload["status"] != "timeout"
        assert payload["hour"]["picks"]


def _gated_builder(release: threading.Event, done: threading.Event, started: list):
    def build():
        started.append(1)
        try:
            release.wait(5)
            return _fast_hour_payload()
        finally:
            done.set()

    return build


def test_release_after_timed_out_build_lets_next_call_build(valid_daily_long, monkeypatch):
    release, done, started = threading.Event(), threading.Event(), []
    monkeypatch.setattr(routes, "build_picks_snapshot", _gated_builder(release, done, started))

    async def run():
        first = await routes._build_picks_payload()
        release.set()
        await asyncio.to_thread(done.wait, 5)
        return first, await routes._build_picks_payload()

    first, second = asyncio.run(run())
    assert first["status"] == "timeout"
    assert second["status"] != "timeout"
    assert second["hour"]["picks"]


def test_queued_build_cancelled_before_start_does_not_block_later_call(valid_daily_long, monkeypatch):
    release, done, started = threading.Event(), threading.Event(), []
    monkeypatch.setattr(routes, "build_picks_snapshot", _gated_builder(release, done, started))

    async def run():
        blocked, queued = await asyncio.gather(
            routes._build_picks_payload(), routes._build_picks_payload()
        )
        release.set()
        await asyncio.to_thread(done.wait, 5)
        return blocked, queued, await routes._build_picks_payload()

    blocked, queued, later = asyncio.run(run())
    assert blocked["status"] == "timeout"
    assert queued["status"] == "timeout"
    assert later["status"] != "timeout"
    assert later["hour"]["picks"]


@pytest.mark.parametrize("feed_source", ["registry", None])
def test_timeout_does_not_publish_a_gated_day_long(tmp_path, monkeypatch, feed_source):
    from internal.cockpit import picks_snapshot

    install_daily_picks(tmp_path, monkeypatch, [published_row(feed_source=feed_source)])
    monkeypatch.setattr(routes, "_PICKS_BUILD_TIMEOUT", 0.05)
    monkeypatch.setitem(picks_snapshot._SNAPSHOT_CACHE, "payload", _fast_hour_payload())
    release = threading.Event()
    monkeypatch.setattr(routes, "build_picks_snapshot", _blocking_builder(release))

    async def run():
        try:
            return await routes._build_picks_payload()
        finally:
            release.set()

    payload = asyncio.run(run())
    assert payload["status"] == "timeout"
    assert payload["hour"]["picks"] == []
    assert payload["day"]["action"] == "HOLD"
    assert payload["day"]["published"] is False
