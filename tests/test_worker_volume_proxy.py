"""Tests for split_v2 worker volume proxy."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import sys
import threading
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient


def test_has_local_volume_data_with_soul_map(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    from internal.data_volume import has_local_volume_data

    assert has_local_volume_data() is False
    (tmp_path / "soul_map.json").write_text("{}")
    assert has_local_volume_data() is True


def test_needs_worker_volume_proxy_split_v2_web(monkeypatch):
    monkeypatch.setenv("RUN_MODE", "web")
    monkeypatch.setenv("WORKER_SPLIT_V2", "on")
    monkeypatch.setenv("DATA_DIR", "/nonexistent")
    from internal.data_volume import needs_worker_volume_proxy

    assert needs_worker_volume_proxy() is True


def test_needs_worker_volume_proxy_split_v2_web_with_local_data(tmp_path, monkeypatch):
    monkeypatch.setenv("RUN_MODE", "web")
    monkeypatch.setenv("WORKER_SPLIT_V2", "on")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.delenv("DATA_DIR_IS_VOLUME", raising=False)
    (tmp_path / "soul_map.json").write_text("{}")
    from internal.data_volume import needs_worker_volume_proxy

    # Orphan JSON without a volume mount — still proxy to worker.
    assert needs_worker_volume_proxy() is True


def test_needs_worker_volume_proxy_false_when_volume_mounted(tmp_path, monkeypatch):
    monkeypatch.setenv("RUN_MODE", "web")
    monkeypatch.setenv("WORKER_SPLIT_V2", "on")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("DATA_DIR_IS_VOLUME", "1")
    (tmp_path / "soul_map.json").write_text("{}")
    from internal.data_volume import needs_worker_volume_proxy

    assert needs_worker_volume_proxy() is False


def test_should_proxy_learning_health(monkeypatch):
    monkeypatch.setenv("RUN_MODE", "web")
    monkeypatch.setenv("WORKER_SPLIT_V2", "on")
    monkeypatch.setenv("DATA_DIR", "/nonexistent")
    from internal.worker_proxy import should_proxy_path, should_proxy_write_path

    assert should_proxy_path("/api/learning/health") is True
    assert should_proxy_path("/api/learning/stats") is True
    assert should_proxy_path("/api/learning-metrics") is True
    assert should_proxy_path("/api/data-freshness") is True
    assert should_proxy_path("/api/dev-radar") is True
    assert should_proxy_path("/api/pump-alerts") is True
    assert should_proxy_path("/api/daily-pick") is True
    assert should_proxy_path("/api/pump-ladder/state") is True
    assert should_proxy_write_path("POST", "/api/pump-ladder/scan") is True
    assert should_proxy_write_path("POST", "/api/predictions/resolver/run") is True
    assert should_proxy_write_path("POST", "/api/predictions/resolver/run/") is True
    assert should_proxy_write_path("POST", "/api/learning/trigger") is True
    assert should_proxy_write_path("GET", "/api/pump-ladder/scan") is False
    assert should_proxy_path("/api/predictions") is True
    assert should_proxy_path("/api/predictions/resolved") is True
    assert should_proxy_path("/api/mindmap/trail") is True
    assert should_proxy_path("/api/mindmap/graph") is True
    assert should_proxy_path("/api/council/weights") is True
    assert should_proxy_path("/api/ops/ledger-health") is True
    assert should_proxy_path("/api/council") is False


def test_should_proxy_rejects_dot_segments(monkeypatch):
    monkeypatch.setenv("RUN_MODE", "web")
    monkeypatch.setenv("WORKER_SPLIT_V2", "on")
    monkeypatch.setenv("DATA_DIR", "/nonexistent")
    from internal.worker_proxy import should_proxy_path, should_proxy_write_path

    assert should_proxy_path("/api/pump-ladder/../metrics") is False
    assert should_proxy_path("/api/message-intel/foo/../bar") is False
    assert should_proxy_path("/api/pump-ladder/%2e%2e/metrics") is False
    assert should_proxy_path("/api/pump-ladder/..?") is False
    assert should_proxy_path("/api/pump-ladder/..#") is False
    assert should_proxy_path("/api/pump-ladder/..%3f") is False
    assert should_proxy_path("/api/pump-ladder/..%23") is False
    assert should_proxy_path("/api/pump-ladder/..\\metrics") is False
    assert should_proxy_write_path("POST", "/api/pump-ladder/scan#ignored") is False
    assert should_proxy_write_path("POST", "/api/pump-ladder/scan/../resolver/run") is False
    assert should_proxy_path("/api/pump-alerts") is True
    assert should_proxy_path("/api/daily-pick") is True


def test_learning_stats_proxy_middleware(monkeypatch):
    monkeypatch.setenv("RUN_MODE", "web")
    monkeypatch.setenv("WORKER_SPLIT_V2", "on")
    monkeypatch.setenv("DATA_DIR", "/nonexistent")

    from starlette.responses import JSONResponse

    async def _fake_proxy(_request):
        return JSONResponse(
            {
                "status": "success",
                "data": {"graded": 12, "accuracy": 0.5, "trust_banner": {"graded": 12}},
            }
        )

    with patch("internal.worker_proxy.proxy_get_to_worker", _fake_proxy):
        from server import app

        client = TestClient(app)
        r = client.get("/api/learning/stats")
    assert r.status_code == 200
    assert r.json()["data"]["graded"] == 12


def test_judge_scorecard_is_served_from_the_worker_on_split_web(monkeypatch):
    # The daily record lives on the worker's volume. A web process with no
    # volume must proxy the scorecard to the worker, not answer from its own
    # empty DATA_DIR.
    monkeypatch.setenv("RUN_MODE", "web")
    monkeypatch.setenv("WORKER_SPLIT_V2", "on")
    monkeypatch.setenv("DATA_DIR", "/nonexistent")
    from internal.worker_proxy import should_proxy_path

    assert should_proxy_path("/api/judge-scorecard") is True

    from starlette.responses import JSONResponse

    async def _fake_proxy(_request):
        return JSONResponse({"status": "success", "data": {"days_saved": 7}})

    with patch("internal.worker_proxy.proxy_get_to_worker", _fake_proxy):
        from server import app

        client = TestClient(app)
        r = client.get("/api/judge-scorecard")
    assert r.status_code == 200
    assert r.json()["data"]["days_saved"] == 7


def test_listener_status_proxies_to_worker(monkeypatch):
    monkeypatch.setenv("RUN_MODE", "web")
    monkeypatch.setenv("WORKER_SPLIT_V2", "on")
    monkeypatch.setenv("DATA_DIR", "/nonexistent")
    remote = {
        "listener": {
            "enabled": True,
            "live": True,
            "running": True,
            "reason": "running",
        }
    }
    with patch("internal.worker_proxy.fetch_worker_json_sync", return_value=remote):
        from internal.message_intel.listener_service import listener_status

        status = listener_status()
    assert status["live"] is True
    assert status["reason"] == "running"


def test_worker_internal_bases_ignores_flycast_secret_without_opt_in(monkeypatch):
    monkeypatch.setenv("FLY_APP_NAME", "subnet-dashboard")
    monkeypatch.setenv("WORKER_INTERNAL_URL", "http://subnet-dashboard.flycast:8080")
    monkeypatch.delenv("WORKER_INTERNAL_USE_FLYCAST", raising=False)
    from internal.worker_proxy import worker_internal_bases

    bases = worker_internal_bases()
    assert "http://subnet-dashboard.flycast:8080" not in bases
    assert "http://subnet-dashboard.flycast:8081" in bases
    assert "http://worker.process.subnet-dashboard.internal:8081" in bases
    # flycast :8081 preferred (GHA probe: OK with IPv6; process DNS refused).
    assert bases.index("http://subnet-dashboard.flycast:8081") < bases.index(
        "http://worker.process.subnet-dashboard.internal:8081"
    )


def test_worker_internal_bases_machine_ip_after_flycast(monkeypatch):
    monkeypatch.setenv("FLY_APP_NAME", "subnet-dashboard")
    monkeypatch.setenv(
        "WORKER_INTERNAL_URL",
        "http://[fdaa:80:e535:a7b:76d:4c6c:c6a8:2]:8081",
    )
    monkeypatch.delenv("WORKER_INTERNAL_USE_FLYCAST", raising=False)
    from internal.worker_proxy import worker_internal_bases

    bases = worker_internal_bases()
    process = "http://worker.process.subnet-dashboard.internal:8081"
    flycast = "http://subnet-dashboard.flycast:8081"
    machine = "http://[fdaa:80:e535:a7b:76d:4c6c:c6a8:2]:8081"
    # Deploy-pinned 6PN is preferred first.
    assert bases[0] == machine
    assert flycast in bases
    assert process in bases


def test_record_good_base_skips_machine_ip(monkeypatch):
    import internal.worker_proxy as wp

    monkeypatch.delenv("WORKER_INTERNAL_URL", raising=False)
    monkeypatch.setattr(wp, "_LAST_GOOD_BASE", None)
    wp._record_good_base("http://[fdaa::1]:8081")
    assert wp._LAST_GOOD_BASE is None
    wp._record_good_base("http://subnet-dashboard.flycast:8081")
    assert wp._LAST_GOOD_BASE == "http://subnet-dashboard.flycast:8081"


def test_record_good_base_allows_pinned_6pn(monkeypatch):
    import internal.worker_proxy as wp

    pinned = "http://[fdaa:80:e535:a7b:76d:4c6c:c6a8:2]:8081"
    monkeypatch.setenv("WORKER_INTERNAL_URL", pinned)
    monkeypatch.setattr(wp, "_LAST_GOOD_BASE", None)
    wp._record_good_base(pinned)
    assert wp._LAST_GOOD_BASE == pinned


def test_proxy_daily_pick_degraded_on_failure(monkeypatch):
    monkeypatch.setenv("RUN_MODE", "web")
    monkeypatch.setenv("WORKER_SPLIT_V2", "on")
    monkeypatch.setenv("DATA_DIR", "/nonexistent")

    async def _fail_fetch(*_a, **_k):
        raise OSError("worker down")

    with patch("internal.worker_proxy._fetch_worker_http", _fail_fetch):
        from server import app

        client = TestClient(app)
        r = client.get("/api/daily-pick")
    assert r.status_code == 200
    assert r.json().get("status") == "degraded"
    assert r.json().get("action") == "HOLD"


def test_proxy_learning_stats_degraded_includes_default_judge_weights():
    import internal.worker_proxy as wp

    resp = wp._proxy_degraded_response("/api/learning/stats")
    import json

    body = json.loads(resp.body)
    assert body["status"] == "degraded"
    assert body["data"]["judge_weights"] == {
        "oracle": 0.35,
        "echo": 0.30,
        "pulse": 0.35,
    }


def test_worker_internal_bases_includes_regional_dns(monkeypatch):
    monkeypatch.setenv("FLY_APP_NAME", "subnet-dashboard")
    monkeypatch.setenv("FLY_REGION", "sjc")
    monkeypatch.delenv("WORKER_INTERNAL_URL", raising=False)
    from internal.worker_proxy import worker_internal_bases

    bases = worker_internal_bases()
    regional = "http://worker.process.sjc.subnet-dashboard.internal:8081"
    flycast = "http://subnet-dashboard.flycast:8081"
    assert regional in bases
    assert bases[0] == flycast


def test_mindmap_cache_served_when_degraded(monkeypatch):
    import internal.worker_proxy as wp

    monkeypatch.setattr(
        wp,
        "_LAST_GOOD_MINDMAP",
        {
            "status": "success",
            "nodes": [{"id": "subnet:1", "kind": "subnet", "label": "Alpha"}],
            "edges": [],
        },
    )
    resp = wp._mindmap_degraded_response("/api/mindmap/graph")
    body = resp.body
    import json

    data = json.loads(body)
    assert data["status"] == "cached"
    assert len(data["nodes"]) == 1


def test_payload_cache_served_for_pump_and_message_intel(monkeypatch):
    import internal.worker_proxy as wp

    monkeypatch.setattr(
        wp,
        "_LAST_GOOD_PAYLOADS",
        OrderedDict(
            {"/api/pump-alerts": {"status": "success", "count": 2, "alerts": [{"netuid": 1}]}}
        ),
    )
    response = wp._proxy_degraded_response("/api/pump-alerts")
    data = response.body
    import json

    assert json.loads(data)["status"] == "cached"
    assert json.loads(data)["count"] == 2


def test_daily_pick_degraded_is_hold_without_sync_worker_fetch(monkeypatch):
    """Degraded path must not block the ASGI loop with fetch+scoring."""
    import internal.worker_proxy as wp

    wp._LAST_GOOD_PAYLOADS.clear()
    calls: list[str] = []

    def _boom(path, timeout=None):
        calls.append(path)
        raise AssertionError("degraded daily-pick must not fetch_worker_json_sync")

    monkeypatch.setattr(wp, "fetch_worker_json_sync", _boom)
    response = wp._proxy_degraded_response("/api/daily-pick")
    import json

    data = json.loads(response.body)
    assert data["status"] == "degraded"
    assert data["action"] == "HOLD"
    assert data.get("pick") is None
    assert calls == []


def test_maybe_web_spotlight_skips_on_worker(monkeypatch):
    import internal.worker_proxy as wp

    monkeypatch.setenv("RUN_MODE", "worker")
    raw = b'{"status":"ok","candidate":{"subnet":{"netuid":13}}}'
    assert wp._maybe_web_spotlight_daily_pick(raw) == raw


def test_daily_pick_degraded_strips_hold_leftover_unapproved_pick(monkeypatch):
    import internal.worker_proxy as wp

    from tests.fail_closed_testutil import today, valid_pick

    pick = valid_pick(audit={"approved": False, "concerns": ["x"], "adjusted_confidence": 0.0})
    monkeypatch.setattr(
        wp,
        "_LAST_GOOD_PAYLOADS",
        OrderedDict(
            {
                "/api/daily-pick": {
                    "status": "ok",
                    "date": today(),
                    "action": "HOLD",
                    "pick": pick,
                    "candidate": None,
                }
            }
        ),
    )
    response = wp._proxy_degraded_response("/api/daily-pick")
    import json

    data = json.loads(response.body)
    assert data["status"] == "cached"
    assert data.get("action") == "HOLD"
    assert data.get("pick") is None


def test_daily_pick_cache_served_when_degraded(monkeypatch):
    import internal.worker_proxy as wp

    monkeypatch.setattr(
        wp,
        "_LAST_GOOD_PAYLOADS",
        OrderedDict(
            {
                "/api/daily-pick": {
                    "status": "ok",
                    "date": datetime.now(timezone.utc).date().isoformat(),
                    "action": "HOLD",
                    "candidate": {"subnet": {"netuid": 4, "name": "Targon"}},
                }
            }
        ),
    )
    response = wp._proxy_degraded_response("/api/daily-pick")
    import json

    data = json.loads(response.body)
    assert data["status"] == "cached"
    assert data["candidate"]["subnet"]["netuid"] == 4


def test_daily_pick_spotlight_cache_uses_request_query_key(monkeypatch):
    import internal.worker_proxy as wp

    today = datetime.now(timezone.utc).date().isoformat()
    raw = b'{"status":"ok","candidate":{"subnet":{"netuid":9}}}'
    with patch(
        "internal.learning.dpick_spotlight.enrich_daily_pick_spotlight_for_web",
        return_value={
            "status": "ok",
            "date": today,
            "candidate": {"subnet": {"netuid": 9}},
            "spotlight": True,
        },
    ):
        wp._maybe_web_spotlight_daily_pick(raw, "debug=1")
    assert "/api/daily-pick?debug=1" in wp._LAST_GOOD_PAYLOADS
    hit = wp._cached_payload_response("/api/daily-pick", "debug=1")
    import json

    assert json.loads(hit.body)["spotlight"] is True


def test_oversized_payload_store_drops_stale_key(monkeypatch):
    import internal.worker_proxy as wp

    wp._store_payload_cache(
        "/api/pump-alerts",
        "",
        {"status": "success", "count": 1, "alerts": []},
    )
    huge = {"status": "success", "blob": "x" * (300 * 1024)}
    wp._store_payload_cache("/api/pump-alerts", "", huge)
    with wp._PAYLOAD_CACHE_LOCK:
        assert "/api/pump-alerts" not in wp._LAST_GOOD_PAYLOADS


def test_daily_pick_cache_stores_candidate_payload(monkeypatch):
    import internal.worker_proxy as wp

    wp._LAST_GOOD_PAYLOADS.clear()
    wp._store_payload_cache(
        "/api/daily-pick",
        "",
        {
            "status": "ok",
            "action": "HOLD",
            "candidate": {"subnet": {"netuid": 8, "name": "Vanta"}},
        },
    )
    assert wp._LAST_GOOD_PAYLOADS["/api/daily-pick"]["candidate"]["subnet"]["netuid"] == 8
    wp._store_payload_cache("/api/daily-pick", "", {"status": "degraded", "pick": None})
    assert wp._LAST_GOOD_PAYLOADS["/api/daily-pick"]["candidate"]["subnet"]["netuid"] == 8


def test_candidate_bases_flycast_before_process(monkeypatch):
    monkeypatch.setenv("FLY_APP_NAME", "subnet-dashboard")
    monkeypatch.delenv("FLY_REGION", raising=False)
    from internal.worker_proxy import _candidate_bases

    bases = _candidate_bases()
    assert bases[0] == "http://subnet-dashboard.flycast:8081"
    assert bases[-1] == "http://worker.process.subnet-dashboard.internal:8081"


def test_httpx_get_single_transport_uses_ipv6_on_fly(monkeypatch):
    import internal.worker_proxy as wp

    monkeypatch.setenv("FLY_APP_NAME", "subnet-dashboard")
    seen = []

    class _FakeTransport:
        pass

    monkeypatch.setattr(wp, "_internal_transport", lambda: _FakeTransport())

    async def _run():
        class _Client:
            def __init__(self, **kw):
                seen.append(kw.get("transport"))

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def get(self, url, headers=None):
                class _R:
                    status_code = 200
                    content = b"OK"
                    text = "OK"
                    headers = {}
                    request = None

                    def raise_for_status(self):
                        return None

                    def json(self):
                        return {}

                return _R()

        monkeypatch.setattr(wp.httpx, "AsyncClient", _Client)
        return await wp._httpx_get("http://worker.process.subnet-dashboard.internal:8081/health", single_transport=True)

    import asyncio

    asyncio.run(_run())
    assert len(seen) == 1
    assert isinstance(seen[0], _FakeTransport)


def test_load_weights_for_ui_proxies_worker(monkeypatch):
    monkeypatch.setenv("RUN_MODE", "web")
    monkeypatch.setenv("WORKER_SPLIT_V2", "on")
    monkeypatch.setenv("DATA_DIR", "/nonexistent")
    remote = {
        "expert_weights": {
            "quant": 1.2,
            "hype": 0.9,
            "dark_horse": 1.0,
            "technical": 0.8,
        }
    }
    with patch("internal.worker_proxy.fetch_learning_stats_sync", return_value=remote):
        from internal.council.weights import load_weights_for_ui

        weights = load_weights_for_ui()
    assert weights["quant"] == 1.2
    assert weights["technical"] == 0.8


def test_weights_are_default_flat():
    from internal.council.weights import DEFAULT_WEIGHTS, weights_are_default_flat

    assert weights_are_default_flat(dict(DEFAULT_WEIGHTS)) is True
    assert weights_are_default_flat({"quant": 1.1, "hype": 1.0, "dark_horse": 1.0, "technical": 1.0}) is False


def test_proxy_mindmap_degraded_on_failure(monkeypatch):
    monkeypatch.setenv("RUN_MODE", "web")
    monkeypatch.setenv("WORKER_SPLIT_V2", "on")
    monkeypatch.setenv("DATA_DIR", "/nonexistent")

    async def _fail_fetch(*_a, **_k):
        raise OSError("worker down")

    with patch("internal.worker_proxy._fetch_worker_http", _fail_fetch):
        from server import app

        client = TestClient(app)
        r = client.get("/api/mindmap/graph")
    assert r.status_code == 200
    body = r.json()
    assert body.get("status") == "degraded"
    assert body.get("nodes") == []


def test_proxy_circuit_opens_after_failure(monkeypatch):
    import internal.worker_proxy as wp

    wp._mark_proxy_failure()
    assert wp._circuit_open() is True
    wp._mark_proxy_success()
    assert wp._circuit_open() is False


def test_circuit_stays_closed_after_success_when_monotonic_is_small(monkeypatch):
    import internal.worker_proxy as wp

    assert wp._CIRCUIT_CLOSED_MONO < 0
    monkeypatch.setattr(wp.time, "monotonic", lambda: 0.0)
    wp._mark_proxy_success()
    assert wp._circuit_open() is False
    wp._mark_proxy_failure()
    assert wp._circuit_open() is True
    monkeypatch.setattr(wp.time, "monotonic", lambda: 5.0)
    wp._mark_proxy_success()
    assert wp._circuit_open() is False


def test_bases_for_fetch_limited_when_circuit_open(monkeypatch):
    import internal.worker_proxy as wp

    monkeypatch.setattr(wp, "_LAST_GOOD_BASE", "http://worker.process.subnet-dashboard.internal:8081")
    monkeypatch.setattr(wp, "_LAST_FAIL_MONO", wp.time.monotonic())
    bases = wp._bases_for_fetch(circuit_limited=True)
    assert bases == ["http://worker.process.subnet-dashboard.internal:8081"]


def test_mindmap_fast_path_uses_single_base(monkeypatch):
    import internal.worker_proxy as wp

    monkeypatch.setenv("FLY_APP_NAME", "subnet-dashboard")
    monkeypatch.setenv("FLY_REGION", "sjc")
    monkeypatch.delenv("WORKER_INTERNAL_URL", raising=False)
    bases = wp.worker_internal_bases()
    assert len(bases) >= 3
    limited = wp._bases_for_fetch(circuit_limited=True)
    assert limited == [bases[0]]
    assert "flycast" in limited[0]


def test_mindmap_proxy_timeout_shorter_than_default(monkeypatch):
    import internal.worker_proxy as wp

    monkeypatch.setenv("WORKER_PROXY_MINDMAP_TIMEOUT_SECONDS", "4")
    t = wp._mindmap_proxy_timeout()
    assert float(t.read) == 4.0
    assert float(t.connect) <= 2.0


def test_learning_proxy_timeout_exceeds_fast_proxy_defaults(monkeypatch):
    import internal.worker_proxy as wp

    monkeypatch.delenv("WORKER_PROXY_LEARNING_TIMEOUT_SECONDS", raising=False)
    monkeypatch.setenv("WORKER_PROXY_TIMEOUT_SECONDS", "4")
    learning = wp._learning_proxy_timeout()
    generic = wp._proxy_timeout()
    assert float(learning.read) == 25.0
    assert float(generic.read) == 4.0
    assert float(wp._mindmap_proxy_timeout().read) == 4.0


def test_learning_proxy_route_uses_learning_timeout(monkeypatch):
    import asyncio
    import httpx
    from starlette.requests import Request
    import internal.worker_proxy as wp

    seen = []

    async def _fetch(*_args, **kwargs):
        seen.append(kwargs["timeout"])
        return httpx.Response(200, json={"status": "success"})

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/learning/stats",
        "query_string": b"",
        "headers": [],
        "scheme": "http",
        "server": ("test", 80),
        "client": ("test", 123),
        "root_path": "",
    }
    monkeypatch.setattr(wp, "_fetch_worker_http", _fetch)
    wp._mark_proxy_success()
    response = asyncio.run(wp.proxy_get_to_worker(Request(scope)))

    assert response.status_code == 200
    assert len(seen) == 1
    assert float(seen[0].read) == 25.0


def test_prediction_proxy_logs_upstream_422(monkeypatch, caplog):
    import asyncio
    import httpx
    from starlette.requests import Request
    import internal.worker_proxy as wp

    async def _fetch(*_args, **_kwargs):
        return httpx.Response(
            422,
            content=b"",
            request=httpx.Request("GET", "http://worker/api/predictions/resolver"),
        )

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/predictions/resolver",
        "query_string": b"",
        "headers": [],
        "scheme": "http",
        "server": ("test", 80),
        "client": ("test", 123),
        "root_path": "",
    }
    monkeypatch.setattr(wp, "_fetch_worker_http", _fetch)
    wp._mark_proxy_success()
    with caplog.at_level(logging.INFO, logger="internal.worker_proxy"):
        response = asyncio.run(wp.proxy_get_to_worker(Request(scope)))

    assert response.status_code == 422
    assert (
        "worker proxy access method=GET path=/api/predictions/resolver "
        "upstream_status=422 handling_process="
    ) in caplog.text


def test_proxy_learning_health_degraded_on_failure(monkeypatch):
    monkeypatch.setenv("RUN_MODE", "web")
    monkeypatch.setenv("WORKER_SPLIT_V2", "on")
    monkeypatch.setenv("DATA_DIR", "/nonexistent")

    async def _fail_fetch(*_a, **_k):
        raise OSError("worker down")

    with patch("internal.worker_proxy._fetch_worker_http", _fail_fetch):
        from server import app

        client = TestClient(app)
        r = client.get("/api/learning/health")
    assert r.status_code == 200
    body = r.json()
    assert body.get("status") == "degraded"
    assert body.get("worker_proxy") is True


def test_fetch_worker_http_single_base_only(monkeypatch):
    import internal.worker_proxy as wp

    monkeypatch.setenv("FLY_APP_NAME", "subnet-dashboard")
    monkeypatch.setenv("FLY_REGION", "sjc")
    bases = wp.worker_internal_bases()
    limited = wp._bases_for_fetch(circuit_limited=True)
    assert limited == [bases[0]]


def test_proxy_mindmap_uses_shorter_timeout_on_fetch(monkeypatch):
    monkeypatch.setenv("RUN_MODE", "web")
    monkeypatch.setenv("WORKER_SPLIT_V2", "on")
    monkeypatch.setenv("DATA_DIR", "/nonexistent")
    calls: list[float] = []

    async def _track_fetch(path, *, query="", timeout=None, fast_path=False):
        calls.append(float(timeout.read))
        raise OSError("worker down")

    with patch("internal.worker_proxy._fetch_worker_http", _track_fetch):
        from server import app

        client = TestClient(app)
        r = client.get("/api/mindmap/graph")
    assert r.status_code == 200
    assert calls == [4.0]
    assert r.json().get("status") == "degraded"


def test_worker_proxy_middleware(monkeypatch):
    monkeypatch.setenv("RUN_MODE", "web")
    monkeypatch.setenv("WORKER_SPLIT_V2", "on")
    monkeypatch.setenv("DATA_DIR", "/nonexistent")

    from starlette.responses import JSONResponse

    async def _fake_proxy(_request):
        return JSONResponse({"status": "success", "count": 1})

    with patch("internal.worker_proxy.proxy_get_to_worker", _fake_proxy):
        from server import app

        client = TestClient(app)
        r = client.get("/api/pump-alerts")
    assert r.status_code == 200
    assert r.json().get("count") == 1


def test_middleware_x_worker_proxy_loop_guard_blocks_proxy(monkeypatch):
    import server

    _split_web_proxy_env(monkeypatch)
    get_hits = post_hits = 0

    async def _fake_get(_request):
        nonlocal get_hits
        get_hits += 1
        return JSONResponse({"status": "should-not-run"})

    async def _fake_post(_request):
        nonlocal post_hits
        post_hits += 1
        return JSONResponse({"status": "should-not-run"})

    with (
        patch("internal.worker_proxy.proxy_get_to_worker", _fake_get),
        patch("internal.worker_proxy.proxy_post_to_worker", _fake_post),
    ):
        client = TestClient(server.app)
        loop_hdrs = {"X-Worker-Proxy": "1"}
        assert client.get("/api/pump-alerts", headers=loop_hdrs).status_code == 404
        assert client.get("/api/pump-alerts", headers={"x-worker-proxy": "1"}).status_code == 404
        assert (
            client.post(
                "/api/pump-ladder/scan",
                headers={**loop_hdrs, "content-type": "application/json"},
                content=b"{}",
            ).status_code
            == 404
        )
        assert client.get("/health", headers=loop_hdrs).status_code == 404
        assert client.get("/health").status_code == 200
    assert get_hits == 0
    assert post_hits == 0
    assert client.get("/api/pump-alerts", headers=loop_hdrs).json()["detail"] == (
        "worker_peer_only_on_worker_machine"
    )

    monkeypatch.setenv("RUN_MODE", "worker")
    monkeypatch.setenv("DATA_DIR", "/nonexistent")
    with patch("internal.worker_proxy.proxy_get_to_worker", _fake_get):
        client_w = TestClient(server.app)
        assert client_w.get("/api/pump-alerts", headers=loop_hdrs).status_code != 404


def test_discover_worker_base_ignores_legacy_flycast_without_opt_in(monkeypatch):
    import internal.worker_proxy as wp

    flycast_pub = "http://subnet-dashboard.flycast:8080"
    monkeypatch.setenv("FLY_APP_NAME", "subnet-dashboard")
    monkeypatch.setenv("WORKER_INTERNAL_URL", flycast_pub)
    monkeypatch.delenv("WORKER_INTERNAL_USE_FLYCAST", raising=False)
    visited: list[str] = []

    class _Client:
        def __init__(self, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def get(self, url, headers=None):
            visited.append(url)

            class _Resp:
                status_code = 200
                text = "OK"

            return _Resp()

    monkeypatch.setattr(wp.httpx, "Client", _Client)
    wp._LAST_GOOD_BASE = None
    wp.discover_worker_base_once()
    assert all(flycast_pub not in u for u in visited)


def test_get_forwards_canonical_fly_client_ip_not_other_headers(monkeypatch):
    import internal.worker_proxy as wp
    import server

    _split_web_proxy_env(monkeypatch)
    captured: list[dict] = []

    async def _handler(method, url, *, headers=None, **_kwargs):
        captured.append(dict(headers or {}))
        return httpx.Response(200, json={"status": "ok"}, request=httpx.Request(method, url))

    with _patch_worker_async_client(_handler):
        client = TestClient(server.app)
        r1 = client.get(
            "/api/pump-alerts",
            headers=[
                ("Fly-Client-IP", "198.51.100.1"),
                ("fly-client-ip", "203.0.113.77"),
                ("X-Forwarded-For", "1.2.3.4"),
                ("Cookie", "session=abc"),
                ("Authorization", "Bearer secret"),
            ],
        )
        assert r1.status_code == 200
        r2 = client.get(
            "/api/pump-alerts",
            headers={"X-Forwarded-For": "9.9.9.9"},
        )
        assert r2.status_code == 200

    assert captured
    for hdrs in captured[:2]:
        low = {k.lower(): v for k, v in hdrs.items()}
        assert low.get("x-worker-proxy") == "1"
        assert "x-forwarded-for" not in low
        assert "cookie" not in low
        assert "authorization" not in low
    assert captured[0].get("fly-client-ip") == "203.0.113.77"
    assert "fly-client-ip" not in {k.lower() for k in captured[1]}

    sync_hits: list[dict] = []

    async def _sync_handler(method, url, *, headers=None, **_kwargs):
        sync_hits.append(dict(headers or {}))
        return httpx.Response(200, json={"ok": True}, request=httpx.Request(method, url))

    monkeypatch.setattr(wp, "worker_internal_bases", lambda: ["http://worker.internal:8081"])
    with _patch_worker_async_client(_sync_handler):
        wp.fetch_worker_json_sync("/api/ops/worker-peer", timeout=2)
    assert sync_hits
    assert "fly-client-ip" not in {k.lower() for k in sync_hits[0]}


def _clear_payload_cache(wp) -> None:
    wp._LAST_GOOD_PAYLOADS.clear()
    wp._PAYLOAD_CACHE_SIZES.clear()


@pytest.fixture(autouse=True)
def _reset_worker_proxy_breaker_and_cache():
    import internal.worker_proxy as wp

    wp._mark_proxy_success()
    _clear_payload_cache(wp)
    yield
    wp._mark_proxy_success()
    _clear_payload_cache(wp)


class _RecordingAsyncClient:
    def __init__(self, handler, **_kwargs):
        self._handler = handler

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def get(self, url, headers=None):
        return await self._handler("GET", url, headers=headers or {})

    async def post(self, url, *, content=None, headers=None):
        return await self._handler("POST", url, content=content, headers=headers or {})


def _patch_worker_async_client(handler):
    import internal.worker_proxy as wp

    def _factory(**kwargs):
        return _RecordingAsyncClient(handler, **kwargs)

    return patch.object(wp.httpx, "AsyncClient", side_effect=_factory)


def _split_web_proxy_env(monkeypatch, tmp_path=None) -> None:
    monkeypatch.setenv("RUN_MODE", "web")
    monkeypatch.setenv("WORKER_SPLIT_V2", "on")
    monkeypatch.setenv("DATA_DIR", str(tmp_path) if tmp_path else "/nonexistent")
    monkeypatch.delenv("DISABLE_WORKER_PROXY", raising=False)


def test_4xx_passes_through_and_recovers_open_breaker(monkeypatch):
    import internal.worker_proxy as wp

    _split_web_proxy_env(monkeypatch)
    bases = ["http://worker-a.internal:8081", "http://worker-b.internal:8081"]
    monkeypatch.setattr(wp, "worker_internal_bases", lambda: list(bases))
    calls: list[str] = []

    wp._mark_proxy_success()
    wp._LAST_GOOD_BASE = None

    async def _fake_get_503(url, **_kwargs):
        calls.append(url)
        return httpx.Response(503, json={"status": "error"}, request=httpx.Request("GET", url))

    with patch.object(wp, "_httpx_get", side_effect=_fake_get_503):
        with pytest.raises(httpx.HTTPStatusError):
            asyncio.run(
                wp._fetch_worker_http(
                    "/api/predictions/resolved",
                    query="resolve=true",
                )
            )
    assert wp._circuit_open() is True

    calls.clear()

    async def _fake_get_400(url, **_kwargs):
        calls.append(url)
        return httpx.Response(400, content=b'{"detail":"bad"}', request=httpx.Request("GET", url))

    with patch.object(wp, "_httpx_get", side_effect=_fake_get_400):
        resp = asyncio.run(
            wp._fetch_worker_http(
                "/api/predictions/resolved",
                query="resolve=true",
            )
        )
    assert resp.status_code == 400
    assert wp._circuit_open() is False

    calls.clear()

    async def _fake_get_404(url, **_kwargs):
        calls.append(url)
        return httpx.Response(404, content=b'{"detail":"nf"}', request=httpx.Request("GET", url))

    wp._LAST_GOOD_BASE = None
    with patch.object(wp, "_httpx_get", side_effect=_fake_get_404):
        resp2 = asyncio.run(wp._fetch_worker_http("/api/missing", query=""))
    assert resp2.status_code == 404
    assert len(calls) == 1
    assert wp._LAST_GOOD_BASE is None


def test_404_on_web_base_fails_over_and_does_not_pin_web_base(monkeypatch):
    import internal.worker_proxy as wp
    import server

    web = "http://subnet-dashboard.flycast:8080"
    worker = "http://subnet-dashboard.flycast:8081"
    monkeypatch.setenv("WORKER_INTERNAL_USE_FLYCAST", "1")
    monkeypatch.setenv("WORKER_INTERNAL_URL", web)
    monkeypatch.setenv("FLY_APP_NAME", "subnet-dashboard")
    monkeypatch.setattr(wp, "worker_internal_bases", lambda: [web, worker])
    wp._LAST_GOOD_BASE = None
    visited: list[str] = []

    async def _get_web404_then_200(url, **_kwargs):
        visited.append(url)
        req = httpx.Request("GET", url)
        if web in url:
            return httpx.Response(
                404,
                json={"detail": "worker_peer_only_on_worker_machine"},
                request=req,
            )
        return httpx.Response(200, json={"status": "ok", "from": "8081"}, request=req)

    with patch.object(wp, "_httpx_get", side_effect=_get_web404_then_200):
        resp = asyncio.run(wp._fetch_worker_http("/api/pump-alerts", query=""))
    assert resp.status_code == 200
    assert len(visited) == 2
    assert wp._LAST_GOOD_BASE == worker

    visited.clear()
    wp._LAST_GOOD_BASE = None
    with patch.object(wp, "_httpx_get", side_effect=_get_web404_then_200):
        out = wp.fetch_worker_json_sync("/api/ops/worker-peer")
    assert out.get("from") == "8081"
    assert wp._LAST_GOOD_BASE == worker

    visited.clear()
    wp._LAST_GOOD_BASE = None
    wp._mark_proxy_success()

    async def _get_web404_then_503(url, **_kwargs):
        visited.append(url)
        req = httpx.Request("GET", url)
        if web in url:
            return httpx.Response(
                404,
                json={"detail": "worker_peer_only_on_worker_machine"},
                request=req,
            )
        return httpx.Response(503, json={"status": "error"}, request=req)

    with patch.object(wp, "_httpx_get", side_effect=_get_web404_then_503):
        with pytest.raises(httpx.HTTPStatusError):
            asyncio.run(wp._fetch_worker_http("/api/pump-alerts", query=""))
    assert wp._circuit_open() is True
    assert wp._LAST_GOOD_BASE is None

    _split_web_proxy_env(monkeypatch)
    import server

    client = TestClient(server.app)

    wp._LAST_GOOD_BASE = None
    wp._mark_proxy_success()
    post_hits: list[str] = []

    async def _post_marker_failover(method, url, **kwargs):
        post_hits.append(url)
        req = httpx.Request("POST", url)
        if web in url:
            return httpx.Response(
                404,
                json={"detail": "worker_peer_only_on_worker_machine"},
                request=req,
            )
        return httpx.Response(200, json={"status": "ok"}, request=req)

    with _patch_worker_async_client(_post_marker_failover):
        r = client.post(
            "/api/pump-ladder/scan",
            headers={"content-type": "application/json"},
            content=b"{}",
        )
    assert r.status_code == 200
    assert len(post_hits) == 2
    assert wp._LAST_GOOD_BASE == worker

    wp._LAST_GOOD_BASE = None
    wp._mark_proxy_success()
    post_hits.clear()

    async def _post_all_marker(method, url, **kwargs):
        post_hits.append(url)
        req = httpx.Request("POST", url)
        return httpx.Response(
            404,
            json={"detail": "worker_peer_only_on_worker_machine"},
            request=req,
        )

    with _patch_worker_async_client(_post_all_marker):
        r = client.post(
            "/api/pump-ladder/scan",
            headers={"content-type": "application/json"},
            content=b"{}",
        )
    assert r.status_code == 503
    assert len(post_hits) == 2
    assert wp._circuit_open() is False
    assert wp._LAST_GOOD_BASE is None

    wp._LAST_GOOD_BASE = None
    wp._mark_proxy_success()
    post_hits.clear()

    async def _post_plain_404(method, url, **kwargs):
        post_hits.append(url)
        req = httpx.Request("POST", url)
        if "8081" in url:
            return httpx.Response(
                404,
                content=b'{"note":"worker_peer_only_on_worker_machine","detail":"nf"}',
                headers={"content-type": "application/json"},
                request=req,
            )
        return httpx.Response(404, json={"detail": "Not Found"}, request=req)

    with _patch_worker_async_client(_post_plain_404):
        r = client.post(
            "/api/pump-ladder/scan",
            headers={"content-type": "application/json"},
            content=b"{}",
        )
    assert r.status_code == 404
    assert len(post_hits) == 1
    assert wp._LAST_GOOD_BASE is None


def test_post_lost_response_does_not_double_execute_side_effect(monkeypatch):
    import internal.worker_proxy as wp
    import server

    _split_web_proxy_env(monkeypatch)
    monkeypatch.setattr(
        wp,
        "worker_internal_bases",
        lambda: ["http://worker-a.internal:8081", "http://worker-b.internal:8081"],
    )
    side_effects = {"count": 0}

    async def _handler(method, url, **kwargs):
        assert method == "POST"
        side_effects["count"] += 1
        req = httpx.Request("POST", url)
        if "worker-a" in url:
            raise httpx.ReadTimeout("lost response", request=req)
        return httpx.Response(200, json={"status": "ok"}, request=req)

    with _patch_worker_async_client(_handler):
        client = TestClient(server.app)
        r = client.post("/api/pump-ladder/scan", headers={"content-type": "application/json"}, content=b"{}")
    assert r.status_code == 503
    assert side_effects["count"] == 1
    assert wp._circuit_open() is False

    side_effects["count"] = 0

    async def _handler_failover(method, url, **kwargs):
        assert method == "POST"
        side_effects["count"] += 1
        req = httpx.Request("POST", url)
        if "worker-a" in url:
            raise httpx.ConnectError("refused", request=req)
        return httpx.Response(200, json={"status": "ok"}, request=req)

    wp._mark_proxy_failure()
    with _patch_worker_async_client(_handler_failover):
        client = TestClient(server.app)
        r = client.post("/api/pump-ladder/scan", headers={"content-type": "application/json"}, content=b"{}")
    assert r.status_code == 200
    assert side_effects["count"] == 2
    assert wp._circuit_open() is False

    side_effects["count"] = 0

    async def _handler_both_connect(method, url, **kwargs):
        assert method == "POST"
        side_effects["count"] += 1
        req = httpx.Request("POST", url)
        raise httpx.ConnectError("refused", request=req)

    wp._mark_proxy_success()
    with _patch_worker_async_client(_handler_both_connect):
        client = TestClient(server.app)
        r = client.post("/api/pump-ladder/scan", headers={"content-type": "application/json"}, content=b"{}")
    assert r.status_code == 503
    assert side_effects["count"] == 2
    assert wp._circuit_open() is True


def test_post_resolver_routes_normalized_url_and_header_allowlist(monkeypatch):
    import internal.worker_proxy as wp
    import server

    _split_web_proxy_env(monkeypatch)
    monkeypatch.setenv("WRITE_API_TOKEN", "secret")
    monkeypatch.setattr(wp, "worker_internal_bases", lambda: ["http://worker.internal:8081"])
    captured: list[dict] = []

    async def _handler(method, url, *, content=None, headers=None, **_kwargs):
        captured.append({"url": url, "headers": dict(headers or {}), "body": content})
        return httpx.Response(200, json={"status": "ok"}, request=httpx.Request(method, url))

    headers = {
        "Authorization": "Bearer secret",
        "Cookie": "session=abc",
        "X-Forwarded-For": "203.0.113.1",
        "Fly-Client-IP": "203.0.113.77",
        "Content-Type": "application/json",
    }
    with _patch_worker_async_client(_handler):
        client = TestClient(server.app)
        for path in (
            "/api/predictions/resolver/run/",
            "/api/predictions/resolver/run",
            "/api/learning/trigger",
        ):
            assert client.post(path, headers=headers, content=b"{}").status_code == 200
    assert len(captured) == 3
    for row in captured:
        assert row["url"].endswith("/api/predictions/resolver/run") or row["url"].endswith(
            "/api/learning/trigger"
        )
        assert "//" not in row["url"].split(":8081", 1)[-1]
        hdrs = {k.lower(): v for k, v in row["headers"].items()}
        assert hdrs.get("authorization") == "Bearer secret"
        assert hdrs.get("fly-client-ip") == "203.0.113.77"
        assert hdrs.get("x-worker-proxy") == "1"
        assert "cookie" not in hdrs
        assert "x-forwarded-for" not in hdrs
        fly_keys = [k for k in row["headers"] if str(k).lower() == "fly-client-ip"]
        assert fly_keys == ["fly-client-ip"]


def test_post_header_filter_deduplicates_mixed_case_fly_client_ip(monkeypatch):
    from starlette.datastructures import Headers

    import internal.worker_proxy as wp
    import server

    raw = Headers(
        raw=[
            (b"authorization", b"Bearer secret"),
            (b"fly-client-ip", b"198.51.100.1"),
            (b"Fly-Client-IP", b"203.0.113.77"),
            (b"cookie", b"session=abc"),
            (b"x-forwarded-for", b"203.0.113.1"),
            (b"content-type", b"application/json"),
        ]
    )
    filtered = wp._filter_post_request_headers(raw)
    assert filtered.get("fly-client-ip") == "203.0.113.77"
    assert list(filtered.keys()).count("fly-client-ip") == 1
    assert "cookie" not in {k.lower() for k in filtered}
    assert "x-forwarded-for" not in {k.lower() for k in filtered}

    _split_web_proxy_env(monkeypatch)
    monkeypatch.setenv("WRITE_API_TOKEN", "secret")
    monkeypatch.setattr(wp, "worker_internal_bases", lambda: ["http://worker.internal:8081"])
    captured: list[dict] = []

    async def _handler(method, url, *, content=None, headers=None, **_kwargs):
        captured.append(dict(headers or {}))
        return httpx.Response(200, json={"status": "ok"}, request=httpx.Request(method, url))

    with _patch_worker_async_client(_handler):
        client = TestClient(server.app)
        assert (
            client.post(
                "/api/learning/trigger",
                headers=[
                    ("Authorization", "Bearer secret"),
                    ("Fly-Client-IP", "198.51.100.1"),
                    ("fly-client-ip", "203.0.113.77"),
                    ("Cookie", "session=abc"),
                    ("X-Forwarded-For", "203.0.113.1"),
                    ("Content-Type", "application/json"),
                ],
                content=b"{}",
            ).status_code
            == 200
        )
    assert captured
    hdrs = captured[0]
    fly_vals = [v for k, v in hdrs.items() if str(k).lower() == "fly-client-ip"]
    assert fly_vals == ["203.0.113.77"]
    assert "cookie" not in {k.lower() for k in hdrs}
    assert "x-forwarded-for" not in {k.lower() for k in hdrs}


def test_response_headers_preserved_for_401_405_429_and_hop_by_hop_stripped(monkeypatch):
    import internal.worker_proxy as wp
    import server

    _split_web_proxy_env(monkeypatch)
    monkeypatch.setattr(wp, "worker_internal_bases", lambda: ["http://worker.internal:8081"])
    cases = {
        401: {"WWW-Authenticate": 'Bearer realm="worker"', "Connection": "close"},
        405: {"Allow": "POST", "Connection": "keep-alive"},
        429: {"Retry-After": "30", "Cache-Control": "no-store", "Connection": "close"},
    }

    import json

    for status, extra in cases.items():
        get_hits = 0
        post_hits = 0

        async def _handler(method, url, **kwargs):
            nonlocal get_hits, post_hits
            if method == "GET":
                get_hits += 1
                return httpx.Response(
                    status,
                    content=b"{}",
                    headers={"content-type": "application/json", **extra},
                    request=httpx.Request("GET", url),
                )
            post_hits += 1
            return httpx.Response(
                status,
                content=json.dumps({"status": "error"}).encode(),
                headers={"content-type": "application/json", **extra},
                request=httpx.Request("POST", url),
            )

        with _patch_worker_async_client(_handler):
            client = TestClient(server.app)
            gr = client.get("/api/pump-alerts")
            pr = client.post(
                "/api/pump-ladder/scan",
                headers={"content-type": "application/json"},
                content=b"{}",
            )
        assert gr.status_code == status
        assert pr.status_code == status
        assert get_hits == 1
        assert post_hits == 1
        assert "connection" not in {k.lower() for k in gr.headers}
        assert "connection" not in {k.lower() for k in pr.headers}
        if status == 401:
            assert gr.headers.get("www-authenticate")
            assert pr.headers.get("www-authenticate")
        if status == 405:
            assert gr.headers.get("allow")
        if status == 429:
            assert gr.headers.get("retry-after") == "30"
            assert "no-store" in (gr.headers.get("cache-control") or "")
            assert pr.headers.get("retry-after") == "30"
        assert wp._circuit_open() is False


def test_query_cache_preserves_repeated_param_order_and_enforces_count_and_byte_caps(monkeypatch):
    import internal.worker_proxy as wp

    wp._LAST_GOOD_PAYLOADS.clear()
    wp._PAYLOAD_CACHE_SIZES.clear()
    wp._store_payload_cache(
        "/api/message-intel/messages",
        "topic=alpha&topic=beta",
        {"status": "success", "messages": [{"topic": "alpha"}]},
    )
    wp._store_payload_cache(
        "/api/message-intel/messages",
        "topic=beta&topic=alpha",
        {"status": "success", "messages": [{"topic": "beta"}]},
    )
    with wp._PAYLOAD_CACHE_LOCK:
        assert (
            wp._LAST_GOOD_PAYLOADS["/api/message-intel/messages?topic=alpha&topic=beta"]["messages"][
                0
            ]["topic"]
            == "alpha"
        )
        assert (
            wp._LAST_GOOD_PAYLOADS["/api/message-intel/messages?topic=beta&topic=alpha"]["messages"][
                0
            ]["topic"]
            == "beta"
        )

    for i in range(70):
        wp._store_payload_cache(
            "/api/message-intel/messages",
            f"limit={i}",
            {"status": "success", "messages": [{"i": i}]},
        )
    with wp._PAYLOAD_CACHE_LOCK:
        assert len(wp._LAST_GOOD_PAYLOADS) == wp._PAYLOAD_CACHE_MAX_ENTRIES

    _clear_payload_cache(wp)
    wp._store_payload_cache("/api/pump-alerts", "", {"status": "success", "count": 1, "alerts": []})
    wp._store_payload_cache(
        "/api/message-intel/messages",
        "k=keep",
        {"status": "success", "messages": [{"k": "keep"}]},
    )
    huge_body = b"x" * (300 * 1024)
    oversized = httpx.Response(
        200,
        content=huge_body,
        headers={"content-type": "application/json"},
        request=httpx.Request("GET", "http://worker/api/pump-alerts"),
    )
    assert len(oversized.content) > wp._PAYLOAD_CACHE_MAX_ENTRY_BYTES

    async def _handler(method, url, **kwargs):
        return oversized

    with _patch_worker_async_client(_handler):
        asyncio.run(wp._fetch_worker_http("/api/pump-alerts", query=""))
    with wp._PAYLOAD_CACHE_LOCK:
        assert "/api/pump-alerts" not in wp._LAST_GOOD_PAYLOADS
        assert "/api/message-intel/messages?k=keep" in wp._LAST_GOOD_PAYLOADS

    wp._LAST_GOOD_PAYLOADS.clear()
    wp._PAYLOAD_CACHE_SIZES.clear()
    wp._store_payload_cache("/api/pump-alerts", "", {"status": "success", "count": 1, "alerts": []})
    degraded = wp._cached_payload_response("/api/pump-alerts")
    import json

    body = json.loads(degraded.body)
    assert body["status"] == "cached"
    assert body.get("freshness", {}).get("authoritative") is False


def test_degraded_cache_exact_query_no_cross_topic_hit(monkeypatch):
    import internal.worker_proxy as wp

    wp._store_payload_cache(
        "/api/message-intel/messages",
        "topic=alpha",
        {"status": "success", "messages": [{"topic": "alpha"}]},
    )
    assert wp._cached_payload_response("/api/message-intel/messages", "topic=gamma") is None
    hit = wp._cached_payload_response("/api/message-intel/messages", "topic=alpha")
    import json

    assert json.loads(hit.body)["messages"][0]["topic"] == "alpha"


def test_empty_query_cache_misses_query_only_entries(monkeypatch):
    import internal.worker_proxy as wp

    wp._store_payload_cache(
        "/api/message-intel/messages",
        "topic=alpha",
        {"status": "success", "messages": [{"topic": "alpha"}]},
    )
    assert wp._lookup_payload_cache("/api/message-intel/messages", "") is None
    assert wp._cached_payload_response("/api/message-intel/messages", "") is None

    wp._store_payload_cache(
        "/api/message-intel/messages",
        "",
        {"status": "success", "messages": [{"topic": "bare"}]},
    )
    bare = wp._lookup_payload_cache("/api/message-intel/messages", "")
    assert bare is not None
    assert bare["messages"][0]["topic"] == "bare"


def _seed_single_entry_cache(wp, monkeypatch) -> None:
    monkeypatch.setattr(wp, "_PAYLOAD_CACHE_MAX_ENTRIES", 1)
    _clear_payload_cache(wp)
    wp._store_payload_cache(
        "/api/message-intel/messages",
        "limit=1",
        {"status": "success", "messages": [{"id": "a"}]},
    )


class _PauseOnFirstReaderExitLock:
    def __init__(self, inner, *, reader_after_get, writer_evicted):
        self._inner = inner
        self._reader_after_get = reader_after_get
        self._writer_evicted = writer_evicted
        self.reader_tid = None
        self.reader_acquires = 0
        self._paused_once = False

    def acquire(self, *args, **kwargs):
        return self._inner.acquire(*args, **kwargs)

    def release(self):
        return self._inner.release()

    def __enter__(self):
        self._inner.acquire()
        if self.reader_tid is not None and threading.get_ident() == self.reader_tid:
            self.reader_acquires += 1
        return self

    def __exit__(self, exc_type, exc, tb):
        is_reader = self.reader_tid is not None and threading.get_ident() == self.reader_tid
        should_pause = is_reader and not self._paused_once and self._reader_after_get.is_set()
        if should_pause:
            self._paused_once = True
        self._inner.release()
        if should_pause:
            assert self._writer_evicted.wait(timeout=2.0)
        return False


def _run_payload_cache_eviction_race(
    wp,
    *,
    lookup,
    reader_after_get,
    path: str = "/api/message-intel/messages",
    query: str = "limit=1",
    writer_evicted=None,
    on_reader_start=None,
) -> tuple[list[BaseException], object]:
    thread_errors: list[BaseException] = []
    reader_result: dict[str, object] = {}

    def _reader() -> None:
        try:
            if on_reader_start is not None:
                on_reader_start()
            reader_result["payload"] = lookup(path, query)
        except BaseException as exc:
            thread_errors.append(exc)

    def _writer() -> None:
        try:
            if not reader_after_get.wait(timeout=2.0):
                raise TimeoutError("reader never reached cache get under lock")
            wp._store_payload_cache(
                path,
                "limit=2",
                {"status": "success", "messages": [{"id": "b"}]},
            )
            if writer_evicted is not None:
                writer_evicted.set()
        except BaseException as exc:
            thread_errors.append(exc)

    threads = [threading.Thread(target=_reader), threading.Thread(target=_writer)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=3.0)
        if t.is_alive():
            thread_errors.append(TimeoutError(f"{t.name} did not finish eviction race"))
    return thread_errors, reader_result.get("payload")


def test_payload_cache_lookup_survives_eviction_race(monkeypatch):
    import internal.worker_proxy as wp

    path = "/api/message-intel/messages"
    query = "limit=1"
    race_key = wp._cache_key(wp._normalize_proxy_path(path), query)
    orig_lock = wp._PAYLOAD_CACHE_LOCK
    unified_lookup = wp._lookup_payload_cache

    def _hook_cache_get(event):
        cache = wp._LAST_GOOD_PAYLOADS
        real_get = cache.get

        def _get_after_hit(key, default=None):
            val = real_get(key, default)
            if key == race_key and isinstance(val, dict):
                event.set()
            return val

        monkeypatch.setattr(cache, "get", _get_after_hit)

    _seed_single_entry_cache(wp, monkeypatch)
    reader_after_get = threading.Event()
    writer_evicted = threading.Event()

    def _split_lock_lookup(path_arg: str, query_arg: str = "") -> dict | None:
        key = wp._cache_key(wp._normalize_proxy_path(path_arg), query_arg)
        with wp._PAYLOAD_CACHE_LOCK:
            payload = wp._LAST_GOOD_PAYLOADS.get(key)
            if not isinstance(payload, dict):
                return None
            reader_after_get.set()
        with wp._PAYLOAD_CACHE_LOCK:
            wp._LAST_GOOD_PAYLOADS.move_to_end(key)
        return dict(payload)

    pause_lock = _PauseOnFirstReaderExitLock(
        orig_lock, reader_after_get=reader_after_get, writer_evicted=writer_evicted
    )
    monkeypatch.setattr(wp, "_PAYLOAD_CACHE_LOCK", pause_lock)
    monkeypatch.setattr(wp, "_lookup_payload_cache", _split_lock_lookup)
    thread_errors, _ = _run_payload_cache_eviction_race(
        wp,
        lookup=wp._lookup_payload_cache,
        reader_after_get=reader_after_get,
        writer_evicted=writer_evicted,
        path=path,
        query=query,
        on_reader_start=lambda: setattr(pause_lock, "reader_tid", threading.get_ident()),
    )
    assert any(isinstance(e, KeyError) for e in thread_errors) or pause_lock.reader_acquires > 1, (
        thread_errors,
        pause_lock.reader_acquires,
    )

    monkeypatch.setattr(wp, "_lookup_payload_cache", unified_lookup)
    monkeypatch.setattr(wp, "_PAYLOAD_CACHE_LOCK", orig_lock)
    _seed_single_entry_cache(wp, monkeypatch)
    reader_after_get = threading.Event()
    writer_evicted = threading.Event()
    pause_lock = _PauseOnFirstReaderExitLock(
        orig_lock, reader_after_get=reader_after_get, writer_evicted=writer_evicted
    )
    monkeypatch.setattr(wp, "_PAYLOAD_CACHE_LOCK", pause_lock)
    _hook_cache_get(reader_after_get)
    thread_errors, payload = _run_payload_cache_eviction_race(
        wp,
        lookup=wp._lookup_payload_cache,
        reader_after_get=reader_after_get,
        writer_evicted=writer_evicted,
        path=path,
        query=query,
        on_reader_start=lambda: setattr(pause_lock, "reader_tid", threading.get_ident()),
    )
    assert not thread_errors, thread_errors
    assert pause_lock.reader_acquires == 1
    assert reader_after_get.is_set()
    assert isinstance(payload, dict), payload
    assert payload["messages"][0]["id"] == "a"


def test_payload_cache_aggregate_byte_cap_eviction(monkeypatch):
    import internal.worker_proxy as wp

    monkeypatch.setattr(wp, "_PAYLOAD_CACHE_MAX_TOTAL_BYTES", 400)
    wp._store_payload_cache(
        "/api/message-intel/messages",
        "a=1",
        {"status": "success", "messages": [{"blob": "x" * 280}]},
    )
    wp._store_payload_cache(
        "/api/message-intel/messages",
        "b=1",
        {"status": "success", "messages": [{"blob": "y" * 136}]},
    )
    with wp._PAYLOAD_CACHE_LOCK:
        total = sum(wp._PAYLOAD_CACHE_SIZES.values())
        assert total <= wp._PAYLOAD_CACHE_MAX_TOTAL_BYTES
        assert len(wp._LAST_GOOD_PAYLOADS) == 1


def test_payload_cache_clear_cannot_leave_ghost_bytes(monkeypatch):
    import internal.worker_proxy as wp

    blob = "a" * (209 * 1024)
    for i in range(20):
        wp._store_payload_cache(
            "/api/message-intel/messages",
            f"k={i}",
            {"status": "success", "messages": [{"blob": blob}]},
        )
    wp._LAST_GOOD_PAYLOADS.clear()
    wp._store_payload_cache(
        "/api/pump-alerts",
        "",
        {"status": "success", "alerts": ["a" * 2000]},
    )
    hit = wp._lookup_payload_cache("/api/pump-alerts", "")
    assert hit is not None
    assert hit["alerts"][0] == "a" * 2000


def test_daily_pick_oversized_body_skips_spotlight_and_cache(monkeypatch):
    import internal.worker_proxy as wp
    import server

    _split_web_proxy_env(monkeypatch)
    monkeypatch.setattr(wp, "worker_internal_bases", lambda: ["http://worker.internal:8081"])
    oversized = b'{"status":"ok","candidate":{"subnet":{"netuid":1}},"pad":"' + b"x" * (307 * 1024) + b'"}'
    assert len(oversized) > wp._PAYLOAD_CACHE_MAX_ENTRY_BYTES

    async def _handler(method, url, **kwargs):
        return httpx.Response(
            200,
            content=oversized,
            headers={"content-type": "application/json"},
            request=httpx.Request(method, url),
        )

    with (
        _patch_worker_async_client(_handler),
        patch(
            "internal.learning.dpick_spotlight.enrich_daily_pick_spotlight_for_web",
            side_effect=AssertionError("spotlight must not run for oversized body"),
        ),
    ):
        client = TestClient(server.app)
        r = client.get("/api/daily-pick")
    assert r.status_code == 200
    assert r.content == oversized
    assert "/api/daily-pick" not in wp._LAST_GOOD_PAYLOADS


def test_payload_cache_lru_recency_evicts_least_recently_used(monkeypatch):
    import internal.worker_proxy as wp

    monkeypatch.setattr(wp, "_PAYLOAD_CACHE_MAX_ENTRIES", 2)
    wp._store_payload_cache(
        "/api/message-intel/messages",
        "limit=1",
        {"status": "success", "messages": [{"id": "a"}]},
    )
    wp._store_payload_cache(
        "/api/message-intel/messages",
        "limit=2",
        {"status": "success", "messages": [{"id": "b"}]},
    )
    wp._cached_payload_response("/api/message-intel/messages", "limit=1")
    wp._store_payload_cache(
        "/api/message-intel/messages",
        "limit=3",
        {"status": "success", "messages": [{"id": "c"}]},
    )
    with wp._PAYLOAD_CACHE_LOCK:
        keys = list(wp._LAST_GOOD_PAYLOADS.keys())
    assert "/api/message-intel/messages?limit=2" not in keys
    assert "/api/message-intel/messages?limit=1" in keys
    assert "/api/message-intel/messages?limit=3" in keys


def test_worker_only_routes_behavioral_proxy_contract(monkeypatch):
    import internal.worker_proxy as wp

    _split_web_proxy_env(monkeypatch)
    monkeypatch.setenv("BACKGROUND_ON_WEB", "off")
    monkeypatch.setenv("WRITE_API_TOKEN", "contract-token")
    hits: list[tuple[str, str]] = []

    from starlette.responses import JSONResponse

    async def _fake_get(request):
        hits.append(("GET", request.url.path))
        return JSONResponse({"status": "success", "probe": True})

    async def _fake_post(request):
        hits.append(("POST", request.url.path))
        return JSONResponse({"status": "success", "probe": True})

    import server

    with (
        patch("internal.worker_proxy.proxy_get_to_worker", _fake_get),
        patch("internal.worker_proxy.proxy_post_to_worker", _fake_post),
    ):
        client = TestClient(server.app)
        auth = {"Authorization": "Bearer contract-token"}
        assert client.post("/api/learning/trigger", headers=auth).status_code == 200
        assert client.post("/api/predictions/resolver/run", headers=auth).status_code == 200
        assert ("POST", "/api/learning/trigger") in hits
        assert ("POST", "/api/predictions/resolver/run") in hits

    monkeypatch.setenv("DISABLE_WORKER_PROXY", "1")
    hits.clear()
    client = TestClient(server.app)
    r = client.post("/api/learning/trigger", headers={"Authorization": "Bearer contract-token"})
    assert r.status_code == 503
    assert hits == []
    assert not hasattr(wp, "_requests_json_sync")


def test_worker_split_v2_off_skips_proxy(monkeypatch):
    import internal.worker_proxy as wp
    import server

    calls = {"n": 0}

    async def _handler(method, url, **kwargs):
        calls["n"] += 1
        return httpx.Response(200, json={"status": "proxied"}, request=httpx.Request(method, url))

    monkeypatch.setenv("RUN_MODE", "web")
    monkeypatch.setenv("WORKER_SPLIT_V2", "off")
    monkeypatch.setenv("DATA_DIR", "/nonexistent")
    monkeypatch.delenv("DISABLE_WORKER_PROXY", raising=False)

    with _patch_worker_async_client(_handler):
        client = TestClient(server.app)
        r = client.get("/api/pump-alerts")
    assert calls["n"] == 0
    assert r.json().get("status") != "proxied"
    assert wp._circuit_open() is False


def test_disable_worker_proxy_alone_skips_proxy(monkeypatch):
    import internal.worker_proxy as wp
    import server

    calls = {"n": 0}

    async def _handler(method, url, **kwargs):
        calls["n"] += 1
        return httpx.Response(200, json={"status": "proxied"}, request=httpx.Request(method, url))

    _split_web_proxy_env(monkeypatch)
    monkeypatch.setenv("DISABLE_WORKER_PROXY", "1")

    with _patch_worker_async_client(_handler):
        client = TestClient(server.app)
        client.get("/api/pump-alerts")
    assert calls["n"] == 0
    wp._mark_proxy_failure()
    assert wp._circuit_open() is True


def test_both_bypass_switches_disable_proxy_completely(monkeypatch):
    import internal.worker_proxy as wp
    import server

    calls = {"n": 0}

    async def _handler(method, url, **kwargs):
        calls["n"] += 1
        return httpx.Response(200, json={"status": "proxied"}, request=httpx.Request(method, url))

    monkeypatch.setenv("RUN_MODE", "web")
    monkeypatch.setenv("WORKER_SPLIT_V2", "off")
    monkeypatch.setenv("DATA_DIR", "/nonexistent")
    monkeypatch.setenv("DISABLE_WORKER_PROXY", "1")

    with _patch_worker_async_client(_handler):
        client = TestClient(server.app)
        client.get("/api/pump-alerts")
    assert calls["n"] == 0


@pytest.fixture(scope="module")
def server_app_identity_snapshot():
    import server
    from server import app

    return server.app, app


@pytest.fixture(scope="module", autouse=True)
def _guard_server_app_identity_at_module_end(server_app_identity_snapshot):
    orig_mod_app, orig_bound = server_app_identity_snapshot
    yield
    import server
    from server import app

    assert server.app is orig_mod_app, "server.app replaced (reload?) in test_worker_volume_proxy"
    assert app is orig_bound, "from server import app stale after reload in this module"
    assert server.app is app


def _assert_slowapi_and_prometheus_outside_worker_proxy(stack) -> None:
    from internal.worker_proxy_middleware import WorkerVolumeProxyMiddleware
    from prometheusrock.middleware import PrometheusMiddleware
    from slowapi.middleware import SlowAPIMiddleware

    wv_idx = next(i for i, m in enumerate(stack) if m.cls is WorkerVolumeProxyMiddleware)
    slow_idx = next(i for i, m in enumerate(stack) if m.cls is SlowAPIMiddleware)
    prom_idx = next(i for i, m in enumerate(stack) if m.cls is PrometheusMiddleware)
    assert slow_idx < wv_idx, "SlowAPI must sit outside WorkerVolumeProxyMiddleware"
    assert prom_idx < wv_idx, "Prometheus must sit outside WorkerVolumeProxyMiddleware"


_REPO_ROOT = Path(__file__).resolve().parents[1]


def _middleware_stack_child_env(overrides: dict[str, str]) -> dict[str, str]:
    env = dict(os.environ)
    env["DISABLE_BACKGROUND_SCANS"] = "1"
    for key, value in overrides.items():
        env[key] = value
    return env


def _run_middleware_stack_subprocess(*, overrides: dict[str, str], expect_prod_stack_ok: bool) -> None:
    """Fresh interpreter — avoids ``importlib.reload(server)`` splitting ``from server import app``."""
    mode = "ok" if expect_prod_stack_ok else "missing"
    payload = repr(dict(overrides))
    code = f"""
