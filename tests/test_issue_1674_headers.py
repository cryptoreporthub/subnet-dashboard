"""Issue #1674: SSE gzip bypass, Vary merging and RFC-safe cache rebuild.

Gzip cases go through SelectiveGZip (the transport layer). Vary and
cache-rebuild cases call add_cors_headers directly, the same way the
#1670 tests do.
"""

from __future__ import annotations

import asyncio

import server
from fastapi import Request
from fastapi.testclient import TestClient
from starlette.responses import JSONResponse, Response

from asgi_entry import app as entry_app
from internal.transport import SelectiveGZip

_BIG = b"data: " + b"x" * 600 + b"\n\n"


def _sse_inner_app():
    async def inner(scope, receive, send):
        await send({
            "type": "http.response.start",
            "status": 200,
            "headers": [(b"content-type", b"text/event-stream; charset=utf-8")],
        })
        await send({"type": "http.response.body", "body": _BIG, "more_body": True})
        await send({"type": "http.response.body", "body": _BIG, "more_body": False})

    return inner


def _text_inner_app():
    async def inner(scope, receive, send):
        await send({
            "type": "http.response.start",
            "status": 200,
            "headers": [(b"content-type", b"text/plain")],
        })
        await send({"type": "http.response.body", "body": _BIG, "more_body": True})
        await send({"type": "http.response.body", "body": _BIG, "more_body": False})

    return inner


def test_gzip_control_text_response_is_compressed():
    # Control: proves the gzip assertions below can fail.
    client = TestClient(SelectiveGZip(_text_inner_app()))
    r = client.get("/synthetic/text", headers={"accept-encoding": "gzip"})
    assert r.headers.get("content-encoding") == "gzip"


def test_sse_response_is_not_gzipped_on_a_non_allowlisted_path():
    client = TestClient(SelectiveGZip(_sse_inner_app()))
    r = client.get("/synthetic/events", headers={"accept-encoding": "gzip"})
    assert "content-encoding" not in r.headers
    assert r.headers["content-type"].startswith("text/event-stream")


def test_cockpit_stream_is_not_gzipped():
    with TestClient(entry_app) as client:
        r = client.get(
            "/api/cockpit/stream?once=1",
            headers={"accept-encoding": "gzip"},
        )
    assert r.headers["content-type"].startswith("text/event-stream")
    assert "content-encoding" not in r.headers


def _through_cors(method, path, call_next_response, request_headers=()):
    async def _call_next(_request):
        return call_next_response

    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "headers": list(request_headers),
        "query_string": b"",
        "client": ("127.0.0.1", 12345),
    }
    return asyncio.run(server.add_cors_headers(Request(scope), _call_next))


def test_vary_keeps_existing_tokens_and_adds_origin_without_request_origin(monkeypatch):
    monkeypatch.setattr(server, "_ALLOWED_ORIGINS", frozenset({"https://ok.example"}))
    resp = JSONResponse({"ok": True}, headers={"Vary": "Accept-Language"})
    out = _through_cors("GET", "/api/registry", resp)
    tokens = {t.strip().lower() for t in out.headers["vary"].split(",")}
    assert tokens == {"accept-language", "origin"}


def test_vary_adds_origin_once_for_allowed_origin(monkeypatch):
    monkeypatch.setattr(server, "_ALLOWED_ORIGINS", frozenset({"https://ok.example"}))
    resp = JSONResponse({"ok": True}, headers={"Vary": "Origin"})
    out = _through_cors(
        "GET", "/api/registry", resp, request_headers=[(b"origin", b"https://ok.example")]
    )
    tokens = [t.strip().lower() for t in out.headers["vary"].split(",")]
    assert tokens.count("origin") == 1


