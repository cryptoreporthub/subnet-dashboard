"""Proxy volume-backed GET APIs from web → worker machine (Fly split v2)."""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import os
import threading
import time
from collections import OrderedDict
from typing import Any, Dict, List, Mapping, Optional, Union
from urllib.parse import unquote

import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from internal.rate_limit import _header_ci

logger = logging.getLogger(__name__)

_LAST_GOOD_BASE: Optional[str] = None
_LAST_PROBE_ERROR: Optional[str] = None
# ponytail: closed breaker must not use 0.0 — early monotonic() values falsely read as "open".
_CIRCUIT_CLOSED_MONO = float("-inf")
_LAST_FAIL_MONO: float = _CIRCUIT_CLOSED_MONO
_LAST_GOOD_MINDMAP: Optional[Dict[str, Any]] = None
_PAYLOAD_CACHE_MAX_ENTRIES = 64
_PAYLOAD_CACHE_MAX_ENTRY_BYTES = 256 * 1024
_PAYLOAD_CACHE_MAX_TOTAL_BYTES = 4 * 1024 * 1024
_PAYLOAD_CACHE_MAX_QUERY_CHARS = 256
_CORE_BARE_CACHE_KEYS = frozenset(
    {
        "/api/daily-pick",
        "/api/pump-alerts",
        "/api/message-intel",
        "/api/message-intel/summary",
        "/api/message-intel/status",
        "/api/message-intel/calibration",
        "/api/message-intel/social",
        "/api/message-intel/topics",
        "/api/message-intel/patterns",
        "/api/message-intel/subnet-conviction",
        "/api/message-intel/divergence",
    }
)
_PAYLOAD_CACHE_LOCK = threading.Lock()
_PAYLOAD_CACHE_SIZES: Dict[str, int] = {}
_LAST_GOOD_PAYLOADS: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()

_HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "transfer-encoding",
        "te",
        "trailers",
        "upgrade",
        "proxy-authenticate",
        "proxy-authorization",
    }
)
_FORWARD_RESPONSE_HEADERS = frozenset(
    {"retry-after", "cache-control", "www-authenticate", "allow", "content-type"}
)
_POST_HEADER_ALLOWLIST = frozenset(
    {
        "authorization",
        "x-write-api-token",
        "content-type",
        "accept",
        "fly-client-ip",
    }
)


def _normalize_proxy_path(path: str) -> str:
    if path != "/" and path.endswith("/"):
        return path.rstrip("/")
    return path


def _proxy_path_has_dot_segment(path: str) -> bool:
    """Block dot segments and smuggled query/fragment before allowlist."""
    decoded = unquote(path)
    for raw in (path, decoded):
        if any(ord(c) < 0x20 or ord(c) == 0x7F for c in raw):
            return True
        if any(c in raw for c in "?#\\"):
            return True
    for segment in decoded.split("/"):
        if segment in (".", ".."):
            return True
    norm = _normalize_proxy_path(path)
    try:
        parsed = httpx.URL(f"http://worker.internal{norm}")
    except Exception:
        return True
    if parsed.query or parsed.fragment:
        return True
    if parsed.path != norm:
        return True
    return False


def _cache_key(norm_path: str, query: str) -> str:
    return f"{norm_path}?{query}" if query else norm_path


def _payload_byte_size(payload: Dict[str, Any]) -> int:
    return len(json.dumps(payload, separators=(",", ":"), default=str).encode("utf-8"))


def _drop_payload_cache_key(norm_path: str, query: str) -> None:
    key = _cache_key(norm_path, query)
    with _PAYLOAD_CACHE_LOCK:
        _LAST_GOOD_PAYLOADS.pop(key, None)
        _PAYLOAD_CACHE_SIZES.pop(key, None)


def _oldest_eviction_key_locked() -> str:
    for key in _LAST_GOOD_PAYLOADS:
        if key not in _CORE_BARE_CACHE_KEYS:
            return key
    return next(iter(_LAST_GOOD_PAYLOADS))


def _evict_payload_cache_locked() -> None:
    for extra in list(_PAYLOAD_CACHE_SIZES.keys() - _LAST_GOOD_PAYLOADS.keys()):
        _PAYLOAD_CACHE_SIZES.pop(extra, None)
    while len(_LAST_GOOD_PAYLOADS) > _PAYLOAD_CACHE_MAX_ENTRIES:
        oldest = _oldest_eviction_key_locked()
        del _LAST_GOOD_PAYLOADS[oldest]
        _PAYLOAD_CACHE_SIZES.pop(oldest, None)
    total = sum(_PAYLOAD_CACHE_SIZES.values())
    while total > _PAYLOAD_CACHE_MAX_TOTAL_BYTES and _LAST_GOOD_PAYLOADS:
        oldest = _oldest_eviction_key_locked()
        total -= _PAYLOAD_CACHE_SIZES.pop(oldest, 0)
        del _LAST_GOOD_PAYLOADS[oldest]


