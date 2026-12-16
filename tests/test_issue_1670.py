"""Issue #1670: chat daily pick, cache-control, investigate blocking."""

from __future__ import annotations

import asyncio
import sqlite3
import time
from unittest.mock import patch

from fastapi import Request
from fastapi.testclient import TestClient
from starlette.responses import JSONResponse, StreamingResponse

from fetchers._sqlite import get_connection

from internal.council.daily_pick_engine import _today_str
from internal.investigation import routes as investigation_routes
from internal.investigation import service as investigation_service
from internal.judges import council_routes
from internal.simivision import chat_service
from server import add_cors_headers, app, health


def test_chat_context_uses_today_daily_pick(monkeypatch):
    monkeypatch.setattr(chat_service, "_CHAT_CONTEXT_CACHE", {"at": 0.0, "ctx": None})
    today = _today_str()
    records = [
        {"date": "2020-01-01", "netuid": 1, "pick": "oldest"},
        {"date": today, "netuid": 82, "pick": "today"},
        {"date": "2099-01-01", "netuid": 99, "pick": "newer-than-today"},
    ]
    monkeypatch.setattr(chat_service, "_safe_load_json", lambda *_a, **_k: records)
    ctx = chat_service.build_chat_context()
    assert ctx["daily_pick"]["pick"] == "today"
    assert ctx["daily_pick"]["date"] == today


def test_council_error_reply_is_not_public_cached(monkeypatch):
    monkeypatch.setattr(
        council_routes,
        "_api_council_sync",
        lambda: {"status": "error", "error": "forced", "subnets": [], "judges": [], "meta": {"count": 0}},
    )
    with TestClient(app) as client:
        response = client.get("/api/council")
    assert response.status_code == 200
    assert response.json()["status"] == "error"
    cc = (response.headers.get("cache-control") or "").lower()
    assert "public" not in cc
    assert "no-store" in cc


def test_post_under_council_is_not_public_cached():
    async def _call_next(_request):
        return JSONResponse({"status": "success", "ok": True}, status_code=200)

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/council",
        "headers": [],
        "query_string": b"",
        "client": ("127.0.0.1", 12345),
    }
    response = asyncio.run(add_cors_headers(Request(scope), _call_next))
    assert response.status_code == 200
    cc = (response.headers.get("cache-control") or "").lower()
    assert "public" not in cc


def test_chat_context_falls_back_to_last_record(monkeypatch):
    monkeypatch.setattr(chat_service, "_CHAT_CONTEXT_CACHE", {"at": 0.0, "ctx": None})
    records = [
        {"date": "2020-01-01", "pick": "oldest"},
        {"date": "2021-06-01", "pick": "last"},
    ]
    monkeypatch.setattr(chat_service, "_safe_load_json", lambda *_a, **_k: records)
    ctx = chat_service.build_chat_context()
    assert ctx["daily_pick"]["pick"] == "last"


def test_investigate_ask_invalid_body_is_422():
    with TestClient(app) as client:
        response = client.post("/api/investigate/ask", json={})
    assert response.status_code == 422


def test_investigate_ask_422_does_not_echo_input():
    bodies = [
        {"question": "x", "netuid": "CANARY_SECRET_NETUID"},
        {"netuid": 1, "secret_token": "CANARY_SECRET_EXTRA"},
    ]
    with TestClient(app) as client:
        for body in bodies:
            response = client.post("/api/investigate/ask", json=body)
            assert response.status_code == 422
            assert "CANARY_SECRET" not in response.text
            for item in response.json()["detail"]:
                assert "input" not in item
                assert {"loc", "msg", "type"} <= set(item)


def test_cached_json_get_keeps_security_headers():
    with TestClient(app) as client:
        response = client.get("/api/registry")
    assert response.status_code == 200
    assert response.headers.get("x-content-type-options") == "nosniff"


def test_normal_get_still_public_cached():
    with TestClient(app) as client:
        response = client.get("/api/registry")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "public, max-age=30"


def test_slow_investigate_fetcher_does_not_block_health(monkeypatch):
    def _slow(*_a, **_k):
        time.sleep(0.4)
        return {"status": "success", "sellers": []}

    monkeypatch.setattr(investigation_routes, "investigate_subnet_sellers", _slow)
    monkeypatch.setattr(investigation_routes, "INVESTIGATION_HANDLER_TIMEOUT", 2.0)

    async def _run():
        t0 = time.monotonic()
        slow = asyncio.create_task(investigation_routes.api_subnet_sellers(82, days=7, limit=50))
        await asyncio.sleep(0.05)
        health_resp = await health()
        elapsed = time.monotonic() - t0
        inv_resp = await slow
        return health_resp, elapsed, inv_resp

    health_resp, elapsed, inv_resp = asyncio.run(_run())
    assert health_resp.body == b"OK"
    assert elapsed < 0.25
    assert inv_resp["status"] == "success"


def test_investigate_ask_returns_429_past_limit(monkeypatch):
    monkeypatch.setenv("FLY_APP_NAME", "subnet-dashboard")
    monkeypatch.setattr(
        investigation_routes,
        "build_investigation_report",
        lambda *_a, **_k: {"status": "ok"},
    )
    headers = {"Fly-Client-IP": "203.0.113.70"}
    with TestClient(app) as client:
        statuses = [
            client.post(
                "/api/investigate/ask",
                json={"question": "who"},
                headers=headers,
            ).status_code
            for _ in range(31)
        ]
    assert 429 in statuses
    assert statuses.count(200) >= 1


