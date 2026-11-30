"""slowapi rate limiting (audit #9)."""

from __future__ import annotations

import os
from typing import Callable, Mapping, Optional, TypeVar

from slowapi import Limiter

_STRICT_LIMIT = "30/minute"
_EXEMPT_EXACT = frozenset({"/health", "/api/health", "/api/ops/live", "/metrics", "/version"})
_EXEMPT_PREFIXES = ("/static/",)

_limiter: Optional[Limiter] = None

F = TypeVar("F", bound=Callable)


def on_fly() -> bool:
    return bool(os.environ.get("FLY_APP_NAME", "").strip())


def _header_ci(headers: Mapping[str, str], name: str) -> str:
    """Case-insensitive header lookup; last non-empty value (matches Fly edge / getlist)."""
    lname = name.lower()
    values: list = []
    raw = getattr(headers, "raw", None)
    if raw is None and isinstance(headers, (list, tuple)):
        raw = headers
    if raw is not None:
        for pair in raw:
            if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                continue
            k, v = pair
            key = k.decode("latin-1") if isinstance(k, (bytes, bytearray)) else str(k)
            if key.lower() != lname:
                continue
            text = v.decode("latin-1") if isinstance(v, (bytes, bytearray)) else str(v)
            values.append(text)
    elif hasattr(headers, "getlist"):
        values = list(headers.getlist(lname) or [])
        seen = {lname}
        for k in list(getattr(headers, "keys", lambda: [])()):
            if str(k).lower() != lname or k in seen:
                continue
            seen.add(k)
            values.extend(headers.getlist(k))
    if not values and hasattr(headers, "items"):
        for k, v in headers.items():
            if str(k).lower() == lname:
                values.append(v)
    if values:
        for val in reversed(values):
            if val is not None and str(val).strip():
                return str(val).strip()
    if hasattr(headers, "get"):
        val = headers.get(lname)
        if val is not None and str(val).strip():
            return str(val).strip()
    return ""


def socket_peer_host(request) -> str:
    """ASGI TCP peer; must not pass through uvicorn ProxyHeadersMiddleware (proxy_headers=False)."""
    client = request.scope.get("client")
    if not client or len(client) < 1:
        return "unknown"
    host = client[0]
    if host is None:
        return "unknown"
    host_s = str(host).strip()
    return host_s if host_s else "unknown"


def client_ip_from_headers(headers: Mapping[str, str], fallback: str) -> str:
    """Shared key for shield telemetry: Fly-Client-IP on Fly; never X-Forwarded-For."""
    if on_fly():
        fly_ip = _header_ci(headers, "fly-client-ip")
        if fly_ip:
            return fly_ip
    fb = (fallback or "").strip()
    return fb if fb else "unknown"


def client_ip(request) -> str:
    """slowapi key_func: Fly-Client-IP on Fly, else request.client; never X-Forwarded-For.

    On Fly we key on ``Fly-Client-IP`` when present (including orange-cloud CDN in front —
    Fly still sets the header, usually to the proxy edge, not the browser; see ``DEPLOY.md``).
    When the header is **absent** (e.g. private 6PN without the public edge), we use the TCP
    peer and deliberately do **not** parse ``X-Forwarded-For`` (client-spoofable; #1633).

    **Assumption (not verified in this repo):** traffic through Fly's **public** edge yields
    a ``Fly-Client-IP`` value set by Fly Proxy such that client-forged values do not split
    rate-limit buckets. Fly docs describe the header as added by Fly Proxy
    (https://fly.io/docs/networking/request-headers/). Run the DEPLOY.md post-deploy probe
    before treating edge overwrite as proven.
    """
    return client_ip_from_headers(request.headers, socket_peer_host(request))


def rate_limit_enabled() -> bool:
    return os.environ.get("ENABLE_RATE_LIMIT", "1").strip().lower() not in ("0", "false", "no")


def default_limit() -> str:
    return os.environ.get("RATE_LIMIT_DEFAULT", "120/minute")


def strict_limit() -> str:
    return _STRICT_LIMIT


def is_exempt_path(path: str) -> bool:
    if path in _EXEMPT_EXACT:
        return True
    if path == "/static" or path.startswith(_EXEMPT_PREFIXES):
        return True
    return False


def get_limiter() -> Optional[Limiter]:
    global _limiter
    if not rate_limit_enabled():
        return None
    if _limiter is None:
        _limiter = Limiter(
            key_func=client_ip,
            default_limits=[default_limit()],
        )
    return _limiter


def limit_or_noop(limit: str, *, override_defaults: bool = False):
    """Return slowapi limit decorator, or a no-op when rate limiting is disabled."""

    def decorator(func: F) -> F:
        lim = get_limiter()
        if lim is None:
            return func
        return lim.limit(limit, override_defaults=override_defaults)(func)

    return decorator


def mount_rate_limit(app) -> None:
    """Attach limiter, 429 handler, middleware, and exempt-path bypass when enabled."""
    if not rate_limit_enabled():
        return

    from slowapi import _rate_limit_exceeded_handler
    from slowapi.errors import RateLimitExceeded
    from slowapi.middleware import SlowAPIMiddleware

    limiter = get_limiter()
    assert limiter is not None
    app.state.limiter = limiter

    def _rate_limit_exceeded_no_store(request, exc: RateLimitExceeded):
        response = _rate_limit_exceeded_handler(request, exc)
        response.headers["Cache-Control"] = "no-store"
        return response

    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_no_store)
    app.add_middleware(SlowAPIMiddleware)

    @app.middleware("http")
    async def _exempt_rate_limit_paths(request, call_next):
        if is_exempt_path(request.url.path):
            request.state._rate_limiting_complete = True
        return await call_next(request)
