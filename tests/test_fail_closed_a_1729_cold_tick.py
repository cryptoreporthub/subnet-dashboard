"""#1729: a cockpit.picks tick that times out must still show a valid published daily LONG."""

from __future__ import annotations

import asyncio
import threading

import pytest

from internal.cockpit import routes
from tests.fail_closed_testutil import install_daily_picks, published_row


@pytest.fixture
def valid_daily_long(tmp_path, monkeypatch):
    install_daily_picks(tmp_path, monkeypatch, [published_row()])
    monkeypatch.setattr(routes, "_PICKS_BUILD_TIMEOUT", 0.05)


def _blocking_builder(release: threading.Event):
    def build():
        release.wait(5)
        return {"type": "cockpit.picks", "status": "late"}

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
