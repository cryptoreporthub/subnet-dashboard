"""Smoke tests for slowapi rate limiting (audit #9, #1633)."""

from __future__ import annotations

import os

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

import internal.rate_limit as rl
import server
from internal.rate_limit import (
    client_ip,
    client_ip_from_headers,
    default_limit,
    limit_or_noop,
    mount_rate_limit,
    socket_peer_host,
)


def _slowapi_middleware_count(app) -> int:
    from slowapi.middleware import SlowAPIMiddleware

    return sum(
        1
        for m in getattr(app, "user_middleware", ())
        if getattr(m, "cls", None) is SlowAPIMiddleware
    )


def _build_isolated_rate_limit_app(*, registry_limit: str = "2/minute") -> FastAPI:
    """Fresh FastAPI — never mutates global server.app (G2 / ENABLE_RATE_LIMIT=0 safe)."""
    prev_limiter = rl._limiter
    rl._limiter = None
    try:
        app = FastAPI()
        mount_rate_limit(app)

        @app.get("/api/registry")
        @limit_or_noop(registry_limit, override_defaults=True)
        def _registry(request: Request):
            return []

        @app.get("/health")
        def _health():
            return "OK"

        return app
    finally:
        rl._limiter = prev_limiter


@pytest.fixture
def rate_limited_client(monkeypatch, request):
    """2/min limiter on isolated app; optional fly mode via @pytest.mark.parametrize(..., indirect=True)."""
    on_fly = getattr(request, "param", False)
    prev_enable = os.environ.get("ENABLE_RATE_LIMIT")
    prev_default = os.environ.get("RATE_LIMIT_DEFAULT")
    prev_fly = os.environ.get("FLY_APP_NAME")
    prev_limiter = rl._limiter
    monkeypatch.setenv("ENABLE_RATE_LIMIT", "1")
    os.environ["RATE_LIMIT_DEFAULT"] = "2/minute"
    if on_fly:
        os.environ["FLY_APP_NAME"] = "subnet-dashboard"
    else:
        os.environ.pop("FLY_APP_NAME", None)
    app = _build_isolated_rate_limit_app()
    yield TestClient(app)
    if prev_enable is None:
        os.environ.pop("ENABLE_RATE_LIMIT", None)
    else:
        os.environ["ENABLE_RATE_LIMIT"] = prev_enable
    if prev_default is None:
        os.environ.pop("RATE_LIMIT_DEFAULT", None)
    else:
        os.environ["RATE_LIMIT_DEFAULT"] = prev_default
    if prev_fly is None:
        os.environ.pop("FLY_APP_NAME", None)
    else:
        os.environ["FLY_APP_NAME"] = prev_fly
    rl._limiter = prev_limiter


def test_under_limit_returns_200(rate_limited_client):
    for _ in range(2):
        assert rate_limited_client.get("/api/registry").status_code == 200


def test_exempt_health_never_429(rate_limited_client):
    for _ in range(10):
        assert rate_limited_client.get("/health").status_code == 200


def test_over_limit_returns_429(rate_limited_client):
    for _ in range(2):
        rate_limited_client.get("/api/registry")
    assert rate_limited_client.get("/api/registry").status_code == 429


def test_over_limit_429_cache_control_no_store(rate_limited_client):
    for _ in range(2):
        rate_limited_client.get("/api/registry")
    response = rate_limited_client.get("/api/registry")
    assert response.status_code == 429
    cc = (response.headers.get("cache-control") or "").lower()
    assert "no-store" in cc
    assert "public" not in cc


@pytest.mark.parametrize("rate_limited_client", [True], indirect=True)
def test_fly_rotating_xff_shares_bucket_gets_429(rate_limited_client):
    fixed_fly = "203.0.113.50"
    headers = {"Fly-Client-IP": fixed_fly}
    for i in range(2):
        rate_limited_client.get(
            "/api/registry",
            headers={**headers, "X-Forwarded-For": f"198.51.100.{i}"},
        )
    assert (
        rate_limited_client.get(
            "/api/registry",
            headers={**headers, "X-Forwarded-For": "198.51.100.99"},
        ).status_code
        == 429
    )


@pytest.mark.parametrize("rate_limited_client", [True], indirect=True)
def test_fly_distinct_fly_client_ips_separate_buckets(rate_limited_client):
    for ip in ("203.0.113.1", "203.0.113.2"):
        for _ in range(2):
            assert (
                rate_limited_client.get("/api/registry", headers={"Fly-Client-IP": ip}).status_code == 200
            )


@pytest.mark.parametrize("rate_limited_client", [True], indirect=True)
def test_fly_missing_fly_header_xff_does_not_split_bucket(rate_limited_client):
    for i in range(2):
        rate_limited_client.get("/api/registry", headers={"X-Forwarded-For": f"10.0.0.{i}"})
    assert rate_limited_client.get("/api/registry", headers={"X-Forwarded-For": "10.0.0.99"}).status_code == 429


def test_socket_peer_host_none_client_host_not_literal_none():
    class _Req:
        scope = {"client": (None, 0)}

    assert socket_peer_host(_Req()) == "unknown"


def test_socket_peer_host_empty_client_host_is_unknown():
    class _Req:
        scope = {"client": ("", 12345)}

    assert socket_peer_host(_Req()) == "unknown"


def test_fly_client_ip_last_non_empty_getlist_value(monkeypatch):
    monkeypatch.setenv("FLY_APP_NAME", "subnet-dashboard")

    class _MultiFly:
        def getlist(self, name):
            if str(name).lower() == "fly-client-ip":
                return ["10.0.0.1", "203.0.113.99"]
            return []

    assert client_ip_from_headers(_MultiFly(), "127.0.0.1") == "203.0.113.99"


