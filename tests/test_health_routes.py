"""HTTP tests for health liveness probes (slice 14b + #1072 hardening)."""

from __future__ import annotations

import json
import threading
import time
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from internal.health import routes as health_routes
from server import app


@pytest.fixture(autouse=True)
def _reset_ledger_health_cache():
    # Taking the lock waits out a scan a previous test left running.
    with health_routes._ledger_health_lock:
        health_routes._ledger_health_cache = (0.0, None, None)
    yield
    with health_routes._ledger_health_lock:
        health_routes._ledger_health_cache = (0.0, None, None)


def test_api_health_returns_ok_json():
    with TestClient(app) as client:
        response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_ops_live_timeout_returns_honest_degraded(monkeypatch):
    monkeypatch.setattr(health_routes, "OPS_LIVE_HANDLER_TIMEOUT", 0.05)

    def _slow():
        time.sleep(0.2)
        return {"status": "ok", "live": True}

    with patch.object(health_routes, "build_ops_live_report_sync", side_effect=_slow):
        body = TestClient(app).get("/api/ops/live").json()
    assert body["status"] == "degraded"
    assert body["live"] is False
    assert body.get("error") == "timeout"
    assert body["worker_mode"] == "unknown"


def test_health_non_blocking_during_slow_ops_live(monkeypatch):
    """Sync liveness work must not wedge the event loop (uptime curl -m 20 → HTTP 000)."""
    monkeypatch.setattr(health_routes, "OPS_LIVE_HANDLER_TIMEOUT", 2.0)
    release = threading.Event()

    def _slow():
        release.wait(timeout=2.0)
        return {"status": "ok", "live": True, "volume": {}, "worker_peer": {}}

    with patch.object(health_routes, "build_ops_live_report_sync", side_effect=_slow):
        with TestClient(app) as client:
            result = {}

            def _call_live():
                result["resp"] = client.get("/api/ops/live")

            t = threading.Thread(target=_call_live, daemon=True)
            t.start()
            time.sleep(0.2)

            t0 = time.monotonic()
            health = client.get("/health")
            api_health = client.get("/api/health")
            elapsed = time.monotonic() - t0

            release.set()
            t.join(timeout=3.0)

    assert health.status_code == 200
    assert health.text.strip() == "OK"
    assert api_health.status_code == 200
    assert api_health.json() == {"status": "ok"}
    assert elapsed < 1.0
    assert result["resp"].status_code == 200


def test_ops_ledger_health_timeout(monkeypatch, tmp_path):
    monkeypatch.setattr(health_routes, "OPS_LIVE_HANDLER_TIMEOUT", 0.05)
    db = str(tmp_path / "council.db")

    def _slow(_db: str):
        time.sleep(0.2)
        return {"path": _db, "ok": True, "quick_check": "ok"}

    with patch.object(health_routes, "_ledger_health_snapshot_sync", side_effect=_slow):
        with patch("internal.council_ledger.paths.council_db_path", return_value=db):
            with patch("pathlib.Path.is_file", return_value=True):
                body = TestClient(app).get("/api/ops/ledger-health").json()
    assert body["ok"] is False
    assert body.get("reason") == "timeout"
    assert "path" not in body


def test_health_non_blocking_during_slow_ledger_health(monkeypatch, tmp_path):
    """ledger-health sync work must not wedge the event loop like ops/live."""
    monkeypatch.setattr(health_routes, "OPS_LIVE_HANDLER_TIMEOUT", 2.0)
    release = threading.Event()
    db = str(tmp_path / "council.db")

    entered = threading.Event()

    def _slow(_db: str):
        entered.set()
        release.wait(timeout=2.0)
        return {"path": _db, "ok": True, "quick_check": "ok"}

    with patch.object(health_routes, "_ledger_health_snapshot_sync", side_effect=_slow):
        with patch("internal.council_ledger.paths.council_db_path", return_value=db):
            with patch("pathlib.Path.is_file", return_value=True):
                with TestClient(app) as client:
                    result = {}

                    def _call_ledger():
                        result["resp"] = client.get("/api/ops/ledger-health")

                    t = threading.Thread(target=_call_ledger, daemon=True)
                    t.start()
                    time.sleep(0.2)

                    t0 = time.monotonic()
                    health = client.get("/health")
                    elapsed = time.monotonic() - t0

                    release.set()
                    t.join(timeout=3.0)

    assert entered.is_set()
    assert health.status_code == 200
    assert elapsed < 1.0
    assert result["resp"].status_code == 200


def test_ledger_health_snapshot_sync_hides_sqlite_error(tmp_path):
    db = tmp_path / "corrupt.db"
    db.write_bytes(b"not a sqlite database")
    body = health_routes._ledger_health_snapshot_sync(str(db))
    assert body["ok"] is False
    assert body["reason"] == "ledger_unreadable"
    assert "path" not in body
    blob = json.dumps(body)
    assert str(db) not in blob
    assert "file is not a database" not in blob.lower()