def _lookup_payload_cache(path: str, query: str = "") -> Optional[Dict[str, Any]]:
    """Lookup + LRU promote under one lock hold (degraded path must not race eviction)."""
    key = _cache_key(_normalize_proxy_path(path), query)
    with _PAYLOAD_CACHE_LOCK:
        payload = _LAST_GOOD_PAYLOADS.get(key)
        if not isinstance(payload, dict):
            return None
        _LAST_GOOD_PAYLOADS.move_to_end(key)
        return dict(payload)


def get_last_good_payload(path: str) -> Optional[Dict[str, Any]]:
    """Return a copy of the last successful worker-proxy payload for ``path`` (bare path key)."""
    return _lookup_payload_cache(str(path), "")
_DISCOVER_STARTED: bool = False


def last_worker_probe_error() -> Optional[str]:
    return _LAST_PROBE_ERROR


def _circuit_open_seconds() -> float:
    try:
        return float(os.environ.get("WORKER_PROXY_CIRCUIT_OPEN_SECONDS", "30"))
    except ValueError:
        return 30.0


def _circuit_open() -> bool:
    if _LAST_FAIL_MONO <= _CIRCUIT_CLOSED_MONO:
        return False
    return (time.monotonic() - _LAST_FAIL_MONO) < _circuit_open_seconds()


def _mark_proxy_failure() -> None:
    global _LAST_FAIL_MONO
    _LAST_FAIL_MONO = time.monotonic()


def _mark_proxy_success() -> None:
    global _LAST_FAIL_MONO, _LAST_PROBE_ERROR
    _LAST_FAIL_MONO = _CIRCUIT_CLOSED_MONO
    _LAST_PROBE_ERROR = None


def _proxy_timeout() -> httpx.Timeout:
    try:
        read = float(os.environ.get("WORKER_PROXY_TIMEOUT_SECONDS", "8"))
    except ValueError:
        read = 8.0
    try:
        connect = float(os.environ.get("WORKER_PROXY_CONNECT_SECONDS", "3"))
    except ValueError:
        connect = 3.0
    return httpx.Timeout(connect=connect, read=read, write=read, pool=connect)


def _mindmap_path(path: str) -> bool:
    return path.startswith("/api/mindmap")


def _learning_path(path: str) -> bool:
    return path in {
        "/api/learning/health",
        "/api/learning/stats",
        "/api/learning-metrics",
    }


def _daily_pick_path(path: str) -> bool:
    return path == "/api/daily-pick"


def _daily_pick_proxy_timeout() -> httpx.Timeout:
    try:
        read = float(os.environ.get("WORKER_PROXY_DAILY_PICK_TIMEOUT_SECONDS", "8"))
    except ValueError:
        read = 8.0
    connect = min(3.0, read)
    return httpx.Timeout(connect=connect, read=read, write=read, pool=connect)


def _learning_proxy_timeout() -> httpx.Timeout:
    try:
        read = float(os.environ.get("WORKER_PROXY_LEARNING_TIMEOUT_SECONDS", "25"))
    except ValueError:
        read = 25.0
    connect = min(3.0, read)
    return httpx.Timeout(connect=connect, read=read, write=read, pool=connect)


def _mindmap_proxy_timeout() -> httpx.Timeout:
    try:
        read = float(os.environ.get("WORKER_PROXY_MINDMAP_TIMEOUT_SECONDS", "4"))
    except ValueError:
        read = 4.0
    connect = min(2.0, read)
    return httpx.Timeout(connect=connect, read=read, write=read, pool=connect)


def _timeout_seconds(timeout: Optional[Union[float, httpx.Timeout]]) -> float:
    if isinstance(timeout, httpx.Timeout):
        return float(timeout.read or timeout.connect or 8.0)
    if timeout is None:
        try:
            return float(os.environ.get("WORKER_PROXY_TIMEOUT_SECONDS", "8"))
        except ValueError:
            return 8.0
    return float(timeout)


def _record_probe_error(exc: BaseException, *, overwrite: bool = True) -> None:
    global _LAST_PROBE_ERROR
    msg = str(exc)[:240]
    if overwrite or not _LAST_PROBE_ERROR:
        _LAST_PROBE_ERROR = msg


def _internal_transport() -> httpx.AsyncHTTPTransport:
    return httpx.AsyncHTTPTransport(local_address="::")


def _response_headers_from_worker(resp: httpx.Response) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for key, value in resp.headers.items():
        lowered = key.lower()
        if lowered in _HOP_BY_HOP:
            continue
        if lowered in _FORWARD_RESPONSE_HEADERS:
            out[key] = value
    return out


def _filter_post_request_headers(headers: Mapping[str, str]) -> Dict[str, str]:
    filtered: Dict[str, str] = {}
    for name in _POST_HEADER_ALLOWLIST:
        val = _header_ci(headers, name)
        if val:
            filtered[name] = val
    filtered["X-Worker-Proxy"] = "1"
    return filtered