def test_vary_star_is_left_alone(monkeypatch):
    monkeypatch.setattr(server, "_ALLOWED_ORIGINS", frozenset({"https://ok.example"}))
    resp = JSONResponse({"ok": True}, headers={"Vary": "*"})
    out = _through_cors(
        "GET", "/api/registry", resp, request_headers=[(b"origin", b"https://ok.example")]
    )
    assert out.headers["vary"] == "*"


def test_head_keeps_content_length_on_cache_rebuild():
    # A real HEAD response has its own Content-Length and an empty body.
    resp = Response(content=b"", status_code=200, media_type="application/json")
    resp.headers["content-length"] = "1234"
    out = _through_cors("HEAD", "/api/registry", resp)
    assert out.headers["content-length"] == "1234"


def test_204_json_gets_no_content_length_on_cache_rebuild():
    resp = Response(status_code=204, media_type="application/json")
    out = _through_cors("GET", "/api/registry", resp)
    assert "content-length" not in out.headers


def test_vary_merges_all_separate_vary_lines(monkeypatch):
    monkeypatch.setattr(server, "_ALLOWED_ORIGINS", frozenset({"https://ok.example"}))
    resp = JSONResponse({"ok": True}, headers={"Vary": "Accept-Language"})
    resp.headers.append("Vary", "Cookie")
    out = _through_cors(
        "GET", "/api/registry", resp, request_headers=[(b"origin", b"https://ok.example")]
    )
    values = out.headers.getlist("vary")
    assert len(values) == 1
    tokens = {t.strip().lower() for t in values[0].split(",")}
    assert tokens == {"accept-language", "cookie", "origin"}


def test_get_json_cache_rebuild_sets_cache_control_and_content_length():
    # Control: the GET JSON rebuild branch must produce these headers.
    resp = JSONResponse({"status": "success", "items": [1, 2, 3]}, status_code=200)
    out = _through_cors("GET", "/api/registry", resp)
    assert out.headers["cache-control"] == "public, max-age=30"
    assert out.headers["content-length"] == str(len(out.body))


def test_head_matches_get_cache_control_for_uncacheable_json():
    route_app = server.app
    payload = {"status": "degraded", "error": "upstream timeout", "data": []}

    async def probe():
        return JSONResponse(payload)

    route_app.add_api_route("/api/stats/probe_head_1674", probe, methods=["GET", "HEAD"])
    try:
        client = TestClient(route_app)
        get = client.get("/api/stats/probe_head_1674")
        head = client.head("/api/stats/probe_head_1674")
    finally:
        route_app.router.routes.pop()
    assert get.headers["cache-control"] == "no-store"
    assert head.headers["cache-control"] == get.headers["cache-control"]
    assert head.headers["content-length"] == get.headers["content-length"]


def test_sse_chunks_are_forwarded_before_stream_ends():
    # Direct ASGI call: the first event must reach send() while the app is
    # still running, and nothing may be content-encoded.
    chunks: list[bytes] = []
    starts: list[dict] = []

    async def run():
        event = asyncio.Event()

        async def inner(scope, receive, send):
            await send({
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/event-stream")],
            })
            await send({"type": "http.response.body", "body": b"data: one\n\n", "more_body": True})
            await asyncio.wait_for(event.wait(), 1.0)
            await send({"type": "http.response.body", "body": b"data: two\n\n", "more_body": False})

        async def send(message):
            if message["type"] == "http.response.start":
                starts.append(message)
            elif message["type"] == "http.response.body":
                body = message.get("body", b"")
                chunks.append(body)
                if body:
                    event.set()

        async def receive():
            return {"type": "http.disconnect"}

        scope = {
            "type": "http",
            "method": "GET",
            "path": "/synthetic/events",
            "headers": [(b"accept-encoding", b"gzip")],
        }
        await SelectiveGZip(inner)(scope, receive, send)

    asyncio.run(run())
    assert chunks == [b"data: one\n\n", b"data: two\n\n"]
    assert all(k.lower() != b"content-encoding" for k, _ in starts[0]["headers"])
