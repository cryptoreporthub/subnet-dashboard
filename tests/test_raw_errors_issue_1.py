"""Issue 1/3 regression tests: daily-pick leak, store get_db, cockpit single reads, safety net."""

from __future__ import annotations

from concurrent.futures import Future
from unittest.mock import patch

from fastapi.testclient import TestClient

from server import app

_SECRET = "CANARY_SECRET_/etc/shadow"


def test_daily_pick_hides_exception_text_and_preserves_error_shape():
    client = TestClient(app)
    failed_future: Future = Future()
    failed_future.set_exception(RuntimeError(_SECRET))
    with patch(
        "server._coalesce_daily_pick_flight",
        return_value=(failed_future, {}),
    ):
        resp = client.get("/api/daily-pick")
    assert resp.status_code == 200
    data = resp.json()
    assert _SECRET not in resp.text
    assert _SECRET not in str(resp.headers)
    assert data["status"] == "error"
    assert data["action"] == "HOLD"
    assert data["pick"] is None
    assert data["reason"] == "Today's pick is temporarily unavailable."
    for key in ("status", "date", "action", "reason", "pick"):
        assert key in data


def test_message_intel_store_get_db_failure_degrades_summary_and_status():
    client = TestClient(app)
    with patch(
        "internal.message_intel.store.get_db",
        side_effect=RuntimeError(_SECRET),
    ):
        summary_resp = client.get("/api/message-intel/summary")
        status_resp = client.get("/api/message-intel/status")

    assert summary_resp.status_code == 200
    assert _SECRET not in summary_resp.text
    assert _SECRET not in str(summary_resp.headers)
    summary_body = summary_resp.json()
    assert set(summary_body.keys()) == {"status", "summary"}
    assert summary_body["status"] == "success"
    assert "temporarily unavailable" in summary_body["summary"]["text"]

    assert status_resp.status_code == 200
    assert _SECRET not in status_resp.text
    assert _SECRET not in str(status_resp.headers)
    status_body = status_resp.json()
    assert status_body["store"]["ok"] is False
    assert status_body["store"]["error"] == "unavailable"


def test_cockpit_sections_call_live_stats_once_each():
    from internal.cockpit.sections import _build_message_intel, _build_pump_tracker

    pump_calls = 0
    mi_calls = 0

    def _fake_pump_stats():
        nonlocal pump_calls
        pump_calls += 1
        return {"ok": False, "error": "unavailable", "total_subnets": 0}

    def _fake_mi_stats():
        nonlocal mi_calls
        mi_calls += 1
        return {"ok": False, "error": "unavailable", "total_messages": 0}

    with patch("internal.pump_tracker.adapter.live_stats", side_effect=_fake_pump_stats):
        with patch("internal.pump_tracker.summary.live_stats", side_effect=_fake_pump_stats):
            pump_section = _build_pump_tracker()
    assert pump_calls == 1
    assert pump_section["status"] == "unavailable"

    with patch("internal.message_intel.store.live_stats", side_effect=_fake_mi_stats):
        with patch("internal.message_intel.summary.live_stats", side_effect=_fake_mi_stats):
            mi_section = _build_message_intel()
    assert mi_calls == 1
    assert mi_section["status"] == "unavailable"


def test_app_debug_is_false():
    assert app.debug is False


def test_unhandled_exception_safety_net_returns_fixed_json_500():
    route_path = "/__test_unhandled_safety_net_issue_1"

    def _boom():
        raise RuntimeError(_SECRET)

    app.add_api_route(route_path, _boom, methods=["GET"])
    try:
        client = TestClient(app, raise_server_exceptions=False)
        resp = client.get(route_path)
        assert resp.status_code == 500
        assert resp.json() == {"status": "error", "error": "internal_error"}
        assert _SECRET not in resp.text
        assert "Traceback" not in resp.text
        assert _SECRET not in str(resp.headers)
    finally:
        app.router.routes[:] = [
            r for r in app.router.routes if getattr(r, "path", None) != route_path
        ]


def test_unhandled_exception_runs_once_and_logs_in_one_place(caplog):
    import logging

    import pytest

    route_path = "/__test_unhandled_once_issue_1"
    calls = {"n": 0}

    def _boom():
        calls["n"] += 1
        raise RuntimeError(_SECRET)

    app.add_api_route(route_path, _boom, methods=["GET"])
    try:
        client = TestClient(app, raise_server_exceptions=False)
        with caplog.at_level(logging.ERROR):
            resp = client.get(route_path)
        assert resp.status_code == 500
        assert resp.json() == {"status": "error", "error": "internal_error"}
        assert resp.headers.get("cache-control") == "no-store"
        assert calls["n"] == 1
        # The handler must not log: the exception is re-raised to the server,
        # which writes the single traceback.
        assert [r for r in caplog.records if r.name == "server"] == []

        calls["n"] = 0
        strict = TestClient(app, raise_server_exceptions=True)
        with pytest.raises(RuntimeError):
            strict.get(route_path)
        assert calls["n"] == 1
    finally:
        app.router.routes[:] = [
            r for r in app.router.routes if getattr(r, "path", None) != route_path
        ]