def test_ledger_health_omits_path(tmp_path):
    missing = str(tmp_path / "no-such-council.db")
    with patch("internal.council_ledger.paths.council_db_path", return_value=missing):
        body = TestClient(app).get("/api/ops/ledger-health").json()
    assert body["ok"] is False
    assert body.get("reason") == "missing_db"
    assert "path" not in body


def test_ledger_health_response_omits_attempt_error_text(tmp_path, monkeypatch):
    import internal.owner_guard as og
    from internal.council_ledger.store import CouncilLedgerWriter

    monkeypatch.setenv("OWNER_GUARD_SKIP", "1")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    og.reset_owner_guard_for_tests()
    ok, _ = og.try_acquire_write_owner_lock()
    assert ok
    db = str(tmp_path / "council.db")
    writer = CouncilLedgerWriter(db)
    writer.record_attempt_started(attempt_id="att-err", pick_date_utc="2027-01-09")
    writer.finalize_attempt("att-err", outcome="error", error="SECRET_ERR_TEXT_12345")
    writer.close()
    og.reset_owner_guard_for_tests()

    with patch("internal.council_ledger.paths.council_db_path", return_value=db):
        response = TestClient(app).get("/api/ops/ledger-health")

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["last_attempt"]["attempt_id"] == "att-err"
    assert body["last_attempt"]["outcome"] == "error"
    assert "SECRET_ERR_TEXT_12345" not in response.text
    internal = health_routes._ledger_health_snapshot_sync(db)
    assert internal["last_attempt"]["error"] == "SECRET_ERR_TEXT_12345"


def test_ledger_health_unreadable_reports_reason(tmp_path):
    db = tmp_path / "corrupt.db"
    db.write_bytes(b"not a sqlite database")
    with patch("internal.council_ledger.paths.council_db_path", return_value=str(db)):
        body = TestClient(app).get("/api/ops/ledger-health").json()
    assert body["ok"] is False
    assert body["reason"] == "ledger_unreadable"
    assert "error" not in body


def test_ledger_health_quick_check_runs_once_within_ttl(tmp_path):
    db = str(tmp_path / "council.db")
    calls = []

    def _fake(_db: str):
        calls.append(_db)
        return {"ok": True, "quick_check": "ok"}

    with patch.object(health_routes, "_ledger_health_snapshot_sync", side_effect=_fake):
        with patch("internal.council_ledger.paths.council_db_path", return_value=db):
            with patch("pathlib.Path.is_file", return_value=True):
                client = TestClient(app)
                assert client.get("/api/ops/ledger-health").json()["ok"] is True
                assert client.get("/api/ops/ledger-health").json()["ok"] is True
    assert len(calls) == 1


def test_ledger_health_second_caller_does_not_wait_on_running_scan(tmp_path):
    db = str(tmp_path / "council.db")
    started = threading.Event()
    release = threading.Event()
    calls = []

    def _slow(_db: str):
        calls.append(_db)
        started.set()
        release.wait(timeout=5.0)
        return {"ok": True, "quick_check": "ok"}

    with patch.object(health_routes, "_ledger_health_snapshot_sync", side_effect=_slow):
        with patch("internal.council_ledger.paths.council_db_path", return_value=db):
            with patch("pathlib.Path.is_file", return_value=True):
                client = TestClient(app)
                result = {}
                t = threading.Thread(
                    target=lambda: result.update(first=client.get("/api/ops/ledger-health")),
                    daemon=True,
                )
                t.start()
                assert started.wait(timeout=2.0)
                t0 = time.monotonic()
                second = client.get("/api/ops/ledger-health").json()
                elapsed = time.monotonic() - t0
                release.set()
                t.join(timeout=5.0)
    assert elapsed < 1.0
    assert second == {"ok": False, "reason": "busy"}
    assert len(calls) == 1


def test_ledger_health_expired_value_is_not_served_while_scan_hangs(tmp_path, monkeypatch):
    db = str(tmp_path / "council.db")
    now = {"t": 1000.0}
    monkeypatch.setattr(health_routes.time, "monotonic", lambda: now["t"])
    health_routes._ledger_health_cache = (1000.0, db, {"ok": True, "quick_check": "ok"})
    now["t"] = 1000.0 + health_routes._LEDGER_HEALTH_STALE_S + 1
    assert health_routes._ledger_health_lock.acquire(blocking=False)
    try:
        body = health_routes._ledger_health_snapshot_cached(db)
    finally:
        health_routes._ledger_health_lock.release()
    assert body == {"ok": False, "reason": "busy"}