async def _httpx_get(
    url: str,
    *,
    timeout: Optional[Union[float, httpx.Timeout]] = None,
    single_transport: bool = False,
    fly_client_ip: Optional[str] = None,
) -> httpx.Response:
    """GET via httpx — Fly 6PN is IPv6, so bind ``::`` first (or only on hot path).

    Dual default+IPv6 used to turn a 4s timeout into an 8s hang; hot path uses
    IPv6-only. Offline/dev without FLY_APP_NAME keeps the default transport.
    """
    if timeout is None:
        timeout = _proxy_timeout()
    on_fly = bool(os.environ.get("FLY_APP_NAME", "").strip())
    if single_transport:
        transports: List[Optional[httpx.AsyncHTTPTransport]] = (
            [_internal_transport()] if on_fly else [None]
        )
    elif on_fly:
        transports = [_internal_transport(), None]
    else:
        transports = [None, _internal_transport()]
    last_exc: Optional[BaseException] = None
    first = True
    for transport in transports:
        try:
            client_kw: Dict[str, Any] = {"timeout": timeout}
            if transport is not None:
                client_kw["transport"] = transport
            req_headers = {"X-Worker-Proxy": "1"}
            if fly_client_ip:
                req_headers["fly-client-ip"] = fly_client_ip
            async with httpx.AsyncClient(**client_kw) as client:
                return await client.get(url, headers=req_headers)
        except Exception as exc:
            last_exc = exc
            _record_probe_error(exc, overwrite=first)
            first = False
    if last_exc is not None:
        raise last_exc
    raise OSError("httpx failed")


async def _httpx_post(
    url: str, *, timeout: float, content: bytes, headers: Mapping[str, str]
) -> httpx.Response:
    hdrs = _filter_post_request_headers(headers)
    on_fly = bool(os.environ.get("FLY_APP_NAME", "").strip())
    transports: List[Optional[httpx.AsyncHTTPTransport]] = (
        [_internal_transport()] if on_fly else [None]
    )
    last_exc: Optional[BaseException] = None
    first = True
    for transport in transports:
        try:
            client_kw: Dict[str, Any] = {"timeout": timeout}
            if transport is not None:
                client_kw["transport"] = transport
            async with httpx.AsyncClient(**client_kw) as client:
                return await client.post(url, content=content, headers=hdrs)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            last_exc = exc
            _record_probe_error(exc, overwrite=first)
            first = False
            continue
    if last_exc is not None:
        raise last_exc
    raise OSError("httpx post failed")


def _is_web_misroute(data: Dict[str, Any], path: str) -> bool:
    """flycast can hit web — ops/live returns HTTP peer loop instead of file heartbeat."""
    if "/api/ops/" not in path:
        return False
    wp = data.get("worker_peer")
    return isinstance(wp, dict) and wp.get("source") == "http"


def _is_web_loop_404(resp: httpx.Response) -> bool:
    if resp.status_code != 404:
        return False
    try:
        data = resp.json()
    except Exception:
        return False
    return isinstance(data, dict) and data.get("detail") == "worker_peer_only_on_worker_machine"


def _is_web_404(resp: httpx.Response, base: str) -> bool:
    if resp.status_code != 404:
        return False
    if _is_web_loop_404(resp):
        return True
    if worker_http_port() != 8080 and base.rstrip("/").endswith(".flycast:8080"):
        return True
    return False


def _is_machine_specific_base(base: str) -> bool:
    """6PN literal / per-machine DNS — goes stale when the worker machine is recreated."""
    if base.startswith("http://[fdaa:"):
        return True
    if ".vm." in base and ".internal" in base:
        return True
    return False


def _record_good_base(base: str) -> None:
    global _LAST_GOOD_BASE
    # Allow pinned WORKER_INTERNAL_URL 6PN — deploy refreshes it each ship.
    custom = os.environ.get("WORKER_INTERNAL_URL", "").strip().rstrip("/")
    if _is_machine_specific_base(base) and base.rstrip("/") != custom:
        return
    _LAST_GOOD_BASE = base