import sys
from pathlib import Path
sys.path.insert(0, {str(_REPO_ROOT)!r})
overrides = {payload}
import os
for k, v in overrides.items():
    os.environ[k] = v
os.environ.setdefault("DISABLE_BACKGROUND_SCANS", "1")

import server
from internal.worker_proxy_middleware import WorkerVolumeProxyMiddleware
from prometheusrock.middleware import PrometheusMiddleware
from slowapi.middleware import SlowAPIMiddleware

stack = server.app.user_middleware
try:
    wv_idx = next(i for i, m in enumerate(stack) if m.cls is WorkerVolumeProxyMiddleware)
    slow_idx = next(i for i, m in enumerate(stack) if m.cls is SlowAPIMiddleware)
    prom_idx = next(i for i, m in enumerate(stack) if m.cls is PrometheusMiddleware)
except StopIteration:
  ok = False
else:
    ok = slow_idx < wv_idx and prom_idx < wv_idx
want_ok = {repr(expect_prod_stack_ok)}
sys.exit(0 if ok == want_ok else 1)
"""
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=_REPO_ROOT,
        env=_middleware_stack_child_env(overrides),
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)


def test_server_middleware_order_keeps_slowapi_and_prometheus_outside_proxy(monkeypatch):
    from fastapi import FastAPI

    from internal.rate_limit import mount_rate_limit
    from internal.worker_proxy_middleware import WorkerVolumeProxyMiddleware
    from prometheus_client import generate_latest
    from prometheusrock.middleware import PrometheusMiddleware

    import internal.rate_limit as rl
    import internal.worker_proxy as wp

    _run_middleware_stack_subprocess(
        overrides={"ENABLE_RATE_LIMIT": "1", "ENABLE_METRICS": "1"},
        expect_prod_stack_ok=True,
    )

    prev_limiter = rl._limiter
    _split_web_proxy_env(monkeypatch)
    monkeypatch.setenv("ENABLE_RATE_LIMIT", "1")
    monkeypatch.setenv("RATE_LIMIT_DEFAULT", "2/minute")
    monkeypatch.setenv("FLY_APP_NAME", "subnet-dashboard")
    monkeypatch.setenv("ENABLE_METRICS", "1")
    try:
        rl._limiter = None
        app = FastAPI()
        app.add_middleware(WorkerVolumeProxyMiddleware)
        app.add_middleware(
            PrometheusMiddleware,
            app_name="subnet_dashboard",
            remove_labels=["headers"],
            skip_paths=["/metrics", "/health", "/api/health", "/version"],
        )
        mount_rate_limit(app)

        @app.get("/api/pump-alerts")
        async def _pump_alerts_route_fallback():
            return {"status": "local_fallback"}

        _assert_slowapi_and_prometheus_outside_worker_proxy(app.user_middleware)

        async def _fake_get(url, **_kwargs):
            return httpx.Response(
                200,
                json={"status": "ok", "count": 0},
                request=httpx.Request("GET", url),
            )

        ip = "198.51.100.50"
        with patch.object(wp, "_httpx_get", side_effect=_fake_get):
            client = TestClient(app)
            codes = [
                client.get("/api/pump-alerts", headers={"Fly-Client-IP": ip}).status_code
                for _ in range(3)
            ]
        assert codes == [200, 200, 429]

        with patch.object(wp, "_httpx_get", side_effect=_fake_get):
            client.get("/api/pump-alerts", headers={"Fly-Client-IP": "203.0.113.99"})
        metrics_blob = generate_latest().decode("utf-8", errors="replace")
        assert "/api/pump-alerts" in metrics_blob
    finally:
        rl._limiter = prev_limiter


@pytest.mark.parametrize(
    "enable_rl,enable_metrics",
    [("0", "1"), ("1", "0"), ("0", "0")],
)
def test_server_middleware_prod_stack_requires_rl_and_metrics(enable_rl, enable_metrics):
    _run_middleware_stack_subprocess(
        overrides={"ENABLE_RATE_LIMIT": enable_rl, "ENABLE_METRICS": enable_metrics},
        expect_prod_stack_ok=False,
    )


def test_server_app_prod_middleware_stack_in_fresh_subprocess():
    """Probe: fresh process import sees SlowAPI + Prometheus and synced limiter."""
    code = f"""
