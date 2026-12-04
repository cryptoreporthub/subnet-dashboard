"""Homepage Cache-Control: handler no-store survives middleware; warm shell is public."""

import time

from fastapi.testclient import TestClient

import server


def test_cold_homepage_keeps_no_store(monkeypatch):
    # TTL 0 makes any in-process shell a miss, including one a boot thread just filled.
    monkeypatch.setattr(server, "HOMEPAGE_SHELL_CACHE_SECONDS", 0)
    with TestClient(server.app) as client:
        server._HOMEPAGE_HTML_CACHE["html"] = None
        server._HOMEPAGE_HTML_CACHE["at"] = 0.0
        response = client.get("/")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store, max-age=0"


def test_warm_homepage_gets_public_ttl():
    with TestClient(server.app) as client:
        server._HOMEPAGE_HTML_CACHE["html"] = "<html>warm</html>"
        server._HOMEPAGE_HTML_CACHE["at"] = time.time()
        response = client.get("/")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "public, max-age=60"


def test_api_cache_policy_unchanged():
    with TestClient(server.app) as client:
        response = client.get("/api/registry")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "public, max-age=30"


def test_cors_middleware_does_not_public_cache_non_2xx():
    import asyncio

    from fastapi import Request
    from starlette.responses import JSONResponse

    from server import add_cors_headers

    async def _call_next(_request):
        return JSONResponse({}, status_code=429)

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/registry",
        "headers": [],
        "query_string": b"",
        "client": ("127.0.0.1", 12345),
    }
    response = asyncio.run(add_cors_headers(Request(scope), _call_next))
    assert response.status_code == 429
    assert response.headers.get("cache-control") is None
