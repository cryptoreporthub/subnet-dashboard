"""Issue #1665 — downstream summarizers must not leak exception text into cockpit sections."""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from server import app

_SECRET = "secret-path"

_ROTATION_STUB = {
    "tokens": [{"symbol": "TAO", "name": "TAO", "price_change_24h": 0.0}],
    "status": "ok",
    "updated_at": "2026-12-01T00:00:00Z",
}


def _clear_sections_cache() -> None:
    from internal.cockpit import routes as cockpit_routes

    cockpit_routes._SECTIONS_CACHE["payload"] = None
    cockpit_routes._SECTIONS_CACHE["at"] = 0.0


@pytest.fixture(autouse=True)
def _cockpit_sections_test_isolation():
    _clear_sections_cache()
    with patch(
        "internal.council.rotation_tokens.build_rotation_tokens_response",
        return_value=_ROTATION_STUB,
    ):
        yield
    _clear_sections_cache()


def _sections_via_http() -> dict:
    _clear_sections_cache()
    client = TestClient(app)
    resp = client.get("/api/cockpit/sections")
    assert resp.status_code == 200
    return resp.json()


def _section_by_id(payload: dict, section_id: str) -> dict:
    for row in payload.get("sections") or []:
        if row.get("id") == section_id:
            return row
    raise AssertionError(f"missing section {section_id}")


def test_council_picks_leak_secret_not_in_cockpit_sections():
    with patch(
        "internal.council.daily_pick_engine._load",
        side_effect=RuntimeError(_SECRET),
    ):
        payload = _sections_via_http()
    body = json.dumps(payload)
    assert _SECRET not in body
    section = _section_by_id(payload, "council_picks")
    assert section["status"] == "unavailable"
    assert _SECRET not in section.get("summary", "")


def test_pump_tracker_leak_secret_not_in_cockpit_sections():
    from internal.pump_tracker.adapter import PumpEngineUnavailable

    with patch(
        "internal.pump_tracker.adapter.get_ladder_snapshot",
        side_effect=PumpEngineUnavailable(_SECRET),
    ):
        payload = _sections_via_http()
    body = json.dumps(payload)
    assert _SECRET not in body
    section = _section_by_id(payload, "pump_tracker")
    assert section["status"] == "unavailable"
    assert _SECRET not in section.get("summary", "")


def test_message_intel_leak_secret_not_in_cockpit_sections(tmp_path, monkeypatch):
    from message_intel.models import Database

    from internal.message_intel.store import get_db, live_stats, reset_db_cache

    db_path = tmp_path / "mi.db"
    monkeypatch.setenv("MESSAGE_INTEL_DB", str(db_path))
    try:
        reset_db_cache()
        get_db()  # warm lru cache before patching _connection (init needs a real connection)
        with patch.object(
            Database,
            "_connection",
            side_effect=RuntimeError(_SECRET),
        ):
            stats = live_stats()
            assert stats.get("ok") is False
            assert stats.get("error") == "unavailable"
            assert _SECRET not in str(stats)

            payload = _sections_via_http()
        body = json.dumps(payload)
        assert _SECRET not in body
        section = _section_by_id(payload, "message_intel")
        assert section["status"] == "unavailable"
        assert _SECRET not in section.get("summary", "")
    finally:
        reset_db_cache()