def test_investigation_cache_query_closes_connection_on_raise(tmp_path, monkeypatch):
    db_path = str(tmp_path / "investigation_cache.db")
    monkeypatch.setattr(investigation_service, "CACHE_DB", db_path)
    closed = {"n": 0}
    real_connect = sqlite3.connect

    class TrackingConn:
        def __init__(self, inner):
            self._inner = inner

        def execute(self, *args, **kwargs):
            sql = args[0] if args else ""
            if isinstance(sql, str) and "SELECT payload, cached_at FROM investigation_cache" in sql:
                raise RuntimeError("forced query failure")
            return self._inner.execute(*args, **kwargs)

        def commit(self):
            return self._inner.commit()

        def rollback(self):
            return self._inner.rollback()

        def close(self):
            closed["n"] += 1
            return self._inner.close()

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.close()

    def _connect(path, *args, **kwargs):
        inner = real_connect(path, *args, **kwargs)
        if str(path) == db_path:
            return TrackingConn(inner)
        return inner

    with patch("sqlite3.connect", side_effect=_connect):
        assert investigation_service._cache_get("missing") is None
    assert get_connection(db_path).in_transaction is False
    assert closed["n"] == 0


def _get_through_cache_middleware(path, payload, extra_headers=()):
    async def _call_next(_request):
        resp = JSONResponse(payload, status_code=200)
        for k, v in extra_headers:
            resp.headers.append(k, v)
        return resp

    scope = {
        "type": "http",
        "method": "GET",
        "path": path,
        "headers": [],
        "query_string": b"",
        "client": ("127.0.0.1", 12345),
    }
    return asyncio.run(add_cors_headers(Request(scope), _call_next))


def test_failure_shapes_are_not_public_cached():
    cases = [
        ("/api/subnets", {"status": "timeout", "items": []}),
        ("/api/judges", {"success": False, "error": "timeout", "judges": [], "count": 0}),
        ("/api/judges", {"success": False, "error": "busy", "judges": [], "count": 0}),
        ("/api/judges/82", {"error": "timeout", "netuid": 82}),
        ("/api/learning-metrics", {"error": "timeout", "expert_weights": {}, "accuracy": 0.0}),
        ("/api/council", {"status": "degraded"}),
    ]
    for path, payload in cases:
        response = _get_through_cache_middleware(path, payload)
        cc = (response.headers.get("cache-control") or "").lower()
        assert "public" not in cc, (path, payload)
        assert "no-store" in cc, (path, payload)


def test_success_shape_with_empty_error_is_still_cached():
    response = _get_through_cache_middleware("/api/judges", {"success": True, "error": None, "judges": []})
    assert response.headers["cache-control"] == "public, max-age=120"


def test_cache_rebuild_keeps_repeated_headers_and_correct_length():
    response = _get_through_cache_middleware(
        "/api/registry",
        {"status": "success", "items": [1, 2, 3]},
        extra_headers=[("set-cookie", "a=1; Path=/"), ("set-cookie", "b=2; Path=/")],
    )
    assert response.headers.getlist("set-cookie") == ["a=1; Path=/", "b=2; Path=/"]
    assert response.headers["content-length"] == str(len(response.body))
    assert response.headers.getlist("content-length") == [str(len(response.body))]


def test_streaming_rebuild_drops_chunked_keeps_length_and_cookies():
    """A multi-chunk StreamingResponse is buffered and rebuilt with a real length."""
    chunks = [b'{"status": "success", ', b'"items": [1, 2, 3], ', b'"pad": "xyz"}']
    expected = b"".join(chunks)

    async def _stream():
        for chunk in chunks:
            yield chunk

    async def _call_next(_request):
        resp = StreamingResponse(_stream(), media_type="application/json")
        resp.headers["transfer-encoding"] = "chunked"
        resp.headers.append("set-cookie", "a=1; Path=/")
        resp.headers.append("set-cookie", "b=2; Path=/")
        return resp

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/registry",
        "headers": [],
        "query_string": b"",
        "client": ("127.0.0.1", 12345),
    }
    response = asyncio.run(add_cors_headers(Request(scope), _call_next))
    assert response.body == expected
    assert "transfer-encoding" not in response.headers
    assert response.headers.getlist("content-length") == [str(len(expected))]
    assert response.headers.getlist("set-cookie") == ["a=1; Path=/", "b=2; Path=/"]


def test_investigate_ask_422_is_documented_with_body_schema():
    """The spec must describe the 422 body, and the real 422 must match it."""
    with TestClient(app) as client:
        spec = app.openapi()
        resp_422 = spec["paths"]["/api/investigate/ask"]["post"]["responses"]["422"]
        schema = resp_422["content"]["application/json"]["schema"]
        assert schema == {"$ref": "#/components/schemas/HTTPValidationError"}
        assert "HTTPValidationError" in spec["components"]["schemas"]

        response = client.post("/api/investigate/ask", json={})
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert isinstance(detail, list) and detail
    for item in detail:
        assert {"loc", "msg", "type"} <= set(item)