def test_fly_client_ip_plain_dict_canonical_header(monkeypatch):
    monkeypatch.setenv("FLY_APP_NAME", "subnet-dashboard")
    assert client_ip_from_headers({"Fly-Client-IP": "203.0.113.55"}, "10.0.0.1") == "203.0.113.55"


def test_fly_client_ip_plain_dict_mixed_case_header(monkeypatch):
    monkeypatch.setenv("FLY_APP_NAME", "subnet-dashboard")
    assert client_ip_from_headers({"fly-CLIENT-ip": "203.0.113.56"}, "10.0.0.1") == "203.0.113.56"


def test_header_ci_plain_dict_last_non_empty_wins_mixed_case():
    from internal.rate_limit import _header_ci

    assert _header_ci(
        {"fly-client-ip": "1.1.1.1", "Fly-Client-IP": "2.2.2.2"},
        "fly-client-ip",
    ) == "2.2.2.2"


def test_header_ci_plain_dict_skips_empty_earlier_value():
    from internal.rate_limit import _header_ci

    assert _header_ci(
        {"fly-client-ip": "   ", "Fly-Client-IP": "2.2.2.2"},
        "fly-client-ip",
    ) == "2.2.2.2"


def test_header_ci_plain_dict_trailing_empty_keeps_earlier():
    from internal.rate_limit import _header_ci

    assert _header_ci(
        {"Fly-Client-IP": "1.1.1.1", "FLY-CLIENT-IP": "   "},
        "fly-client-ip",
    ) == "1.1.1.1"


def test_header_ci_plain_dict_three_case_variants_last_wins():
    from internal.rate_limit import _header_ci

    assert _header_ci(
        {"Fly-Client-IP": "1.1.1.1", "FLY-CLIENT-IP": "2.2.2.2"},
        "fly-client-ip",
    ) == "2.2.2.2"


def test_header_ci_list_of_tuples_and_mutable_headers_last_non_empty_wins():
    from internal.rate_limit import _header_ci
    from starlette.datastructures import MutableHeaders

    assert (
        _header_ci(
            [("fly-client-ip", "1.1.1.1"), ("Fly-Client-IP", "2.2.2.2")],
            "fly-client-ip",
        )
        == "2.2.2.2"
    )
    assert (
        _header_ci(
            [(b"fly-client-ip", b"1.1.1.1 "), (b"Fly-Client-IP", b"2.2.2.2")],
            "fly-client-ip",
        )
        == "2.2.2.2"
    )
    mh = MutableHeaders()
    mh.append("fly-client-ip", "1.1.1.1")
    mh.append("Fly-Client-IP", "2.2.2.2")
    assert _header_ci(mh, "fly-client-ip") == "2.2.2.2"


def test_fly_missing_header_ignores_xff_for_key(monkeypatch):
    monkeypatch.setenv("FLY_APP_NAME", "subnet-dashboard")

    class _Req:
        headers = {"X-Forwarded-For": "1.1.1.1, 9.9.9.9"}
        scope = {"client": ("203.0.113.9", 12345)}

    assert client_ip(_Req()) == "203.0.113.9"


def test_fly_client_ip_header_strips_whitespace(monkeypatch):
    monkeypatch.setenv("FLY_APP_NAME", "subnet-dashboard")
    from starlette.datastructures import Headers

    class _Req:
        headers = Headers({"Fly-Client-IP": "  203.0.113.77  "})
        scope = {"client": ("127.0.0.1", 12345)}

    assert client_ip(_Req()) == "203.0.113.77"


def test_off_fly_xff_ignored_for_key(monkeypatch):
    monkeypatch.delenv("FLY_APP_NAME", raising=False)

    class _Req:
        headers = {"X-Forwarded-For": "1.2.3.4", "Fly-Client-IP": "9.9.9.9"}
        scope = {"client": ("10.20.30.40", 12345)}

    assert client_ip(_Req()) == "10.20.30.40"


def test_off_fly_forged_xff_still_one_bucket(rate_limited_client):
    for i in range(2):
        rate_limited_client.get("/api/registry", headers={"X-Forwarded-For": f"198.51.100.{i}"})
    assert (
        rate_limited_client.get("/api/registry", headers={"X-Forwarded-For": "198.51.100.99"}).status_code
        == 429
    )


def test_build_isolated_rate_limit_app_restores_module_limiter(monkeypatch):
    """_build_isolated_rate_limit_app must restore rl._limiter in finally (F1 sentinel)."""
    monkeypatch.setenv("ENABLE_RATE_LIMIT", "1")
    sentinel = object()
    prior = rl._limiter
    rl._limiter = sentinel
    try:
        app = _build_isolated_rate_limit_app()
        assert rl._limiter is sentinel
        TestClient(app).get("/health")
        assert rl._limiter is sentinel
    finally:
        rl._limiter = prior


def test_rate_limit_module_does_not_mount_on_global_server():
    """Isolated-app builder must not attach SlowAPI to process-global server.app."""
    global_mw_before = _slowapi_middleware_count(server.app)
    global_limiter_before = getattr(server.app.state, "limiter", None)
    isolated = _build_isolated_rate_limit_app()
    assert _slowapi_middleware_count(server.app) == global_mw_before
    assert getattr(server.app.state, "limiter", None) is global_limiter_before
    if rl.rate_limit_enabled():
        assert _slowapi_middleware_count(isolated) >= 1


def test_isolated_fixture_teardown_restores_singleton(rate_limited_client):
    """rate_limited_client fixture teardown restores env + limiter singleton (see fixture)."""
    assert rate_limited_client.get("/health").status_code == 200