import sys
sys.path.insert(0, {str(_REPO_ROOT)!r})
import os
os.environ["ENABLE_RATE_LIMIT"] = "1"
os.environ["ENABLE_METRICS"] = "1"
os.environ["DISABLE_BACKGROUND_SCANS"] = "1"
import server
import internal.rate_limit as rl
from prometheusrock.middleware import PrometheusMiddleware
from slowapi.middleware import SlowAPIMiddleware
classes = {{m.cls for m in server.app.user_middleware}}
assert SlowAPIMiddleware in classes
assert PrometheusMiddleware in classes
limiter = getattr(server.app.state, "limiter", None)
assert limiter is not None
assert rl._limiter is limiter
assert rl._limiter is rl.get_limiter()
"""
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=_REPO_ROOT,
        env=_middleware_stack_child_env({"ENABLE_RATE_LIMIT": "1", "ENABLE_METRICS": "1"}),
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)


def test_server_module_app_identity_unchanged_in_pytest_process(server_app_identity_snapshot):
    orig_mod_app, orig_bound = server_app_identity_snapshot
    import server
    from server import app

    assert server.app is orig_mod_app
    assert app is orig_bound
    assert server.app is app


def test_plain_404_returns_in_one_attempt_without_hitting_dead_second_base(monkeypatch):
    import internal.worker_proxy as wp

    bases = ["http://a.internal:8081", "http://b.internal:8081"]
    monkeypatch.setattr(wp, "worker_internal_bases", lambda: list(bases))
    wp._mark_proxy_success()
    wp._LAST_GOOD_BASE = None
    calls: list[str] = []

    async def _plain_404(url, **_kwargs):
        calls.append(url)
        return httpx.Response(
            404,
            json={"detail": "Not Found"},
            request=httpx.Request("GET", url),
        )

    with patch.object(wp, "_httpx_get", side_effect=_plain_404):
        resp = asyncio.run(wp._fetch_worker_http("/api/missing", query=""))
    assert resp.status_code == 404
    assert len(calls) == 1
    assert wp._circuit_open() is False
    assert wp.last_worker_probe_error() is None
    assert wp._LAST_GOOD_BASE is None

    calls.clear()
    wp._mark_proxy_success()

    async def _marker_then_timeout(url, **_kwargs):
        calls.append(url)
        if "a.internal" in url:
            return httpx.Response(
                404,
                json={"detail": "worker_peer_only_on_worker_machine"},
                request=httpx.Request("GET", url),
            )
        raise httpx.ReadTimeout("read timed out")

    with patch.object(wp, "_httpx_get", side_effect=_marker_then_timeout):
        with pytest.raises(httpx.ReadTimeout):
            asyncio.run(wp._fetch_worker_http("/api/pump-alerts", query=""))
    assert len(calls) == 2
    assert wp._circuit_open() is True


def test_payload_cache_query_and_dynamic_path_churn_cannot_evict_core_bare_keys(monkeypatch):
    import internal.worker_proxy as wp

    monkeypatch.setattr(wp, "_LAST_GOOD_PAYLOADS", OrderedDict())
    monkeypatch.setattr(wp, "_PAYLOAD_CACHE_SIZES", {})
    core_seeds = {
        "/api/daily-pick": {"status": "ok", "pick": {"id": 1}},
        "/api/pump-alerts": {"status": "ok", "items": []},
        "/api/message-intel": {"status": "ok", "messages": []},
    }
    for path, payload in core_seeds.items():
        wp._store_payload_cache(path, "", payload)

    for path in (
        "/api/learning/health",
        "/api/ops/evidence",
        "/api/learning/stats",
    ):
        wp._store_payload_cache(path, "", {"status": "ok", "data": {}})
        assert path not in wp._LAST_GOOD_PAYLOADS

    for i in range(100):
        wp._store_payload_cache("/api/pump-alerts", f"x={i}", {"status": "ok", "items": [i]})
    for i in range(100):
        wp._store_payload_cache(
            f"/api/message-intel/subnet-conviction/{i}",
            "",
            {"status": "ok", "subnet_id": i},
        )
    for i in range(25):
        wp._store_payload_cache(
            "/api/pump-alerts",
            f"big={i}",
            {"status": "ok", "blob": "a" * (200 * 1024)},
        )
    oversize_q = "q=" + ("b" * 300)
    wp._store_payload_cache("/api/pump-alerts", oversize_q, {"status": "ok", "items": []})

    assert len(wp._LAST_GOOD_PAYLOADS) <= wp._PAYLOAD_CACHE_MAX_ENTRIES
    assert sum(wp._PAYLOAD_CACHE_SIZES.values()) <= wp._PAYLOAD_CACHE_MAX_TOTAL_BYTES
    oversize_key = f"/api/pump-alerts?{oversize_q}"
    assert oversize_key not in wp._LAST_GOOD_PAYLOADS

    for path in core_seeds:
        assert path in wp._LAST_GOOD_PAYLOADS
        assert isinstance(wp._LAST_GOOD_PAYLOADS[path], dict)


def test_fetch_worker_json_sync_raises_on_4xx_in_smoke(monkeypatch):
    import internal.worker_proxy as wp

    monkeypatch.setattr(wp, "worker_internal_bases", lambda: ["http://worker.internal:8081"])
    calls: list[str] = []

    async def _handler(_method, url, **kwargs):
        calls.append(url)
        return httpx.Response(
            401,
            content=b'{"status":"error","error":"unauthorized"}',
            headers={"content-type": "application/json"},
            request=httpx.Request("GET", url),
        )

    def _factory(**_kwargs):
        class _Client:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_a):
                return False

            async def get(self, url, headers=None):
                return await _handler("GET", url)

        return _Client()

    monkeypatch.setattr(wp.httpx, "AsyncClient", _factory)
    from internal.worker_proxy import fetch_worker_json_sync

    with pytest.raises(httpx.HTTPStatusError) as exc_info:
        fetch_worker_json_sync("/api/message-intel/status", timeout=2)
    assert exc_info.value.response.status_code == 401
    assert len(calls) == 1


def test_proxied_get_two_identities_separate_worker_rate_limit_buckets(monkeypatch):
    from urllib.parse import urlparse

    from fastapi import FastAPI, Request

    from internal.worker_proxy_middleware import WorkerVolumeProxyMiddleware
    import internal.rate_limit as rl
    from internal.rate_limit import limit_or_noop, mount_rate_limit

    _split_web_proxy_env(monkeypatch)
    monkeypatch.setenv("ENABLE_RATE_LIMIT", "1")
    monkeypatch.setenv("FLY_APP_NAME", "subnet-dashboard")
    worker_app = FastAPI()
    prev = rl._limiter
    rl._limiter = None
    try:
        mount_rate_limit(worker_app)

        @worker_app.get("/api/pump-alerts")
        @limit_or_noop("2/minute", override_defaults=True)
        def _worker_pump(request: Request):
            return {"status": "ok", "from": "worker"}

        worker_client = TestClient(worker_app)

        import internal.worker_proxy as wp

        async def _forward(url, *, fly_client_ip=None, **kwargs):
            parsed = urlparse(url)
            path = parsed.path
            if parsed.query:
                path = f"{path}?{parsed.query}"
            hdrs = {}
            if fly_client_ip:
                hdrs["fly-client-ip"] = fly_client_ip
            r = worker_client.get(path, headers=hdrs)
            return httpx.Response(
                r.status_code,
                content=r.content,
                headers=dict(r.headers),
                request=httpx.Request("GET", url),
            )

        web_prev = rl._limiter
        rl._limiter = None
        web_app = FastAPI()
        web_app.add_middleware(WorkerVolumeProxyMiddleware)
        mount_rate_limit(web_app)

        @web_app.get("/api/pump-alerts")
        async def _pump_alerts_fallback():
            return {"status": "local"}

        with patch.object(wp, "_httpx_get", side_effect=_forward):
            client = TestClient(web_app)
            ip_a = "198.51.100.1"
            ip_b = "203.0.113.77"
            codes_a = [
                client.get("/api/pump-alerts", headers={"Fly-Client-IP": ip_a}).status_code
                for _ in range(3)
            ]
            code_b = client.get("/api/pump-alerts", headers={"Fly-Client-IP": ip_b}).status_code
        assert codes_a == [200, 200, 429]
        assert code_b == 200
        rl._limiter = web_prev
    finally:
        rl._limiter = prev


def test_a_degraded_scorecard_proxy_says_unavailable_not_empty(monkeypatch):
    monkeypatch.setenv("RUN_MODE", "web")
    monkeypatch.setenv("WORKER_SPLIT_V2", "on")
    from internal.worker_proxy import _proxy_degraded_response

    response = _proxy_degraded_response("/api/judge-scorecard")
    body = json.loads(response.body)
    assert body["status"] == "unavailable"
    assert body["judges"] == {}


def test_a_scorecard_200_that_is_not_json_is_a_failed_worker_call(monkeypatch):
    import asyncio

    import httpx

    import internal.worker_proxy as wp

    async def _html_200(target, **_kwargs):
        return httpx.Response(200, content=b"<html>not json</html>", request=httpx.Request("GET", target))

    monkeypatch.setattr(wp, "worker_internal_bases", lambda: ["http://worker.test"])
    monkeypatch.setattr(wp, "_httpx_get", _html_200)
    monkeypatch.setattr(wp, "_LAST_GOOD_BASE", None)
    with pytest.raises(Exception):
        asyncio.run(wp._fetch_worker_http("/api/judge-scorecard"))
