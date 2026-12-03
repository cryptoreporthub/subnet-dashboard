"""Transport-level gzip + immutable static caching, applied outside server.py.

PR #894 wired GZipMiddleware + immutable /static/* headers inside server.py.
That file is now the center of the #1058 hydration work, so this module applies
the same transport behavior as an ASGI wrapper (see asgi_entry.py) instead of
touching server.py.

Two differences from #894, both intentional:

- GZip skips SSE, by path (/api/simivision/chat and /api/cockpit/stream)
  and by response content type (text/event-stream). With stream=true these
  return SSE StreamingResponses, and gzip buffering would stall per-event
  flushing.
- Immutable caching applies ONLY to the assets fingerprinted by
  internal/static_version.py (the STATIC_V token). Everything else under
  /static/* keeps its existing conservative cache headers, so an unlisted
  asset can never be pinned for a year by accident.
"""

from __future__ import annotations

from starlette.datastructures import Headers, MutableHeaders
from starlette.middleware.gzip import GZipResponder

_IMMUTABLE = "public, max-age=31536000, immutable"
# Skips gzip for every response on these paths, not only SSE, so a large
# non-SSE body here goes out uncompressed. The content-type check is the
# backstop for everything else.
_SSE_PATHS = ("/api/simivision/chat", "/api/cockpit/stream")


def _fingerprinted_static_paths() -> frozenset:
    try:
        from internal.static_version import _ASSETS
    except Exception:
        return frozenset()
    return frozenset("/static/{}/{}".format(d, n) for d, n in _ASSETS)


class StaticCacheHeaders:
    """Immutable Cache-Control for fingerprinted /static/* assets only."""

    def __init__(self, app):
        self.app = app
        self.fingerprinted = _fingerprinted_static_paths()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope.get("path", "") in self.fingerprinted:
            async def send_with_cache(message):
                if message["type"] == "http.response.start":
                    message.setdefault("headers", [])
                    headers = MutableHeaders(scope=message)
                    headers["Cache-Control"] = _IMMUTABLE
                await send(message)

            await self.app(scope, receive, send_with_cache)
            return

        await self.app(scope, receive, send)


class _SSEAwareGZipResponder(GZipResponder):
    """GZipResponder that passes text/event-stream through unencoded.

    Starlette's responder decides at http.response.start. Setting
    content_encoding_set makes it forward the body untouched, so SSE
    flushes per event. Uses the private flag from Starlette 0.38.x.
    """

    async def send_with_gzip(self, message):
        await super().send_with_gzip(message)
        if message["type"] == "http.response.start":
            content_type = Headers(raw=message.get("headers", [])).get("content-type", "")
            if content_type.lower().startswith("text/event-stream"):
                self.content_encoding_set = True


class SelectiveGZip:
    """GZip all responses except SSE, which needs per-event flushing.

    SSE is skipped by path (_SSE_PATHS) and by response content type.
    """

    def __init__(self, app, minimum_size: int = 500):
        self.app = app
        self.minimum_size = minimum_size

    async def __call__(self, scope, receive, send):
        if (
            scope["type"] != "http"
            or scope.get("path", "") in _SSE_PATHS
            or "gzip" not in Headers(scope=scope).get("accept-encoding", "")
        ):
            await self.app(scope, receive, send)
            return

        await _SSEAwareGZipResponder(self.app, self.minimum_size)(scope, receive, send)


def wrap(app):
    """Return the transport-wrapped ASGI callable for the given FastAPI app."""
    return StaticCacheHeaders(SelectiveGZip(app))