def _flycast_opt_in() -> bool:
    return os.environ.get("WORKER_INTERNAL_USE_FLYCAST", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def worker_http_port() -> int:
    try:
        return int(os.environ.get("WORKER_HTTP_PORT", "8081"))
    except ValueError:
        return 8081


def _candidate_bases() -> List[str]:
    """Stable worker routes — flycast :8081 first (proven on Fly 6PN + IPv6)."""
    app = os.environ.get("FLY_APP_NAME", "subnet-dashboard").strip() or "subnet-dashboard"
    port = worker_http_port()
    region = os.environ.get("FLY_REGION", "").strip()
    process = f"http://worker.process.{app}.internal:{port}"
    regional = f"http://worker.process.{region}.{app}.internal:{port}" if region else None
    flycast_worker = f"http://{app}.flycast:{port}"
    # GHA probe 2026-07-31: flycast:8081 OK with IPv6; process DNS → connection refused.
    out: List[str] = [flycast_worker]
    if regional:
        out.append(regional)
    out.append(process)
    return out


def worker_internal_bases() -> List[str]:
    """Ordered URLs for worker HTTP — worker-only port avoids web 8080 collision."""
    app = os.environ.get("FLY_APP_NAME", "subnet-dashboard").strip() or "subnet-dashboard"
    port = worker_http_port()
    flycast_pub = f"http://{app}.flycast:8080"
    stable = _candidate_bases()

    bases: List[str] = []
    if _LAST_GOOD_BASE and _LAST_GOOD_BASE in stable:
        bases.append(_LAST_GOOD_BASE)
    for base in stable:
        if base not in bases:
            bases.append(base)

    custom = os.environ.get("WORKER_INTERNAL_URL", "").strip().rstrip("/")
    # ponytail: legacy fly secrets may still set flycast:8080 — ignore unless opted in.
    if custom and (custom != flycast_pub or _flycast_opt_in()):
        if custom not in bases:
            # Deploy pins worker 6PN — prefer it over flycast (intermittent after restart).
            bases.insert(0, custom)
    if _flycast_opt_in() and flycast_pub not in bases:
        bases.append(flycast_pub)
    seen: set[str] = set()
    out: List[str] = []
    for base in bases:
        if base not in seen:
            seen.add(base)
            out.append(base)
    return out


def worker_internal_base() -> str:
    return worker_internal_bases()[0]


def should_proxy_path(path: str) -> bool:
    from internal.data_volume import needs_worker_volume_proxy

    if not needs_worker_volume_proxy():
        return False
    if _proxy_path_has_dot_segment(path):
        return False
    path = _normalize_proxy_path(path)
    if path == "/api/pump-alerts":
        return True
    if path == "/api/pump-ladder/state" or path.startswith("/api/pump-ladder/"):
        return True
    if path in (
        "/api/daily-pick",
        "/api/council/weights",
        "/api/learning/health",
        "/api/learning/stats",
        "/api/learning-metrics",
        "/api/ops/evidence",
        "/api/ops/ledger-health",
        "/api/data-freshness",
        "/api/dev-radar",
        "/api/judge-scorecard",
    ):
        return True
    if path.startswith("/api/message-intel"):
        return True
    # Volume-backed learning ledger + mindmap (GET only — middleware skips POST).
    if path.startswith("/api/mindmap"):
        return True
    if path == "/api/predictions" or path.startswith("/api/predictions/"):
        return True
    return False


def should_proxy_write_path(method: str, path: str) -> bool:
    from internal.data_volume import needs_worker_volume_proxy

    if not needs_worker_volume_proxy():
        return False
    if method != "POST":
        return False
    if _proxy_path_has_dot_segment(path):
        return False
    path = _normalize_proxy_path(path)
    if path in ("/api/predictions/resolver/run", "/api/learning/trigger"):
        return True
    return path == "/api/pump-ladder/scan" or path.startswith("/api/pump-ladder/")


def fetch_learning_stats_sync(*, timeout: Optional[float] = None) -> Dict[str, Any]:
    """split_v2 web — resolver stats from worker-owned predictions.json."""
    remote = fetch_worker_json_sync("/api/learning/stats", timeout=timeout)
    data = remote.get("data")
    return data if isinstance(data, dict) else {}


def _bases_for_fetch(*, circuit_limited: bool = False) -> List[str]:
    bases = worker_internal_bases()
    if not circuit_limited:
        return bases
    # ponytail: one base on the request path — discovery finds a working peer in background.
    if _LAST_GOOD_BASE:
        return [_LAST_GOOD_BASE]
    return bases[:1]


def _store_mindmap_cache(payload: Dict[str, Any]) -> None:
    global _LAST_GOOD_MINDMAP
    nodes = payload.get("nodes")
    if isinstance(nodes, list) and nodes:
        _LAST_GOOD_MINDMAP = dict(payload)


def _store_payload_cache(norm_path: str, query: str, payload: Dict[str, Any]) -> None:
    if len(query) > _PAYLOAD_CACHE_MAX_QUERY_CHARS:
        return
    status = str(payload.get("status") or "").lower()
    eligible = False
    if norm_path == "/api/daily-pick":
        eligible = status in {"success", "ok", "cached"} and (
            payload.get("pick") or payload.get("candidate")
        )
    elif norm_path == "/api/pump-alerts" or norm_path.startswith("/api/message-intel"):
        eligible = status in {"success", "ok"}
    if not eligible:
        if norm_path == "/api/daily-pick" and status in {"success", "ok", "cached"}:
            _drop_payload_cache_key(norm_path, query)
        return
    key = _cache_key(norm_path, query)
    stored = dict(payload)
    size = _payload_byte_size(stored)
    if size > _PAYLOAD_CACHE_MAX_ENTRY_BYTES:
        _drop_payload_cache_key(norm_path, query)
        return
    with _PAYLOAD_CACHE_LOCK:
        _LAST_GOOD_PAYLOADS[key] = stored
        _PAYLOAD_CACHE_SIZES[key] = size
        _LAST_GOOD_PAYLOADS.move_to_end(key)
        _evict_payload_cache_locked()


def _cached_payload_response(path: str, query: str = "") -> Optional[JSONResponse]:
    norm = _normalize_proxy_path(path)
    payload = _lookup_payload_cache(path, query)
    if not payload:
        return None
    if norm == "/api/daily-pick":
        from internal.council.daily_pick_engine import (
            is_servable_today_pick,
            strip_nested_pick_unless_published_action,
        )

        if not is_servable_today_pick(payload):
            return None
        content = strip_nested_pick_unless_published_action(payload)
    else:
        content = dict(payload)
    content["status"] = "cached"
    content["detail"] = "Serving last-good worker payload while the volume reconnects."
    content["path"] = norm
    from internal.ops.bot_policy import bot_contract

    content.update(
        bot_contract(
            source="worker_heartbeat",
            degraded=True,
            mode="cached_worker",
            authoritative=False,
        )
    )
    return JSONResponse(status_code=200, content=content)


def _mindmap_degraded_response(path: str) -> JSONResponse:
    if _LAST_GOOD_MINDMAP:
        content = dict(_LAST_GOOD_MINDMAP)
        content["status"] = "cached"
        content["detail"] = (
            "Serving last-good trail — worker reconnecting."
        )
        content["path"] = path
        from internal.ops.bot_policy import bot_contract

        content.update(
            bot_contract(
                source="worker_heartbeat",
                degraded=True,
                mode="cached_worker",
                authoritative=False,
            )
        )
        return JSONResponse(status_code=200, content=content)
    from internal.ops.bot_policy import bot_contract

    return JSONResponse(
        status_code=200,
        content={
            "status": "degraded",
            "nodes": [],
            "edges": [],
            "detail": "Worker volume temporarily unavailable — trail will refill when the learning loop reconnects.",
            "path": path,
            **bot_contract(
                source="worker_heartbeat",
                degraded=True,
                mode="worker_unavailable",
                authoritative=False,
            ),
        },
    )


def _proxy_degraded_response(path: str, query: str = "") -> Optional[JSONResponse]:
    from internal.council.daily_pick_engine import _today_str
    from internal.ops.bot_policy import bot_contract

    norm = _normalize_proxy_path(path)
    if _mindmap_path(norm):
        return _mindmap_degraded_response(norm)
    cached = _cached_payload_response(norm, query)
    if cached is not None:
        return cached
    if norm == "/api/judge-scorecard":
        # Cached payloads are served above. With none, say unavailable rather than
        # show empty windows that look like a stalled capture.
        return JSONResponse(
            status_code=200,
            content={
                "status": "unavailable",
                "reason": "worker_proxy_degraded",
                "judges": {},
            },
        )
    if norm == "/api/learning/health":
        return JSONResponse(
            status_code=200,
            content={
                "status": "degraded",
                "loop": {"state": "unknown", "detail": "Worker volume temporarily unavailable"},
                "ledger": {"required": False, "present": False, "gap": False},
                "resolver": {"stale": True, "detail": "worker_proxy_degraded"},
                "worker_proxy": True,
                **bot_contract(
                    source="worker_heartbeat",
                    degraded=True,
                    mode="worker_unavailable",
                    authoritative=False,
                ),
            },
        )
    if norm == "/api/data-freshness":
        return JSONResponse(
            status_code=200,
            content={
                "status": "degraded",
                "files": {},
                "detail": "Worker volume temporarily unavailable",
                **bot_contract(
                    source="worker_heartbeat",
                    degraded=True,
                    mode="worker_unavailable",
                    authoritative=False,
                ),
            },
        )
    if norm == "/api/learning/stats" or norm == "/api/learning-metrics":
        from internal.judges.weights import DEFAULT_JUDGE_WEIGHTS

        return JSONResponse(
            status_code=200,
            content={
                "status": "degraded",
                "data": {
                    "graded": 0,
                    "pending": 0,
                    "accuracy": None,
                    "brain_ui_ready": False,
                    "judge_weights": dict(DEFAULT_JUDGE_WEIGHTS),
                    "trust_banner": {
                        "ready": False,
                        "message": "Learning stats warming up",
                        "graded": 0,
                    },
                },
                "detail": "Worker volume temporarily unavailable",
                **bot_contract(
                    source="worker_heartbeat",
                    degraded=True,
                    mode="worker_unavailable",
                    authoritative=False,
                ),
            },
        )
    if norm == "/api/daily-pick":
        return JSONResponse(
            status_code=200,
            content={
                "status": "degraded",
                "date": _today_str(),
                "action": "HOLD",
                "pick": None,
                "detail": "Worker volume temporarily unavailable",
                **bot_contract(
                    source="worker_heartbeat",
                    degraded=True,
                    mode="worker_unavailable",
                    authoritative=False,
                ),
            },
        )
    if norm == "/api/pump-alerts":
        from internal.pump.desk_payload import attach_pump_freshness

        pump_payload = attach_pump_freshness(
            {
                "status": "degraded",
                "count": 0,
                "alerts": [],
                "detail": "Worker volume temporarily unavailable",
            },
            handler_stale=True,
        )
        pump_payload.update(
            bot_contract(
                source="worker_heartbeat",
                degraded=True,
                mode="worker_unavailable",
                authoritative=False,
            )
        )
        return JSONResponse(
            status_code=200,
            content=pump_payload,
        )
    if norm.startswith("/api/message-intel"):
        return JSONResponse(
            status_code=200,
            content={
                "status": "degraded",
                "messages": [],
                "meta": {"total_messages": 0, "ok": False},
                "sources": {},
                "detail": "Worker volume temporarily unavailable",
                **bot_contract(
                    source="worker_heartbeat",
                    degraded=True,
                    mode="worker_unavailable",
                    authoritative=False,
                ),
            },
        )
    if norm == "/api/council/weights":
        return JSONResponse(
            status_code=200,
            content={
                "status": "degraded",
                "expert_weights": {},
                "detail": "Worker volume temporarily unavailable",
            },
        )
    if norm == "/api/predictions" or norm.startswith("/api/predictions/"):
        return JSONResponse(
            status_code=200,
            content={
                "status": "degraded",
                "predictions": [],
                "resolved": [],
                "detail": "Worker volume temporarily unavailable",
                **bot_contract(
                    source="worker_heartbeat",
                    degraded=True,
                    mode="worker_unavailable",
                    authoritative=False,
                ),
            },
        )
    if norm == "/api/dev-radar":
        return JSONResponse(
            status_code=200,
            content={
                "status": "degraded",
                "items": [],
                "detail": "Worker volume temporarily unavailable",
                **bot_contract(
                    source="worker_heartbeat",
                    degraded=True,
                    mode="worker_unavailable",
                    authoritative=False,
                ),
            },
        )
    return None


async def _fetch_worker_http(
    path: str,
    *,
    query: str = "",
    timeout: Optional[Union[float, httpx.Timeout]] = None,
    fast_path: bool = False,
    fly_client_ip: Optional[str] = None,
) -> httpx.Response:
    """GET worker internal HTTP — same AsyncClient path as volume proxy middleware."""
    norm_path = _normalize_proxy_path(path)
    if timeout is None:
        timeout = _mindmap_proxy_timeout() if fast_path else _proxy_timeout()
    bases = worker_internal_bases()
    if _LAST_GOOD_BASE and _LAST_GOOD_BASE in bases:
        bases = [_LAST_GOOD_BASE] + [b for b in bases if b != _LAST_GOOD_BASE]
    last_exc: Optional[BaseException] = None
    saw_timeout = False
    for base in bases:
        url = f"{base}{norm_path}"
        if query:
            url = f"{url}?{query}"
        try:
            resp = await _httpx_get(
                url,
                timeout=timeout,
                single_transport=True,
                fly_client_ip=fly_client_ip,
            )
            if resp.status_code == 404:
                if _is_web_404(resp, base):
                    last_exc = httpx.HTTPStatusError(
                        "web misroute 404",
                        request=resp.request,
                        response=resp,
                    )
                    _record_probe_error(last_exc)
                    continue
                return resp
            if 400 <= resp.status_code < 500:
                _mark_proxy_success()
                return resp
            if resp.status_code in (502, 503):
                logger.debug("worker HTTP %s status %s", url, resp.status_code)
                last_exc = httpx.HTTPStatusError(
                    f"status {resp.status_code}",
                    request=resp.request,
                    response=resp,
                )
                _record_probe_error(last_exc)
                continue
            if resp.status_code >= 500:
                logger.debug("worker HTTP %s status %s", url, resp.status_code)
                last_exc = httpx.HTTPStatusError(
                    f"status {resp.status_code}",
                    request=resp.request,
                    response=resp,
                )
                _record_probe_error(last_exc)
                break
            try:
                raw = getattr(resp, "content", b"") or b""
                small_body = len(raw) <= _PAYLOAD_CACHE_MAX_ENTRY_BYTES
                data: Optional[Dict[str, Any]] = None
                if small_body:
                    parsed = resp.json()
                    data = parsed if isinstance(parsed, dict) else None
                elif _mindmap_path(norm_path) or "/api/ops/" in norm_path:
                    parsed = resp.json()
                    data = parsed if isinstance(parsed, dict) else None
                if isinstance(data, dict) and _is_web_misroute(data, norm_path):
                    logger.debug("worker HTTP misroute (web) %s", url)
                    last_exc = httpx.HTTPStatusError(
                        "web misroute",
                        request=resp.request,
                        response=resp,
                    )
                    _record_probe_error(last_exc)
                    continue
                if isinstance(data, dict) and _mindmap_path(norm_path):
                    _store_mindmap_cache(data)
                if 200 <= resp.status_code < 300:
                    if small_body and isinstance(data, dict):
                        _store_payload_cache(norm_path, query, data)
                    elif not small_body:
                        _drop_payload_cache_key(norm_path, query)
            except Exception:
                pass
            if norm_path == "/api/judge-scorecard" and small_body and not isinstance(data, dict):
                # The scorecard is a JSON object. Anything else is a bad worker answer, not a success.
                last_exc = httpx.HTTPStatusError(
                    "scorecard body is not a JSON object",
                    request=resp.request,
                    response=resp,
                )
                _record_probe_error(last_exc)
                continue
            if 200 <= resp.status_code < 300:
                _record_good_base(base)
                _mark_proxy_success()
            return resp
        except (httpx.TimeoutException, httpx.ConnectTimeout, httpx.ReadTimeout) as exc:
            last_exc = exc
            _record_probe_error(exc)
            logger.debug("worker HTTP %s timeout: %s", url, exc)
            if saw_timeout:
                break
            saw_timeout = True
            continue
        except (httpx.ConnectError, httpx.NetworkError, OSError) as exc:
            last_exc = exc
            _record_probe_error(exc)
            logger.debug("worker HTTP %s connect failed: %s", url, exc)
            continue
        except Exception as exc:
            last_exc = exc
            _record_probe_error(exc)
            logger.debug("worker HTTP %s failed: %s", url, exc)
            break
    if last_exc is not None:
        _mark_proxy_failure()
        raise last_exc
    _mark_proxy_failure()
    raise OSError("no worker HTTP base succeeded")


def discover_worker_base_once() -> Optional[str]:
    """Probe candidate bases with a short timeout; pin the first that answers /health."""
    # Fly 6PN requires IPv6 bind — plain requests often can't reach *.internal.
    transport = None
    if os.environ.get("FLY_APP_NAME", "").strip():
        transport = httpx.HTTPTransport(local_address="::")
    bases = list(_candidate_bases())
    app = os.environ.get("FLY_APP_NAME", "subnet-dashboard").strip() or "subnet-dashboard"
    flycast_pub = f"http://{app}.flycast:8080"
    custom = os.environ.get("WORKER_INTERNAL_URL", "").strip().rstrip("/")
    if custom and (custom != flycast_pub or _flycast_opt_in()) and custom not in bases:
        bases.insert(0, custom)
    for base in bases:
        try:
            client_kw: Dict[str, Any] = {"timeout": 2.0}
            if transport is not None:
                client_kw["transport"] = transport
            with httpx.Client(**client_kw) as client:
                resp = client.get(f"{base}/health", headers={"X-Worker-Proxy": "1"})
            if resp.status_code == 200 and (resp.text or "").strip().upper().startswith("OK"):
                _record_good_base(base)
                _mark_proxy_success()
                logger.info("worker base discovered: %s", base)
                return base
        except Exception as exc:
            logger.debug("worker base probe failed %s: %s", base, exc)
    return None


def start_worker_base_discovery() -> None:
    """Background peer finder for split_v2 web — does not block request path."""
    global _DISCOVER_STARTED
    if _DISCOVER_STARTED:
        return
    _DISCOVER_STARTED = True

    def _loop() -> None:
        while True:
            try:
                # Keep probing while circuit is open or no good base pinned yet.
                if _circuit_open() or _LAST_GOOD_BASE is None:
                    discover_worker_base_once()
            except Exception as exc:
                logger.debug("worker base discovery tick failed: %s", exc)
            time.sleep(15)

    import threading

    threading.Thread(target=_loop, daemon=True, name="worker-base-discover").start()
    # First probe immediately so LAST_GOOD_BASE is warm before the first user hit.
    threading.Thread(target=discover_worker_base_once, daemon=True, name="worker-base-boot").start()


def _run_coro_sync(coro) -> Any:
    """Run async fetch from sync or FastAPI async handlers (no nested asyncio.run)."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    # ponytail: ops/live is async — asyncio.run there raises; thread pool is the smallest fix.
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def fetch_worker_json_sync(path: str, *, timeout: Optional[float] = None) -> Dict[str, Any]:
    """Sync GET for listener_status and worker peer probes (retries alternate bases)."""
    if timeout is None:
        try:
            timeout = float(os.environ.get("WORKER_PEER_TIMEOUT_SECONDS", "4"))
        except ValueError:
            timeout = 4.0

    async def _load() -> Dict[str, Any]:
        peer_timeout = httpx.Timeout(
            connect=min(3.0, timeout),
            read=timeout,
            write=timeout,
            pool=min(3.0, timeout),
        )
        resp = await _fetch_worker_http(
            path,
            timeout=peer_timeout,
        )
        if resp.status_code >= 400:
            resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, dict) else {}

    return _run_coro_sync(_load())


def _maybe_web_spotlight_daily_pick(raw: bytes, query: str = "") -> bytes:
    """Apply hero spotlight on web using the warm SimiVision weighing cache."""
    from internal.run_mode import is_worker_mode

    if is_worker_mode():
        return raw
    if len(raw) > _PAYLOAD_CACHE_MAX_ENTRY_BYTES:
        return raw
    import json

    try:
        data = json.loads(raw)
    except Exception:
        return raw
    if not isinstance(data, dict):
        return raw
    status = str(data.get("status") or "").lower()
    if status not in {"success", "ok", "cached"} or not (
        data.get("pick") or data.get("candidate")
    ):
        return raw
    try:
        from internal.learning.dpick_spotlight import enrich_daily_pick_spotlight_for_web

        out = enrich_daily_pick_spotlight_for_web(data)
        if isinstance(out, dict):
            _store_payload_cache("/api/daily-pick", query, out)
            return json.dumps(out).encode("utf-8")
    except Exception as exc:
        logger.debug("daily-pick web spotlight skipped: %s", exc)
    return raw


async def proxy_get_to_worker(request: Request) -> Response:
    path = _normalize_proxy_path(request.url.path)
    query = request.url.query
    is_prediction_path = path == "/api/predictions" or path.startswith("/api/predictions/")

    def _log_prediction_proxy(status: Any) -> None:
        if not is_prediction_path:
            return
        try:
            from internal.run_mode import worker_mode_label

            handling_process = worker_mode_label()
        except Exception:
            handling_process = os.environ.get("RUN_MODE", "unknown")
        logger.info(
            "worker proxy access method=GET path=%s upstream_status=%s "
            "handling_process=%s",
            path,
            status,
            handling_process,
        )

    fast = _mindmap_path(path)
    if _circuit_open():
        degraded = _proxy_degraded_response(path, query)
        if degraded is not None:
            if _daily_pick_path(path):
                dp_key = _cache_key(path, query)
                with _PAYLOAD_CACHE_LOCK:
                    has_cache = dp_key in _LAST_GOOD_PAYLOADS
                if has_cache:
                    _log_prediction_proxy(degraded.status_code)
                    return degraded
            else:
                _log_prediction_proxy(degraded.status_code)
                return degraded
    if fast:
        timeout = _mindmap_proxy_timeout()
    elif _learning_path(path):
        timeout = _learning_proxy_timeout()
    elif _daily_pick_path(path):
        timeout = _daily_pick_proxy_timeout()
    else:
        timeout = _proxy_timeout()
    fly_ip = _header_ci(request.headers, "fly-client-ip")
    try:
        fetch_kw: Dict[str, Any] = {"query": query, "timeout": timeout}
        if fly_ip:
            fetch_kw["fly_client_ip"] = fly_ip
        resp = await _fetch_worker_http(path, **fetch_kw)
        body = resp.content
        if (
            _daily_pick_path(path)
            and resp.status_code < 400
            and len(body) <= _PAYLOAD_CACHE_MAX_ENTRY_BYTES
        ):
            body = _maybe_web_spotlight_daily_pick(body, query)
        headers = _response_headers_from_worker(resp)
        media_type = headers.get("content-type") or resp.headers.get("content-type") or "application/json"
        _log_prediction_proxy(resp.status_code)
        return Response(
            content=body,
            status_code=resp.status_code,
            media_type=media_type,
            headers={k: v for k, v in headers.items() if k.lower() != "content-type"},
        )
    except Exception as exc:
        logger.warning("worker volume proxy failed %s: %s", path, exc)
        degraded = _proxy_degraded_response(path, query)
        if degraded is not None:
            _log_prediction_proxy(degraded.status_code)
            return degraded
        _log_prediction_proxy(503)
        return JSONResponse(
            status_code=503,
            content={
                "status": "error",
                "error": "worker_volume_proxy_failed",
                "path": path,
            },
        )


async def proxy_post_to_worker(request: Request) -> Response:
    path = _normalize_proxy_path(request.url.path)
    query = request.url.query
    timeout = float(os.environ.get("WORKER_PROXY_POST_TIMEOUT_SECONDS", "120"))
    body = await request.body()
    last_exc: Optional[BaseException] = None
    connect_failed_only = True
    for base in worker_internal_bases():
        url = f"{base}{path}"
        if query:
            url = f"{url}?{query}"
        try:
            resp = await _httpx_post(url, timeout=timeout, content=body, headers=request.headers)
            if _is_web_loop_404(resp):
                last_exc = httpx.HTTPStatusError(
                    "web misroute 404",
                    request=resp.request,
                    response=resp,
                )
                _record_probe_error(last_exc)
                connect_failed_only = False
                continue
            if 200 <= resp.status_code < 300:
                _record_good_base(base)
                _mark_proxy_success()
            elif 400 <= resp.status_code < 500 and resp.status_code != 404:
                _mark_proxy_success()
            out_headers = _response_headers_from_worker(resp)
            media_type = out_headers.get("content-type") or resp.headers.get("content-type") or "application/json"
            return Response(
                content=resp.content,
                status_code=resp.status_code,
                media_type=media_type,
                headers={k: v for k, v in out_headers.items() if k.lower() != "content-type"},
            )
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            last_exc = exc
            logger.debug("worker HTTP POST %s connect failed: %s", url, exc)
            continue
        except Exception as exc:
            last_exc = exc
            connect_failed_only = False
            logger.debug("worker HTTP POST %s failed: %s", url, exc)
            break
    if last_exc is not None and connect_failed_only:
        _mark_proxy_failure()
    logger.warning("worker volume proxy POST failed %s: %s", path, last_exc)
    return JSONResponse(
        status_code=503,
        content={
            "status": "error",
            "error": "worker_volume_proxy_failed",
            "path": path,
        },
    )
