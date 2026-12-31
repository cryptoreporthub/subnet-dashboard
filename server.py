import json
import logging
import os
import atexit
import asyncio
import concurrent.futures
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from internal.app_logging import configure_app_logging
from internal.sentry_setup import init_sentry

init_sentry()
configure_app_logging()

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from starlette.responses import Response as StarletteResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from internal.rate_limit import limit_or_noop, mount_rate_limit, strict_limit
from internal.whales.routes import whales_router
from internal.watchlist.routes import watchlist_router
from internal.portfolio.routes import portfolio_router
from internal.letter.routes import letter_router

logger = logging.getLogger("server")

try:
    from internal.judges.council_routes import council_router

    _COUNCIL_ROUTES = True
except Exception as _council_exc:  # pragma: no cover - defensive import guard
    logger.warning("Council judge routes unavailable: %s", _council_exc)
    _COUNCIL_ROUTES = False

try:
    from internal.learning.routes import learning_router

    _LEARNING_ROUTES = True
except Exception as _learning_exc:  # pragma: no cover - defensive import guard
    logger.warning("Learning loop routes unavailable: %s", _learning_exc)
    _LEARNING_ROUTES = False

try:
    from internal.simivision.routes import simivision_router

    _SIMIVISION_ROUTES = True
except Exception as _simivision_exc:  # pragma: no cover - defensive import guard
    logger.warning("SimiVision routes unavailable: %s", _simivision_exc)
    _SIMIVISION_ROUTES = False

try:
    from internal.ruggers.routes import ruggers_router

    _RUGGERS_ROUTES = True
except Exception as _ruggers_exc:  # pragma: no cover - defensive import guard
    logger.warning("Ruggers watchlist routes unavailable: %s", _ruggers_exc)
    _RUGGERS_ROUTES = False

try:
    from internal.indicators.routes import indicators_router

    _INDICATORS_ROUTES = True
except Exception as _indicators_exc:  # pragma: no cover - defensive import guard
    logger.warning("Indicator routes unavailable: %s", _indicators_exc)
    _INDICATORS_ROUTES = False

try:
    from internal.oracle.routes import oracle_router

    _ORACLE_ROUTES = True
except Exception as _oracle_exc:  # pragma: no cover - defensive import guard
    logger.warning("Oracle routes unavailable: %s", _oracle_exc)
    _ORACLE_ROUTES = False

try:
    from internal.analytics.routes import analytics_router

    _ANALYTICS_ROUTES = True
except Exception as _analytics_exc:  # pragma: no cover - defensive import guard
    logger.warning("Analytics routes unavailable: %s", _analytics_exc)
    _ANALYTICS_ROUTES = False

try:
    from internal.health.routes import health_router

    _HEALTH_ROUTES = True
except Exception as _health_exc:  # pragma: no cover - defensive import guard
    logger.warning("Health routes unavailable: %s", _health_exc)
    _HEALTH_ROUTES = False

try:
    from internal.investigation import investigation_router

    _INVESTIGATION_ROUTES = True
except Exception as _investigation_exc:  # pragma: no cover
    logger.warning("Investigation routes unavailable: %s", _investigation_exc)
    investigation_router = None  # type: ignore[assignment,misc]
    _INVESTIGATION_ROUTES = False

try:
    from internal.share_pages.routes import share_router

    _SHARE_ROUTES = True
except Exception as _share_exc:  # pragma: no cover
    logger.warning("Share page routes unavailable: %s", _share_exc)
    share_router = None  # type: ignore[assignment,misc]
    _SHARE_ROUTES = False

try:
    import restless as _restless_sdk
except ImportError:  # pragma: no cover
    _restless_sdk = None  # type: ignore[assignment,misc]

try:
    from internal.cockpit import cockpit_router

    _COCKPIT_ROUTES = cockpit_router is not None
except Exception as _cockpit_exc:  # pragma: no cover - defensive import guard
    logger.warning("Cockpit routes unavailable: %s", _cockpit_exc)
    cockpit_router = None  # type: ignore[assignment,misc]
    _COCKPIT_ROUTES = False

try:
    from internal.analytics.store_routes import store_router

    _STORE_ROUTES = True
except Exception as _store_exc:  # pragma: no cover - defensive import guard
    logger.warning("Store routes unavailable: %s", _store_exc)
    _STORE_ROUTES = False

try:
    from internal.mindmap import mindmap_graph_router

    _MINDMAP_GRAPH_ROUTES = mindmap_graph_router is not None
except Exception as _mindmap_graph_exc:  # pragma: no cover - defensive import guard
    logger.warning("Mindmap graph routes unavailable: %s", _mindmap_graph_exc)
    mindmap_graph_router = None  # type: ignore[assignment,misc]
    _MINDMAP_GRAPH_ROUTES = False

try:
    from internal.signals import signals_router

    _SIGNALS_ROUTES = True
except Exception as _signals_exc:  # pragma: no cover - defensive import guard
    logger.warning("Signals routes unavailable: %s", _signals_exc)
    signals_router = None  # type: ignore[assignment,misc]
    _SIGNALS_ROUTES = False

try:
    from internal.dev_radar.routes import dev_radar_router

    _DEV_RADAR_ROUTES = True
except Exception as _dev_radar_exc:  # pragma: no cover - defensive import guard
    logger.warning("Dev radar routes unavailable: %s", _dev_radar_exc)
    dev_radar_router = None  # type: ignore[assignment,misc]
    _DEV_RADAR_ROUTES = False

try:
    from internal.conviction_index.routes import conviction_index_router
    from internal.conviction_index import populate_author_reliability

    _CONVICTION_INDEX_ROUTES = True
except Exception as _conviction_idx_exc:  # pragma: no cover - defensive import guard
    logger.warning("Conviction index routes unavailable: %s", _conviction_idx_exc)
    conviction_index_router = None  # type: ignore[assignment,misc]
    _CONVICTION_INDEX_ROUTES = False

# Council pick engine (guarded so a broken/missing engine module can never stop
# the app from booting — the picks endpoints degrade to a safe fallback).
try:
    from fetchers.taomarketcap import get_all_subnets
    from internal.council.state_vector import (
        score_subnet_for_hour,
        score_subnet_for_day,
    )
    from internal.council.hourly_pick import select_hourly_pick
    from internal.council.daily_pick_engine import get_or_create_today_pick

    _PICKS_ENGINE = True
except Exception as _exc:  # pragma: no cover - defensive import guard
    logger.warning("Pick engine unavailable, using fallbacks: %s", _exc)
    _PICKS_ENGINE = False

try:
    from internal.council.weights import effective_weights, load_weights
except Exception:
    def load_weights():  # type: ignore
        return {"quant": 1.0, "hype": 1.0, "dark_horse": 1.0, "technical": 1.0}

    def effective_weights(market_data=None, path=None):  # type: ignore
        return load_weights()


def _council_weight_rebalance_boot() -> None:
    """One-shot rebalance on volume owner (worker or inline volume), not split_v2 web."""
    import time

    time.sleep(18)
    try:
        from internal.learning.ledger_heal import run_rebalance_unless_blocked
        from internal.council.weights import maybe_rebalance_council_weights_on_boot

        run_rebalance_unless_blocked(maybe_rebalance_council_weights_on_boot)
    except Exception as exc:
        logger.debug("council weight rebalance boot skipped: %s", exc)


def _start_council_weight_rebalance_thread() -> threading.Thread | None:
    """Start the boot rebalance thread unless background boot is gated (pytest, DISABLE_BACKGROUND_SCANS)."""
    from internal.run_mode import background_boot_allowed

    if not background_boot_allowed():
        return None
    thread = threading.Thread(
        target=_rss_scoped("web_boot:council-weight-rebalance", _council_weight_rebalance_boot),
        daemon=True,
        name="council-weight-rebalance",
    )
    thread.start()
    return thread


def _registry_name_boot_sync() -> None:
    """ponytail: one-shot ladder→registry name sync on web boot (no cron required)."""
    import time

    time.sleep(12)
    try:
        from internal.freshness import merge_ladder_names_into_registry

        merge_ladder_names_into_registry()
    except Exception as exc:
        logger.debug("registry name boot sync skipped: %s", exc)


def _rss_scoped(name: str, fn):
    """Wrap a boot-thread target with heavy_job_rss start/end lines (#1538)."""

    def _run():
        from internal.process_memory import heavy_job_rss_scope

        with heavy_job_rss_scope(name):
            return fn()

    return _run


@asynccontextmanager
async def _lifespan(app: FastAPI):
    """Boot background workers on web when BACKGROUND_ON_WEB allows; on dedicated worker VM too."""
    from internal.process_memory import log_heavy_job_rss

    log_heavy_job_rss("lifespan_start", "milestone")

    from internal.message_intel.calibration import validate_calibration_config

    validate_calibration_config()

    from internal.ops.readiness_cache import start_readiness_refresher, stop_readiness_refresher

    start_readiness_refresher()

    from internal.run_mode import (
        background_boot_allowed,
        background_on_web,
        is_worker_mode,
        stage2_hop_mode,
        worker_heavy_feeds_enabled,
    )

    try:
        if is_worker_mode():
            if stage2_hop_mode():
                from internal.worker_heartbeat import start_heartbeat_thread, touch_heartbeat

                touch_heartbeat()
                start_heartbeat_thread()
                logger.info("Stage 2 hop worker lifespan — HTTP + heartbeat thread")
                log_heavy_job_rss("lifespan_ready", "milestone")
                yield
                return

            if background_boot_allowed():
                from internal.background_boot import (
                    schedule_summary_bot_worker_watchdog,
                    start_background_workers,
                    stop_background_workers,
                )
                from internal.owner_guard import acquire_or_refuse
                from internal.worker_heartbeat import touch_heartbeat

                if not acquire_or_refuse("server_worker_lifespan"):
                    logger.error(
                        "owner_guard: dedicated worker lifespan BLOCKED — exiting 3"
                    )
                    import sys

                    sys.exit(3)

                heavy = worker_heavy_feeds_enabled()
                start_background_workers(heavy=heavy)
                schedule_summary_bot_worker_watchdog()
                touch_heartbeat()

                def _beat() -> None:
                    import time

                    # Zombie-loop guard: pause heartbeat when the background scheduler
                    # has no live jobs so the Fly supervisor sees a stale heartbeat and
                    # restarts the worker instead of serving a "healthy" signal while
                    # the learning loop is silently frozen (mirrors internal/worker.py).
                    while True:
                        time.sleep(30)
                        try:
                            from internal.job_scheduler import state as _sched_state

                            _st = _sched_state()
                            if not _st.get("running") or int(_st.get("job_count", 0) or 0) <= 0:
                                logger.warning(
                                    "background scheduler unhealthy (%s); heartbeat paused", _st
                                )
                                continue
                            touch_heartbeat()
                        except Exception as exc:
                            logger.debug("worker heartbeat tick failed: %s", exc)

                threading.Thread(target=_beat, daemon=True, name="worker-heartbeat").start()

                # Loop stall guard: watches the score-snapshot producer (owner only) and resolver tick
                # age; exits the worker process when both stay stale so the Fly
                # supervisor restarts it fresh (re-runs start_background_workers).
                try:
                    from internal.loop_stall_guard import start_loop_stall_guard

                    start_loop_stall_guard()
                except Exception as _lsg_exc:
                    logger.warning("loop stall guard failed to start: %s", _lsg_exc)

                # Log resolver readiness for operator diagnosis on startup.
                try:
                    from internal.council.resolver_scheduler import (
                        get_prediction_resolver_scheduler_state,
                    )

                    _rs = get_prediction_resolver_scheduler_state()
                    logger.info(
                        "resolver scheduler boot state: lifecycle=%s running=%s refresh_minutes=%s",
                        _rs.get("lifecycle"),
                        _rs.get("running"),
                        _rs.get("refresh_minutes"),
                    )
                except Exception as _rs_exc:
                    logger.warning("resolver scheduler state unavailable at boot: %s", _rs_exc)

                logger.info("dedicated worker lifespan boot (heavy=%s)", heavy)
                _worker_lifespan_started = True
            else:
                _worker_lifespan_started = False
            log_heavy_job_rss("lifespan_ready", "milestone")
            yield
            if background_boot_allowed() and _worker_lifespan_started:
                from internal.background_boot import stop_background_workers

                stop_background_workers()
            return

        # Never block lifespan on Jinja — Fly health checks fail and edge returns 0 bytes.
        threading.Thread(
            target=_rss_scoped("web_boot:emergency-prime", _prime_emergency_home_html),
            daemon=True,
            name="emergency-prime",
        ).start()
        threading.Thread(
            target=_rss_scoped("web_boot:homepage-warm-boot", lambda: _warm_homepage_cache(None)),
            daemon=True,
            name="homepage-warm-boot",
        ).start()
        threading.Thread(
            target=_rss_scoped("web_boot:registry-name-sync", _registry_name_boot_sync),
            daemon=True,
            name="registry-name-sync",
        ).start()
        _start_council_weight_rebalance_thread()

        if not is_worker_mode():

            def _cache_coverage_audit_boot() -> None:
                try:
                    from internal.council.price_reference import run_startup_cache_coverage_audit

                    run_startup_cache_coverage_audit()
                except Exception as exc:
                    logger.warning("cache coverage audit (web) failed: %s", exc)

            if not (background_on_web() and background_boot_allowed()):
                threading.Thread(
                    target=_rss_scoped("web_boot:cache-coverage-audit", _cache_coverage_audit_boot),
                    daemon=True,
                    name="cache-coverage-audit",
                ).start()

        try:
            from internal.data_volume import needs_worker_volume_proxy

            if needs_worker_volume_proxy():
                from internal.worker_proxy import start_worker_base_discovery

                start_worker_base_discovery()
        except Exception as exc:
            logger.debug("worker base discovery skipped: %s", exc)

        if background_on_web() and background_boot_allowed():
            from internal.background_boot import start_background_workers, stop_background_workers
            from internal.owner_guard import acquire_or_refuse

            _web_background_started = acquire_or_refuse("server_web_background")
            if _web_background_started:
                start_background_workers()
        else:
            _web_background_started = False

        # ponytail: cap default asyncio thread pool — timed-out pick/weighed work can't exhaust all slots
        pool_cap = int(os.environ.get("AIO_WORKER_POOL_SIZE", "4"))
        aio_pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=pool_cap, thread_name_prefix="aio-web"
        )
        asyncio.get_running_loop().set_default_executor(aio_pool)

        log_heavy_job_rss("lifespan_ready", "milestone")
        yield
        if background_on_web() and background_boot_allowed() and _web_background_started:
            from internal.background_boot import stop_background_workers

            stop_background_workers()
        try:
            from internal.http_client import close_async_client

            await close_async_client()
        except Exception:
            pass
        aio_pool.shutdown(wait=False, cancel_futures=True)
    finally:
        stop_readiness_refresher()


app = FastAPI(title="Subnet Dashboard", lifespan=_lifespan)


@app.exception_handler(Exception)
async def _unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    # Uvicorn logs the traceback once when Starlette re-raises; logging here too doubles it (#1672).
    return JSONResponse(
        status_code=500,
        content={"status": "error", "error": "internal_error"},
        headers={"Cache-Control": "no-store"},
    )


try:
    from internal.load_shed import mount_load_shed

    mount_load_shed(app)
except Exception as _load_shed_exc:  # pragma: no cover
    logger.warning("Load shed middleware unavailable: %s", _load_shed_exc)

try:
    from internal.worker_proxy_middleware import WorkerVolumeProxyMiddleware

    app.add_middleware(WorkerVolumeProxyMiddleware)
except Exception as _proxy_exc:  # pragma: no cover
    logger.warning("Worker volume proxy middleware unavailable: %s", _proxy_exc)

_ENABLE_METRICS = os.environ.get("ENABLE_METRICS", "1").strip().lower() not in ("0", "false", "no")
if _ENABLE_METRICS:
    try:
        from prometheusrock import PrometheusMiddleware

        from internal.metrics import metrics_endpoint

        app.add_middleware(
            PrometheusMiddleware,
            app_name="subnet_dashboard",
            remove_labels=["headers"],
            skip_paths=["/metrics", "/health", "/api/health", "/version"],
        )
        app.add_route("/metrics", metrics_endpoint)
    except Exception as exc:
        logger.warning("Prometheus metrics unavailable: %s", exc)

mount_rate_limit(app)


def _write_auth_import_guard(exc: Exception) -> None:
    """Fail closed at startup when write auth cannot load but a token is configured."""
    if os.environ.get("WRITE_API_TOKEN", "").strip():
        raise exc


try:
    from internal.write_auth import check_write_auth

    @app.middleware("http")
    async def _write_auth_middleware(request, call_next):
        denied = check_write_auth(request)
        if denied is not None:
            return denied
        return await call_next(request)
except Exception as _write_auth_exc:  # pragma: no cover
    logger.error("Write auth middleware unavailable: %s", _write_auth_exc)
    _write_auth_import_guard(_write_auth_exc)

app.include_router(whales_router)
app.include_router(watchlist_router)
app.include_router(portfolio_router)
app.include_router(letter_router)
if _COUNCIL_ROUTES:
    app.include_router(council_router)
if _LEARNING_ROUTES:
    app.include_router(learning_router)
if _SIMIVISION_ROUTES:
    app.include_router(simivision_router)
if _RUGGERS_ROUTES:
    app.include_router(ruggers_router)
if _INDICATORS_ROUTES:
    app.include_router(indicators_router)
if _ORACLE_ROUTES:
    app.include_router(oracle_router)
if _ANALYTICS_ROUTES:
    app.include_router(analytics_router)
if _HEALTH_ROUTES:
    app.include_router(health_router)
if _COCKPIT_ROUTES:
    app.include_router(cockpit_router)
if _STORE_ROUTES:
    app.include_router(store_router)
if _MINDMAP_GRAPH_ROUTES:
    app.include_router(mindmap_graph_router)
if _SIGNALS_ROUTES:
    app.include_router(signals_router)
if _DEV_RADAR_ROUTES:
    app.include_router(dev_radar_router)
if _INVESTIGATION_ROUTES:
    app.include_router(investigation_router)
if _SHARE_ROUTES:
    app.include_router(share_router)
if _CONVICTION_INDEX_ROUTES:
    app.include_router(conviction_index_router)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
templates = Jinja2Templates(directory=os.path.join(BASE_DIR, "templates"))


def _jinja_safe_list(value: Any) -> List[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    try:
        return list(value)
    except TypeError:
        return []


def _jinja_shorten(value: Any, places: int = 1) -> str:
    """Compact numeric display for volumes (e.g. 1.2M, 340K)."""
    try:
        n = float(value)
    except (TypeError, ValueError):
        return "—"
    if n >= 1e9:
        return f"{n / 1e9:.{places}f}B"
    if n >= 1e6:
        return f"{n / 1e6:.{places}f}M"
    if n >= 1e3:
        return f"{n / 1e3:.{places}f}K"
    return f"{n:.{places}f}"


templates.env.filters["safe_list"] = _jinja_safe_list
templates.env.filters["shorten"] = _jinja_shorten

from internal.council.publish_gate import is_live_feed, publish_gate_label
from internal.static_version import STATIC_V

from internal.subnets.apy import subnet_apy_percent

templates.env.globals["publish_gate_label"] = publish_gate_label
templates.env.globals["static_v"] = STATIC_V
templates.env.globals["subnet_apy_percent"] = subnet_apy_percent

_static_dir = os.path.join(BASE_DIR, "static")
if os.path.isdir(_static_dir):
    app.mount("/static", StaticFiles(directory=_static_dir), name="static")

# Paths that get a short public cache to keep the dashboard snappy on Fly.io.
_CACHE_PATHS = {
    "/": int(os.environ.get("HOMEPAGE_SHELL_CACHE_SECONDS", "60")),
    "/api/registry": 30,
    "/api/summary": 30,
    "/api/stats": 30,
    "/api/subnets": 300,
    "/api/council": 120,
    "/api/judges": 120,
    "/api/search": 60,
    "/api/learning-metrics": 60,
    "/api/learning/stats": 60,
}


_DASHBOARD_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
    max_workers=max(2, int(os.environ.get("DASHBOARD_WORKER_POOL_SIZE", "4"))),
    thread_name_prefix="dashboard-work",
)
atexit.register(
    _DASHBOARD_EXECUTOR.shutdown, wait=False, cancel_futures=True
)


def load_data(filename):
    if os.path.exists(filename):
        with open(filename, "r") as f:
            return json.load(f)
    return {}


from internal.subnets.feed import load_subnets_source, registry_subnet_rows, subnet_feed_meta as _subnet_feed_meta, subnet_enrichment_status


def _tag_subnet_row(row: Dict[str, Any], feed_meta: Dict[str, Any]) -> Dict[str, Any]:
    """Attach honest source labels to a subnet row."""
    item = dict(row)
    primary = str(item.get("source") or feed_meta.get("source") or "registry").lower()
    if item.get("live") and primary != "blockmachine":
        primary = "blockmachine"
    item["source"] = primary
    sources = item.get("sources")
    if not isinstance(sources, list) or not sources:
        if primary == "blockmachine":
            item["sources"] = list(feed_meta.get("sources") or ["blockmachine"])
        else:
            item["sources"] = [primary]
    return item


def _consensus_map():
    """Build a subnet_id -> consensus decision lookup from the latest soul-map output."""
    soul_map = load_data("data/soul_map.json")
    last_output = soul_map.get("soul_map_state", {}).get("last_selector_output", {})
    decisions = last_output.get("decisions", [])
    return {d["subnet_id"]: d for d in decisions if "subnet_id" in d}


# audit #11: scoped CORS + valid X-Frame-Options (see docs/EXTREME_AUDIT.md #11)
_ALLOWED_ORIGINS = frozenset(
    o.strip()
    for o in os.environ.get("ALLOWED_ORIGINS", "https://subnet-dashboard.fly.dev").split(",")
    if o.strip()
)


_UNCACHEABLE_JSON_STATUSES = ("error", "degraded", "timeout", "unavailable")


def _is_uncacheable_json_bytes(body) -> bool:
    """True when a JSON reply reports a failure, so it must not be publicly cached."""
    try:
        payload = json.loads(body)
    except (TypeError, ValueError, UnicodeDecodeError):
        return False
    if not isinstance(payload, dict):
        return False
    status = payload.get("status")
    if isinstance(status, str) and status.lower() in _UNCACHEABLE_JSON_STATUSES:
        return True
    if payload.get("success") is False:
        return True
    return bool(payload.get("error"))


async def _buffered_body(response) -> bytes:
    body = getattr(response, "body", None)
    if body:
        return body if isinstance(body, (bytes, bytearray)) else bytes(body)
    iterator = getattr(response, "body_iterator", None)
    if iterator is None:
        return b""
    chunks = []
    async for chunk in iterator:
        chunks.append(chunk if isinstance(chunk, (bytes, bytearray)) else bytes(chunk))
    return b"".join(chunks)


def _append_vary(headers, token: str) -> None:
    """Add a token to Vary, keeping existing tokens. Vary: * is left as it is."""
    tokens = [t.strip() for line in headers.getlist("vary") for t in line.split(",") if t.strip()]
    if "*" in tokens:
        return
    seen: set[str] = set()
    merged = []
    for t in [*tokens, token]:
        if t.lower() not in seen:
            seen.add(t.lower())
            merged.append(t)
    headers["Vary"] = ", ".join(merged)


@app.middleware("http")
async def add_cors_headers(request: Request, call_next):
    """Allow dashboard embedding and expose route timing for dashboard waterfalls."""
    started = time.perf_counter()
    response = await call_next(request)
    elapsed_ms = (time.perf_counter() - started) * 1000
    # GET / sets Server-Timing inside index() (handler-only dur for G0 critpath).
    if request.url.path != "/":
        response.headers["Server-Timing"] = f"app;dur={elapsed_ms:.1f}"
    if request.url.path.startswith("/api/"):
        logger.info(
            "dashboard_request path=%s status=%s duration_ms=%.1f",
            request.url.path,
            response.status_code,
            elapsed_ms,
        )
    origin = request.headers.get("origin")
    if origin and origin in _ALLOWED_ORIGINS:
        response.headers["Access-Control-Allow-Origin"] = origin
    if _ALLOWED_ORIGINS:
        _append_vary(response.headers, "Origin")
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    path = request.url.path
    cache_ttl = _CACHE_PATHS.get(path)
    if cache_ttl is None:
        for prefix, ttl in _CACHE_PATHS.items():
            if path.startswith(prefix + "/") or path == prefix:
                cache_ttl = ttl
                break
    if (
        cache_ttl is not None
        and not response.headers.get("cache-control")
        and 200 <= response.status_code < 300
        and request.method in ("GET", "HEAD")
    ):
        content_type = (response.headers.get("content-type") or "").lower()
        # Inspect GET and HEAD JSON bodies alike; HEAD keeps its own Content-Length, 204 has no body.
        if "json" in content_type and response.status_code != 204:
            body = await _buffered_body(response)
            if _is_uncacheable_json_bytes(body):
                response.headers["Cache-Control"] = "no-store"
            else:
                response.headers["Cache-Control"] = f"public, max-age={cache_ttl}"
            rebuilt = StarletteResponse(
                content=body,
                status_code=response.status_code,
                media_type=response.media_type,
                background=getattr(response, "background", None),
            )
            rebuilt.raw_headers = [
                (k, v)
                for k, v in response.raw_headers
                if k.lower() != b"transfer-encoding"
                and not (request.method == "GET" and k.lower() == b"content-length")
            ]
            if request.method == "GET":
                rebuilt.headers["content-length"] = str(len(body))
            response = rebuilt
        else:
            response.headers["Cache-Control"] = f"public, max-age={cache_ttl}"
    elif path.startswith("/static/"):
        if path.endswith((".js", ".css")):
            response.headers["Cache-Control"] = "public, max-age=300, must-revalidate"
        else:
            response.headers["Cache-Control"] = "public, max-age=3600"
    try:
        from internal.security_headers import apply_security_headers

        apply_security_headers(request, response)
    except Exception as exc:  # pragma: no cover
        logger.debug("security headers skipped: %s", exc)
    return response


HOMEPAGE_BUILD_TIMEOUT = int(os.environ.get("HOMEPAGE_BUILD_TIMEOUT", "12"))
HOMEPAGE_SHELL_CACHE_SECONDS = float(os.environ.get("HOMEPAGE_SHELL_CACHE_SECONDS", "45"))
PICK_HANDLER_TIMEOUT = float(os.environ.get("PICK_HANDLER_TIMEOUT_SECONDS", "8"))
# Hydrate GET must not wait on the scoring pool. Sequential prod #1058 burned
# the full 8s PICK_HANDLER_TIMEOUT on a queued/stuck _build.
PICK_READ_TIMEOUT = float(os.environ.get("PICK_READ_TIMEOUT_SECONDS", "0.5"))
_PICK_READ_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
    max_workers=2,
    thread_name_prefix="pick-read",
)
atexit.register(_PICK_READ_EXECUTOR.shutdown, wait=False, cancel_futures=True)
# ponytail: coalesce concurrent hydrates onto one pick-read job (G0 retry storm).
_DAILY_PICK_FLIGHT_LOCK = threading.Lock()
_DAILY_PICK_FLIGHT: Optional[concurrent.futures.Future] = None
_DAILY_PICK_STASH: Dict[str, Any] = {}
SUBNETS_HANDLER_TIMEOUT = float(os.environ.get("SUBNETS_HANDLER_TIMEOUT_SECONDS", "3"))
_SUBNETS_TTL = float(os.environ.get("SUBNETS_CACHE_SECONDS", "30"))
_SUBNETS_LOCK = threading.Lock()
_SUBNETS_CACHE: Dict[str, Any] = {"at": 0.0, "payload": None}
_SUBNETS_BG_LOCK = threading.Lock()
_SUBNETS_BG_REFRESHING = False
_SIMIVISION_TTL = float(os.environ.get("SIMIVISION_CACHE_SECONDS", "60"))
_SIMIVISION_LOCK = threading.Lock()
_SIMIVISION_CACHE: Dict[str, Any] = {"at": 0.0, "payload": None}
_SIMIVISION_HANDLER_TIMEOUT = float(os.environ.get("SIMIVISION_HANDLER_TIMEOUT_SECONDS", "3"))
_SIMIVISION_BG_LOCK = threading.Lock()
_SIMIVISION_BG_REFRESHING = False
_HOUR_PICK_TTL = float(os.environ.get("HOUR_PICK_CACHE_SECONDS", "60"))
_HOUR_PICK_LOCK = threading.Lock()
_HOUR_PICK_CACHE: Dict[str, Any] = {}


def _hour_pick_cache_get(fingerprint: Any) -> Optional[Dict[str, Any]]:
    entry = _HOUR_PICK_CACHE.get("entry")
    if not isinstance(entry, dict):
        return None
    payload = entry.get("payload")
    if (
        isinstance(payload, dict)
        and time.time() - float(entry.get("at") or 0) < _HOUR_PICK_TTL
        and entry.get("fingerprint") == fingerprint
    ):
        return payload
    return None


def _hour_pick_cache_put(payload: Dict[str, Any], fingerprint: Any) -> None:
    _HOUR_PICK_CACHE["entry"] = {
        "payload": payload,
        "fingerprint": fingerprint,
        "at": time.time(),
    }


_PUMP_ALERTS_TTL = float(os.environ.get("PUMP_ALERTS_CACHE_SECONDS", "30"))
_PUMP_ALERTS_LOCK = threading.Lock()
_PUMP_ALERTS_CACHE: Dict[str, Any] = {"at": 0.0, "payload": None}
_WEIGHED_BUILD_LOCK = threading.Lock()
_TOP_PICKS_TTL = float(os.environ.get("TOP_PICKS_CACHE_SECONDS", "45"))
_TOP_PICKS_LOCK = threading.Lock()
_TOP_PICKS_CACHE: Dict[str, Any] = {"at": 0.0, "payload": None}
_TOP_PICKS_BG_LOCK = threading.Lock()
_TOP_PICKS_BG_REFRESHING = False


async def _to_thread_timeout(fn, timeout_s: float, *, label: str, executor=None):
    """Run dashboard work in its bounded pool, never the default request executor."""
    pool = executor if executor is not None else _DASHBOARD_EXECUTOR
    try:
        loop = asyncio.get_running_loop()
        return await asyncio.wait_for(
            loop.run_in_executor(pool, fn),
            timeout=timeout_s,
        )
    except asyncio.TimeoutError:
        logger.warning("%s timed out after %.1fs", label, timeout_s)
        raise


def _daily_pick_stage_timing(stage: str, elapsed_ms: float) -> None:
    """Optional hydrate GET timing. Set DAILY_PICK_STAGE_TIMING=1 — no scoring."""
    if not os.environ.get("DAILY_PICK_STAGE_TIMING"):
        return
    logger.info("daily_pick_stage stage=%s elapsed_ms=%.1f", stage, elapsed_ms)


_DEGRADED_INDEX_CACHE: Dict[str, Any] = {"at": 0.0, "ctx": None}
_HOMEPAGE_HTML_CACHE: Dict[str, Any] = {"at": 0.0, "html": None}
_EMERGENCY_HOME_HTML: str = ""
_HOMEPAGE_WARM_LOCK = threading.Lock()
_HOMEPAGE_WARMING = False
_HOMEPAGE_RENDER_THREAD: Optional[threading.Thread] = None
# ponytail: zero I/O — never block GET / waiting for Jinja or pump ladder lock
_INSTANT_HOME_SHELL = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>SimiVision — Council</title>
<meta name="theme-color" content="#080a10">
<meta property="og:image" content="/static/og-share.png">
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:image" content="/static/og-share.png">
<style>html,body{margin:0;min-height:100%;background:#04060e;color:#e8f0e9;font-family:system-ui,sans-serif}</style>
<script>performance.mark('html-parse')</script>
</head>
<body><p style="padding:1.5rem;font-family:JetBrains Mono,monospace;font-size:14px;color:#8cb39f">Loading council desk…</p>
<p style="margin:12px auto 0;max-width:960px;padding:0 16px 8px;font-size:11px;line-height:1.4;color:#7a9186;text-align:center;">SimiVision calls are scored council output, not financial advice. Do your own research.</p>
<script>setTimeout(function(){location.reload()},4000)</script></body>
</html>"""


class _HomepageStubRequest:
    """Minimal Request stand-in for offline homepage renders."""

    @property
    def base_url(self):
        from starlette.datastructures import URL

        explicit = os.environ.get("APP_BASE_URL", "").strip().rstrip("/")
        return URL((explicit or "http://localhost") + "/")


def _ultra_minimal_index_html() -> str:
    """Guaranteed-cheap SSR when learning/registry I/O is wedged — still paints tribunal hero."""
    from internal.learning.dashboard_context import default_learning_dashboard_context
    from internal.preview.tribunal_hero import build_tribunal_view

    shell = default_learning_dashboard_context()
    ctx = {
        "request": _HomepageStubRequest(),
        "public_base_url": os.environ.get("APP_BASE_URL", "").strip().rstrip("/") or "http://localhost",
        "subnets": [],
        "data_source": "snapshot",
        "degraded": True,
        "static_v": STATIC_V,
        **shell,
        "simivision": {"top": [], "meta": {"count": 0, "source": "ultra-minimal"}},
        "signals": [],
        "alerts": [],
        "signal_summary": {
            "total_subnets": 0,
            "buy_count": 0,
            "sell_count": 0,
            "neutral_count": 0,
            "buy_sell_ratio": 0.0,
            "avg_confidence": 0.0,
        },
        "daily_pick_stage": {},
        "tribunal": build_tribunal_view({}, {}),
        "conviction_band": {"band": None, "reason": "hydrate", "status": "ok"},
        "enrichment_badge": {"status": "pending"},
        "story_strip": {"data_available": False, "reason": "hydrate"},
        "habit_watchlist": {"netuids": []},
        "habit_alerts": {"enabled": False},
        **_quiet_brain_letter_stub(),
        "pump_alerts": {
            "status": "quiet",
            "count": 0,
            "early_count": 0,
            "confirmed_count": 0,
            "alerts": [],
            "desk": True,
            "empty_message": "Loading pump desk…",
        },
        **_message_intel_shell_skeleton(),
    }
    return templates.get_template("index.html").render(ctx)


def _prime_emergency_home_html() -> str:
    """One-time render of the minimal shell — served instantly on cache miss."""
    global _EMERGENCY_HOME_HTML
    if _EMERGENCY_HOME_HTML:
        return _EMERGENCY_HOME_HTML
    try:
        def _build() -> str:
            ctx = _minimal_index_context(_HomepageStubRequest())
            return templates.get_template("index.html").render(ctx)

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            fut = pool.submit(_build)
            _EMERGENCY_HOME_HTML = fut.result(timeout=8.0)
    except Exception as exc:
        logger.warning("emergency home prime failed: %s — ultra-minimal fallback", exc)
        try:
            _EMERGENCY_HOME_HTML = _ultra_minimal_index_html()
        except Exception as exc2:
            logger.warning("ultra-minimal emergency prime failed: %s", exc2)
            return _EMERGENCY_HOME_HTML or _INSTANT_HOME_SHELL
    return _EMERGENCY_HOME_HTML


def _resolve_index_context(request: Request) -> Dict[str, Any]:
    """Try full homepage context; fall back to fast degraded shell on timeout/error.

    Not used on the warm/cache hot path — background warm must stay degraded-only
    so Fly web never wedges on a 12s+ full build (see #851 outage).
    """
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    fut = pool.submit(_build_index_context, request)
    try:
        ctx = fut.result(timeout=HOMEPAGE_BUILD_TIMEOUT)
    except concurrent.futures.TimeoutError:
        logger.warning(
            "homepage context: full build timed out after %ss — degraded fallback",
            HOMEPAGE_BUILD_TIMEOUT,
        )
        pool.shutdown(wait=False, cancel_futures=True)
        return _degraded_index_context(request)
    except Exception as exc:
        logger.warning(
            "homepage context: full build failed (%s) — degraded fallback",
            exc,
        )
        pool.shutdown(wait=False, cancel_futures=True)
        return _degraded_index_context(request)
    else:
        ctx["degraded"] = False
        ctx["public_base_url"] = _public_base_url(request)
        logger.info(
            "homepage context: full build (subnets=%s source=%s)",
            len(ctx.get("subnets") or []),
            ctx.get("data_source"),
        )
        pool.shutdown(wait=True)
        return ctx


def _render_index_html(request: Request) -> str:
    """Fast minimal SSR for warm/cache — hydrate upgrades live APIs in the browser."""
    ctx = _minimal_index_context(request)
    return templates.get_template("index.html").render(ctx)


def _warm_homepage_cache(request: Optional[Request] = None) -> None:
    """Build homepage HTML off the request hot path — minimal shell only (never full/degraded build)."""
    global _HOMEPAGE_WARMING, _EMERGENCY_HOME_HTML, _HOMEPAGE_RENDER_THREAD
    now = time.time()
    cached_html = _HOMEPAGE_HTML_CACHE.get("html")
    if (
        isinstance(cached_html, str)
        and cached_html
        and now - float(_HOMEPAGE_HTML_CACHE.get("at") or 0) < HOMEPAGE_SHELL_CACHE_SECONDS
    ):
        return
    with _HOMEPAGE_WARM_LOCK:
        if _HOMEPAGE_WARMING:
            return
        # Same guard as live_subnets: a timed-out render is still alive.
        if _HOMEPAGE_RENDER_THREAD is not None and _HOMEPAGE_RENDER_THREAD.is_alive():
            return
        _HOMEPAGE_WARMING = True
    t: Optional[threading.Thread] = None
    try:
        req: Any = request if request is not None else _HomepageStubRequest()
        warm_timeout = HOMEPAGE_BUILD_TIMEOUT + 5.0
        html = None
        box: Dict[str, Any] = {}

        def _run() -> None:
            global _HOMEPAGE_WARMING
            try:
                box["html"] = _render_index_html(req)
            except Exception as exc:
                box["exc"] = exc
            finally:
                # The render thread owns the flag. The joiner must not clear it
                # while this thread is still inside _render_index_html.
                with _HOMEPAGE_WARM_LOCK:
                    _HOMEPAGE_WARMING = False

        # ponytail: daemon thread — ThreadPoolExecutor workers are non-daemon;
        # a hung render joined at pytest/CI atexit and cancelled required smoke
        # after "2 passed" (job timeout-minutes=15).
        t = threading.Thread(target=_run, daemon=True, name="homepage-warm-render")
        with _HOMEPAGE_WARM_LOCK:
            _HOMEPAGE_RENDER_THREAD = t
        t.start()
        t.join(timeout=warm_timeout)
        if t.is_alive() or "html" not in box:
            logger.warning(
                "homepage cache warm timed out/failed (%s) — ultra-minimal",
                box.get("exc") or "join_timeout",
            )
            html = _ultra_minimal_index_html()
        else:
            html = box["html"]
        if html and "tribunal-hero" in html:
            _HOMEPAGE_HTML_CACHE["html"] = html
            _HOMEPAGE_HTML_CACHE["at"] = time.time()
            if not _EMERGENCY_HOME_HTML:
                _EMERGENCY_HOME_HTML = html
        else:
            logger.warning("homepage cache warm produced no tribunal markup — discarded")
    except Exception as exc:
        logger.warning("homepage cache warm failed: %s", exc)
    finally:
        with _HOMEPAGE_WARM_LOCK:
            if t is None or not t.is_alive():
                _HOMEPAGE_WARMING = False


def _normalize_registry_subnet(sn: Dict[str, Any]) -> Dict[str, Any]:
    """Registry rows use ``id``; ensure ``netuid`` and canonical name."""
    row = dict(sn)
    if row.get("netuid") is None and row.get("id") is not None:
        row["netuid"] = row["id"]
    try:
        from internal.subnet_names import enrich_subnet_row

        return enrich_subnet_row(row)
    except Exception:
        name = str(row.get("name") or "")
        if name.lower() in ("deprecated", "unknown", "none", ""):
            row["name"] = f"SN{row.get('netuid', row.get('id', '?'))}"
        return row


def _quiet_brain_letter_stub() -> Dict[str, Any]:
    """Instant Quiet SSR — hydrate fills via /api/letter/brain."""
    return {
        "brain_letter": {
            "status": "quiet",
            "empty": True,
            "date": None,
            "outlook": "No sized call this window — watching the desk into resolve.",
        }
    }


def _safe_brain_letter_context(*, timeout_s: float = 1.5) -> Dict[str, Any]:
    """Timeboxed letter SSR — never block GET / past timeout_s."""
    import concurrent.futures

    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    try:
        from internal.letter.brain_letter import build_brain_letter

        fut = pool.submit(build_brain_letter)
        return {"brain_letter": fut.result(timeout=timeout_s)}
    except Exception as exc:
        logger.warning("brain letter context skipped: %s", exc)
        return _quiet_brain_letter_stub()
    finally:
        # wait=False: timed-out builder must not hold the request open
        pool.shutdown(wait=False, cancel_futures=True)


def _safe_mindmap_graph_context(*, timeout_s: float = 2.0) -> Dict[str, Any]:
    """Timeboxed mindmap SSR — split_v2 web proxies one fast flycast attempt."""
    import time as _time

    branch = "local"
    started = _time.monotonic()
    try:
        from internal.data_volume import needs_worker_volume_proxy

        if needs_worker_volume_proxy():
            branch = "proxy"
            from internal.worker_proxy import fetch_worker_json_sync

            graph = fetch_worker_json_sync("/api/mindmap/graph", timeout=timeout_s)
            if isinstance(graph, dict) and graph.get("status") != "error":
                return {"mindmap_graph": graph}
            logger.warning(
                "mindmap graph context skipped after %.0fms (%s): worker payload status=%s",
                (_time.monotonic() - started) * 1000,
                branch,
                graph.get("status") if isinstance(graph, dict) else type(graph).__name__,
            )
            return {}
        from internal.mindmap.graph import get_mindmap_graph

        return {"mindmap_graph": get_mindmap_graph()}
    except Exception as exc:
        logger.warning(
            "mindmap graph context skipped after %.0fms (%s): %s",
            (_time.monotonic() - started) * 1000,
            branch,
            exc,
            exc_info=True,
        )
        return {}


def _read_shell_daily_pick() -> Dict[str, Any]:
    """Lite pick from local JSON — instant SSR, no scoring or live feeds."""
    try:
        from internal.council.daily_pick_engine import get_today_pick_readonly

        existing = get_today_pick_readonly()
        if existing.get("pending"):
            return {}
        return _enrich_daily_pick_payload_lite(dict(existing))
    except Exception as exc:
        logger.warning("shell daily pick read failed: %s", exc)
        return {}


def _today_daily_pick_for_board() -> Optional[Dict[str, Any]]:
    """Today's pick for weighing/hero context — local file, then worker cache."""
    pick = _read_shell_daily_pick()
    if isinstance(pick, dict) and pick:
        return pick
    try:
        from internal.council.daily_pick_engine import (
            is_servable_today_pick,
            strip_nested_pick_unless_published_action,
        )
        from internal.worker_proxy import get_last_good_payload

        cached = get_last_good_payload("/api/daily-pick")
        if isinstance(cached, dict) and is_servable_today_pick(cached):
            return _enrich_daily_pick_payload_lite(strip_nested_pick_unless_published_action(cached))
    except Exception as exc:
        logger.warning("daily pick board context cache skipped: %s", exc)
    return pick if pick else None


def _registry_shell_subnets() -> List[Dict[str, Any]]:
    """Registry-first rows with a bounded live fallback for the homepage shell.

    A missing local registry still gets a short, bounded live-feed attempt so a
    fresh volume keeps subnet context.
    """
    from internal.subnet_names import enrich_subnet_rows
    from internal.subnets.tradable import tradable_subnets

    local_registry = load_data("config/registry.json")
    rows = list(local_registry.values()) if isinstance(local_registry, dict) else []
    if not rows:
        try:
            rows = load_subnets_source(timeout=2.0)
        except Exception as exc:
            logger.debug("homepage shell live subnet fallback failed: %s", exc)
            rows = []
    subnets = enrich_subnet_rows(tradable_subnets(rows))
    return subnets


def _shell_pump_and_picks(
    subnets: List[Dict[str, Any]],
    *,
    include_picks: bool,
) -> Dict[str, Any]:
    """File-backed pump desk + optional horizon picks for SSR (B0-0 quiet shell)."""
    out: Dict[str, Any] = {}
    try:
        out.update(_pump_alerts_context(subnets))
    except Exception as exc:
        logger.warning("shell pump context skipped: %s", exc)
        out["pump_alerts"] = {
            "status": "quiet",
            "count": 0,
            "alerts": [],
            "empty_message": (
                "Quiet — no lead or confirmed motion right now. "
                "Early heat on today's pick stays on the dossier chip when flow warms."
            ),
        }
    if include_picks:
        try:
            from internal.learning.dashboard_context import _pick_sections

            picks = _pick_sections(
                subnets, _market_context_with_weights(subnets), feed_source="registry"
            )
            out["hour_picks"] = picks.get("hour_picks") or []
            out["day_picks"] = picks.get("day_picks") or []
        except Exception as exc:
            logger.warning("shell picks context skipped: %s", exc)
    return out


def _integrations_strip_ssr() -> Dict[str, Any]:
    """Static integration rows for SSR skeleton — JS poll upgrades live status."""
    from internal.integrations.status import INTEGRATIONS

    return {
        "integrations_strip": {
            "integrations": [{**spec, "status": "checking"} for spec in INTEGRATIONS],
            "connected_count": 0,
            "integration_total": len(INTEGRATIONS),
            "ssr_skeleton": True,
        }
    }


def _fast_home_hero_context(
    trust_banner: Optional[Dict[str, Any]] = None,
    learning_metrics: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Cheap hero keys for degraded GET / — local pick read, hydrate upgrades live."""
    from internal.analytics.home_habit import (
        conviction_alerts_snapshot,
        watchlist_snapshot,
    )
    from internal.preview.tribunal_hero import build_tribunal_view

    tb = trust_banner if isinstance(trust_banner, dict) else {}
    lm = learning_metrics if isinstance(learning_metrics, dict) else {}
    pick_payload = _read_shell_daily_pick()
    judge_weights = lm.get("judge_weights")
    if not judge_weights:
        try:
            from internal.learning.routes import _judge_weights_for_snapshot

            judge_weights = _judge_weights_for_snapshot()
        except Exception:
            judge_weights = {}
    ctx = {
        "daily_pick_stage": pick_payload,
        "conviction_band": {"band": None, "reason": "hydrate", "status": "ok"},
        "enrichment_badge": {"status": "pending"},
        "story_strip": {
            "data_available": False,
            "reason": "hydrate",
            "items": [],
            "stats": {"correct": 0, "wrong": 0},
        },
        "habit_watchlist": watchlist_snapshot(),
        "habit_alerts": conviction_alerts_snapshot(),
        "hybrid_trust": {
            "status": "ok",
            "ready": bool(tb.get("ready")),
            "n": tb.get("graded") or 0,
            "min_sample": 30,
            "accuracy": tb.get("accuracy"),
            "correct": tb.get("correct"),
            "wrong": tb.get("wrong"),
        },
        "trust_banner": tb,
        "tribunal": build_tribunal_view(
            pick_payload if isinstance(pick_payload, dict) else {},
            {
                "judge_weights": judge_weights or {},
                "trust_banner": tb,
                "judge_last5": lm.get("judge_last5"),
                "council_last5": lm.get("council_last5"),
                "judge_weight_deltas": lm.get("judge_weight_deltas") or {},
            },
        ),
    }
    try:
        from internal.analytics.soul_weights_chip import soul_weights_chip_context

        ctx.update(soul_weights_chip_context())
    except Exception:
        ctx["soul_weights_chip"] = None
    try:
        from internal.learning.story_path import build_story_path

        if isinstance(pick_payload, dict) and pick_payload:
            ctx["story_path"] = build_story_path(pick_payload)
    except Exception:
        ctx["story_path"] = {"data_available": False, "steps": []}
    ctx.update(_integrations_strip_ssr())
    return ctx


def _simivision_weighing_rows_cached(max_age_s: float = 120.0) -> List[Dict[str, Any]]:
    """Shaped weighing rows when SimiVision cache is warm — matches the UI table."""
    import time

    try:
        with _SIMIVISION_LOCK:
            cached = _SIMIVISION_CACHE.get("payload")
            at = float(_SIMIVISION_CACHE.get("at") or 0)
        if not isinstance(cached, dict) or (time.time() - at) > max_age_s:
            return []
        data = cached.get("data") if isinstance(cached.get("data"), dict) else cached
        top = data.get("top") if isinstance(data, dict) else None
        return list(top) if isinstance(top, list) else []
    except Exception:
        return []


def _enrich_daily_pick_payload_lite(
    pick_payload: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Fast read path for GET /api/daily-pick — no subnet scoring or live feeds."""
    if not isinstance(pick_payload, dict):
        return {}
    from internal.learning.dpick_copy import attach_brief_to_daily_pick
    from internal.learning.dpick_pump import attach_pump_chip_to_daily_pick
    from internal.learning.dpick_temporal import attach_temporal_to_daily_pick
    from internal.subnet_names import refresh_daily_pick_names

    out = refresh_daily_pick_names(pick_payload)
    out = attach_temporal_to_daily_pick(out)
    out = attach_brief_to_daily_pick(out)
    from internal.preview.tribunal_hero import (
        attach_focus_judge_scores_to_daily_pick,
        attach_judge_scores_to_daily_pick,
        enrich_active_subnet_fields,
    )

    out = enrich_active_subnet_fields(out)
    from internal.run_mode import is_worker_mode

    # Worker serves the stored pick fast; web applies spotlight after proxy fetch.
    if not is_worker_mode():
        from internal.learning.dpick_spotlight import enrich_daily_pick_spotlight_for_web

        out = enrich_daily_pick_spotlight_for_web(out)
    out = attach_judge_scores_to_daily_pick(out)
    out = attach_focus_judge_scores_to_daily_pick(out)
    if "shortlist" not in out:
        out["shortlist"] = []
    if not isinstance(out.get("horizon_views"), dict):
        out["horizon_views"] = {"default": "24h", "anchor": "24h", "chips": [], "views": {}}
        out["horizon_active"] = "24h"
    return attach_pump_chip_to_daily_pick(out, [])


def _attach_daily_pick_meta(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Hydrate monotonicity + footer honesty keys for GET /api/daily-pick."""
    if not isinstance(payload, dict):
        return {}
    from internal.data_volume import needs_worker_volume_proxy

    out = dict(payload)
    generated_at = out.get("generated_at") or out.get("timestamp_utc")
    if generated_at and not out.get("generated_at"):
        out["generated_at"] = generated_at
    meta = dict(out.get("_meta") or {})
    meta.setdefault("generated_at", generated_at)
    meta.setdefault("data_source", "volume" if needs_worker_volume_proxy() else "local")
    meta.setdefault("stale", str(out.get("status") or "ok").lower() in ("timeout", "error"))
    out["_meta"] = meta
    return out


def _enrich_daily_pick_payload(
    pick_payload: Optional[Dict[str, Any]],
    subnets: List[Dict[str, Any]],
    market_context: Dict[str, Any],
    feed_source: Optional[str] = None,
) -> Dict[str, Any]:
    """Names, shortlist, temporal, horizon, K3-7 brief, and K3-7b pump chip."""
    if not isinstance(pick_payload, dict):
        return {}
    from internal.learning.dpick_copy import attach_brief_to_daily_pick
    from internal.learning.dpick_horizon import attach_horizon_views_to_daily_pick
    from internal.learning.dpick_pump import attach_pump_chip_to_daily_pick
    from internal.learning.dpick_shortlist import attach_shortlist_to_daily_pick
    from internal.learning.dpick_temporal import attach_temporal_to_daily_pick
    from internal.subnet_names import refresh_daily_pick_names

    out = refresh_daily_pick_names(pick_payload)
    out = attach_shortlist_to_daily_pick(out, subnets, market_context)
    out = attach_temporal_to_daily_pick(out)
    out = attach_horizon_views_to_daily_pick(out, subnets, market_context, feed_source=feed_source)
    out = attach_brief_to_daily_pick(out)
    from internal.learning.dpick_spotlight import attach_hero_spotlight_candidate

    out = attach_hero_spotlight_candidate(out, subnets, market_context=market_context)
    return attach_pump_chip_to_daily_pick(out, subnets)


def _home_hero_context(subnets: List[Dict[str, Any]]) -> Dict[str, Any]:
    """U1 hero keys for GET / (fast shell + hydrate)."""
    from internal.analytics.home_habit import (
        conviction_alerts_snapshot,
        hybrid_trust_snapshot,
        watchlist_snapshot,
    )
    from internal.analytics.root_context import (
        _safe_conviction_band,
        _safe_enrichment_badge,
        _safe_story_strip,
        _safe_trust_banner,
    )

    pick_payload: Optional[Dict[str, Any]] = None
    pick_netuid: Optional[int] = None
    try:
        pick_payload = _read_shell_daily_pick()
        if isinstance(pick_payload, dict) and pick_payload:
            pick_netuid = _pick_netuid_from_daily_payload(pick_payload)
        else:
            pick_payload = {}
    except Exception as exc:
        logger.warning("home hero context failed: %s", exc)
        pick_payload = {}
    story_path: Dict[str, Any] = {}
    try:
        from internal.learning.story_path import build_story_path

        if isinstance(pick_payload, dict) and pick_payload:
            story_path = build_story_path(pick_payload)
    except Exception as exc:
        logger.warning("story path context failed: %s", exc)
    hero = {
        "daily_pick_stage": pick_payload if isinstance(pick_payload, dict) else {},
        "conviction_band": _safe_conviction_band(pick_payload),
        "enrichment_badge": _safe_enrichment_badge(pick_netuid),
        "story_strip": _safe_story_strip(),
        "habit_watchlist": watchlist_snapshot(),
        "habit_alerts": conviction_alerts_snapshot(),
        "hybrid_trust": hybrid_trust_snapshot(),
        "trust_banner": _safe_trust_banner(),
        "story_path": story_path,
    }
    hero.update(_safe_brain_letter_context())
    try:
        from internal.analytics.soul_weights_chip import soul_weights_chip_context

        hero.update(soul_weights_chip_context())
    except Exception:
        hero["soul_weights_chip"] = None
    hero.update(_integrations_strip_ssr())
    try:
        from internal.learning.routes import _judge_weights_for_snapshot
        from internal.preview.tribunal_hero import build_tribunal_view

        hero["tribunal"] = build_tribunal_view(
            pick_payload if isinstance(pick_payload, dict) else {},
            {
                "judge_weights": _judge_weights_for_snapshot(),
                "trust_banner": hero.get("trust_banner") or {},
            },
        )
    except Exception as exc:
        logger.warning("tribunal hero context failed: %s", exc)
        from internal.preview.tribunal_hero import build_tribunal_view

        hero["tribunal"] = build_tribunal_view(
            pick_payload if isinstance(pick_payload, dict) else {},
            {"judge_weights": {}, "trust_banner": hero.get("trust_banner") or {}},
        )
    return hero


def _public_base_url(request: Request) -> str:
    """Canonical public URL (APP_BASE_URL override, else request host)."""
    explicit = os.environ.get("APP_BASE_URL", "").strip().rstrip("/")
    if explicit:
        return explicit
    return str(request.base_url).rstrip("/")


def _pump_alerts_context(subnets: List[Dict[str, Any]]) -> Dict[str, Any]:
    try:
        from internal.pump.desk_payload import load_pump_alerts_desk_payload

        return {"pump_alerts": load_pump_alerts_desk_payload(subnets)}
    except Exception as exc:
        logger.warning("pump alerts context failed: %s", exc)
        return {
            "pump_alerts": {
                "status": "unavailable",
                "count": 0,
                "alerts": [],
                "empty_message": (
                    "No names in PUMPING right now. Early heat stays on the dossier chip when the lead is warming."
                ),
                "error": str(exc),
            }
        }


def _simileads_context(
    subnets: List[Dict[str, Any]], simivision: Optional[Dict[str, Any]]
) -> Dict[str, Any]:
    try:
        from internal.analytics.simileads import build_simileads_rows

        top = simivision.get("top") if isinstance(simivision, dict) else []
        return {"simileads_rows": build_simileads_rows(subnets, top)}
    except Exception as exc:
        logger.warning("simileads context failed: %s", exc)
        return {"simileads_rows": []}


def _degraded_index_context(request: Request) -> Dict[str, Any]:
    """Fast shell — registry subnets + local learning state; hydrate upgrades live APIs."""
    now = time.time()
    cached = _DEGRADED_INDEX_CACHE.get("ctx")
    if isinstance(cached, dict) and now - float(_DEGRADED_INDEX_CACHE.get("at") or 0) < HOMEPAGE_SHELL_CACHE_SECONDS:
        ctx = dict(cached)
        ctx["request"] = request
        ctx["public_base_url"] = _public_base_url(request)
        return ctx

    from internal.learning.dashboard_context import fast_shell_dashboard_context

    shell_subnets = _registry_shell_subnets()
    shell_learning = fast_shell_dashboard_context()
    simivision_data = _safe_simivision_payload(
        subnets=shell_subnets, source="registry-fallback"
    ).get("data", {"top": [], "meta": {"count": len(shell_subnets), "source": "registry-fallback"}})
    trust_banner = (shell_learning.get("learning_metrics") or {}).get("trust_banner") or {}
    ctx = {
        "request": request,
        "public_base_url": _public_base_url(request),
        "subnets": [],  # empty market SSR — hydrate owns the warehouse
        "data_source": "snapshot",
        "degraded": True,
        **shell_learning,
        "simivision": simivision_data,
        "signals": [],
        "alerts": [],
        "signal_summary": {
            "total_subnets": 0,
            "buy_count": 0,
            "sell_count": 0,
            "neutral_count": 0,
            "buy_sell_ratio": 0.0,
            "avg_confidence": 0.0,
        },
    }
    ctx.update(
        _fast_home_hero_context(
            trust_banner,
            shell_learning.get("learning_metrics"),
        )
    )
    ctx.update(_safe_brain_letter_context(timeout_s=2.0))
    ctx.update(_safe_mindmap_graph_context(timeout_s=2.0))
    ctx.update(_shell_pump_and_picks(shell_subnets, include_picks=True))
    ctx.update(_simileads_context(shell_subnets, simivision_data))
    ctx.update(_message_intel_shell_context(shell_subnets, fast=True))
    stash = {k: v for k, v in ctx.items() if k != "request"}
    _DEGRADED_INDEX_CACHE["at"] = now
    _DEGRADED_INDEX_CACHE["ctx"] = stash
    return ctx


def _message_intel_shell_skeleton() -> Dict[str, Any]:
    """Instant message-intel placeholder — hydrate fills live feed."""
    return {
        "message_intel": {
            "messages": [],
            "meta": {"total_messages": 0, "ok": False},
            "sources": {},
            "summary": {},
        }
    }


def _message_intel_shell_context(
    subnets: Optional[List[Dict[str, Any]]] = None,
    *,
    fast: bool = False,
) -> Dict[str, Any]:
    """Summers desk SSR for degraded/emergency homepage shells (worker proxy on split_v2)."""
    if fast:
        return _message_intel_shell_skeleton()
    try:
        from internal.data_volume import needs_worker_volume_proxy

        if needs_worker_volume_proxy():
            from internal.worker_proxy import fetch_worker_json_sync

            listed = fetch_worker_json_sync("/api/message-intel?limit=8")
            return {
                "message_intel": {
                    "messages": listed.get("messages") or [],
                    "meta": listed.get("meta") or {},
                    "sources": listed.get("sources") or {},
                    "summary": {},
                }
            }
        from internal.message_intel.context import build_message_intel_context

        return build_message_intel_context(subnets or [], limit=8)
    except Exception as exc:
        logger.debug("message_intel shell context unavailable: %s", exc)
        return _message_intel_shell_skeleton()


def _minimal_index_context(request: Request) -> Dict[str, Any]:
    """Emergency shell when homepage build exceeds HOMEPAGE_BUILD_TIMEOUT.

    Must stay instant — no letter build, no pick scoring. Blank-screen root cause
    on Fly is 0-byte proxy timeout when this path also hangs.
    """
    from internal.learning.dashboard_context import fast_shell_dashboard_context

    shell_learning = fast_shell_dashboard_context()
    trust_banner = (shell_learning.get("learning_metrics") or {}).get("trust_banner") or {}
    shell_subnets = _registry_shell_subnets()
    ctx = {
        "request": request,
        "public_base_url": _public_base_url(request),
        "subnets": [],
        "data_source": "snapshot",
        "degraded": True,
        **shell_learning,
        "simivision": {"top": [], "meta": {"count": 0, "source": "timeout-fallback"}},
        "signals": [],
        "alerts": [],
        "signal_summary": {
            "total_subnets": 0,
            "buy_count": 0,
            "sell_count": 0,
            "neutral_count": 0,
            "buy_sell_ratio": 0.0,
            "avg_confidence": 0.0,
        },
        **_fast_home_hero_context(
            trust_banner,
            shell_learning.get("learning_metrics"),
        ),
        **_quiet_brain_letter_stub(),
        "pump_alerts": {
            "status": "quiet",
            "count": 0,
            "early_count": 0,
            "confirmed_count": 0,
            "alerts": [],
            "desk": True,
            "empty_message": "Loading pump desk…",
        },
    }
    ctx.update(_message_intel_shell_context(shell_subnets, fast=True))
    return ctx


def _build_index_context(request: Request) -> Dict[str, Any]:
    subnets, source = _display_subnets()
    publish_subnets, publish_source = _get_subnets_with_source()
    market_context = {"tao_change_24h": _market_mood_proxy(subnets)}

    # --- Agent A slice 12a: learning/council/freshness dashboard context ---
    learning_ctx = {}
    try:
        from internal.learning.dashboard_context import (
            build_learning_dashboard_context,
            default_learning_dashboard_context,
        )

        learning_ctx = build_learning_dashboard_context(
            subnets,
            market_context,
            feed_source=source,
            hour_pick_subnets=publish_subnets,
            hour_pick_feed_source=publish_source,
        )
    except Exception as exc:
        logger.warning("slice 12a learning dashboard context failed: %s", exc)
        from internal.learning.dashboard_context import default_learning_dashboard_context

        learning_ctx = default_learning_dashboard_context()

    context = {
        "request": request,
        "subnets": subnets,
        "data_source": source,
        **learning_ctx,
    }

    # slice 12b — Agent B root context (owned modules only)
    try:
        from internal.analytics.root_context import build_agent_b_root_context

        context.update(_home_hero_context(subnets))
        context.update(
            build_agent_b_root_context(
                subnets=subnets,
                data_source=source,
                pick_netuid=_pick_netuid_from_daily_payload(context.get("daily_pick_stage")),
                daily_pick_payload=context.get("daily_pick_stage"),
            )
        )
    except Exception as exc:
        logger.warning("Agent B root context unavailable: %s", exc)

    try:
        from internal.analytics.cockpit_render import load_cockpit_sections

        context["cockpit_sections"] = load_cockpit_sections()
    except Exception as exc:
        logger.warning("Cockpit sections unavailable: %s", exc)

    try:
        context["simivision"] = _safe_simivision_payload(
            subnets=subnets,
            source=source,
            daily_pick=context.get("daily_pick_stage")
            if isinstance(context.get("daily_pick_stage"), dict)
            else None,
            market_context=market_context,
        ).get("data", {})
    except Exception as exc:
        logger.warning("SimiVision context unavailable: %s", exc)
        context["simivision"] = {"top": [], "meta": {"count": 0}}

    try:
        from internal.message_intel.context import build_message_intel_context

        context.update(
            build_message_intel_context(
                subnets,
                pick_netuid=_pick_netuid_from_daily_payload(context.get("daily_pick_stage")),
            )
        )
    except Exception as exc:
        logger.warning("Message intel context unavailable: %s", exc)

    # Phase L — signals/alerts Jinja context (server.py glue only)
    try:
        from internal.signals.context import build_signals_context

        context.update(build_signals_context(refresh=False))
    except Exception as exc:
        logger.warning("Signals context unavailable: %s", exc)

    # Phase O — signal hub Jinja context (server.py glue only)
    try:
        from internal.signal_hub.context import build_signal_hub_context

        context.update(build_signal_hub_context())
    except Exception as exc:
        logger.warning("Signal hub context unavailable: %s", exc)

    context.update(_pump_alerts_context(subnets))
    context.update(_simileads_context(subnets, context.get("simivision")))
    context.update(_safe_mindmap_graph_context(timeout_s=2.0))

    return context


def _homepage_shell_is_warm() -> bool:
    """True when the in-process shell is fresh enough to advertise a public TTL."""
    now = time.time()
    cached_html = _HOMEPAGE_HTML_CACHE.get("html")
    return bool(
        isinstance(cached_html, str)
        and cached_html
        and now - float(_HOMEPAGE_HTML_CACHE.get("at") or 0) < HOMEPAGE_SHELL_CACHE_SECONDS
    )


def _bailout_homepage_html() -> Optional[str]:
    """HTML for ASGI bailout — never block; cold cache returns emergency shell."""
    now = time.time()
    cached_html = _HOMEPAGE_HTML_CACHE.get("html")
    if (
        isinstance(cached_html, str)
        and cached_html
        and now - float(_HOMEPAGE_HTML_CACHE.get("at") or 0) < HOMEPAGE_SHELL_CACHE_SECONDS
    ):
        return cached_html
    _schedule_homepage_warm(None)
    if _EMERGENCY_HOME_HTML:
        return _EMERGENCY_HOME_HTML
    # ponytail: never sync-prime here — blocks the ASGI loop and wedges /health (Fly 36s 503).
    threading.Thread(
        target=_prime_emergency_home_html,
        daemon=True,
        name="bailout-emergency-prime",
    ).start()
    return _INSTANT_HOME_SHELL


def _schedule_homepage_warm(request: Optional[Request] = None) -> None:
    """Fire-and-forget warm — must not block GET / (TestClient runs BackgroundTasks inline)."""
    threading.Thread(
        target=_warm_homepage_cache,
        args=(request,),
        daemon=True,
        name="homepage-warm",
    ).start()


def _index_server_timing_header(started: float) -> dict[str, str]:
    elapsed_ms = (time.perf_counter() - started) * 1000
    return {"Server-Timing": f"app;dur={elapsed_ms:.1f}"}


@app.get("/")
async def index(request: Request):
    """Instant shell on cache miss — never block the Starlette thread pool on Jinja."""
    from fastapi.responses import HTMLResponse

    started = time.perf_counter()
    now = time.time()
    cached_html = _HOMEPAGE_HTML_CACHE.get("html")
    if (
        isinstance(cached_html, str)
        and cached_html
        and now - float(_HOMEPAGE_HTML_CACHE.get("at") or 0) < HOMEPAGE_SHELL_CACHE_SECONDS
    ):
        return HTMLResponse(cached_html, headers=_index_server_timing_header(started))

    _schedule_homepage_warm(request)
    if _EMERGENCY_HOME_HTML:
        html = _EMERGENCY_HOME_HTML
    else:
        threading.Thread(
            target=_prime_emergency_home_html,
            daemon=True,
            name="emergency-prime-on-demand",
        ).start()
        try:
            # Keep the first paint useful even while the richer cache warms:
            # this local fallback contains the same DOM and hydration scripts
            # as the normal page, but does not wait on live providers.
            html = _ultra_minimal_index_html()
        except Exception as exc:
            logger.warning("ultra-minimal cold homepage render failed: %s", exc)
            html = _INSTANT_HOME_SHELL
    return HTMLResponse(
        html,
        headers={
            "Cache-Control": "no-store, max-age=0",
            **_index_server_timing_header(started),
        },
    )


@app.get("/api/daily-rotation")
def daily_rotation():
    """Return the latest daily rotation decisions plus live recommendations."""
    from internal.council.mindmap_bridge import MindmapBridge

    soul_map = load_data("data/soul_map.json")
    last_output = soul_map.get("soul_map_state", {}).get("last_selector_output", {})
    recs = MindmapBridge().get_brain_recommendations()
    return {
        "status": "success",
        "data": {
            "date": last_output.get("date"),
            "decisions": last_output.get("decisions", []),
            "recommendations": recs.get("recommendations", {}),
            "source": recs.get("source"),
            "data_available": recs.get("data_available"),
            "updated_at": soul_map.get("soul_map_state", {}).get("updated_at"),
        },
    }


@app.get("/api/registry")
def get_registry():
    from internal.subnet_names import enrich_subnet_row

    data = load_data("config/registry.json")
    if not data:
        try:
            live_rows = load_subnets_source(timeout=4.0)
            data = {
                str(row.get("id", row.get("netuid"))): row
                for row in live_rows
                if isinstance(row, dict)
                and row.get("id", row.get("netuid")) is not None
            }
        except Exception:
            data = {}
    consensus = _consensus_map()
    enriched = {}
    for key, value in data.items():
        item = enrich_subnet_row(dict(value))
        subnet_id = item.get("id", int(key))
        item.setdefault("id", subnet_id)
        item.setdefault("netuid", subnet_id)
        decision = consensus.get(subnet_id)
        if decision:
            item["consensus"] = {
                "score": decision.get("consensus_score"),
                "recommended_action": decision.get("recommended_action"),
                "expert_breakdown": decision.get("expert_breakdown"),
            }
        enriched[key] = item
    return enriched


@app.get("/api/subnets")
async def list_subnets(request: Request):
    """List subnets with optional filtering, sorting, and pagination."""

    def _kick_subnets_background_refresh() -> None:
        global _SUBNETS_BG_REFRESHING
        with _SUBNETS_BG_LOCK:
            if _SUBNETS_BG_REFRESHING:
                return
            _SUBNETS_BG_REFRESHING = True

        def _run() -> None:
            global _SUBNETS_BG_REFRESHING
            try:
                if not _SUBNETS_LOCK.acquire(blocking=False):
                    return
                try:
                    base = _list_subnets_base_rows()
                    _SUBNETS_CACHE["payload"] = base
                    _SUBNETS_CACHE["at"] = time.time()
                finally:
                    _SUBNETS_LOCK.release()
            except Exception as exc:
                logger.warning("subnets background refresh failed: %s", exc)
            finally:
                with _SUBNETS_BG_LOCK:
                    _SUBNETS_BG_REFRESHING = False

        threading.Thread(target=_run, name="subnets-cache-refresh", daemon=True).start()

    def _build():
        now = time.time()
        cached = _SUBNETS_CACHE.get("payload")
        if isinstance(cached, dict) and isinstance(cached.get("items"), list):
            if now - float(_SUBNETS_CACHE.get("at") or 0) < _SUBNETS_TTL:
                return _apply_subnets_query(cached, request)
            _kick_subnets_background_refresh()
            return _apply_subnets_query(cached, request)
        if not _SUBNETS_LOCK.acquire(blocking=False):
            if isinstance(cached, dict) and isinstance(cached.get("items"), list):
                return _apply_subnets_query(cached, request)
            return _list_subnets_registry_fallback(request)
        try:
            now = time.time()
            cached = _SUBNETS_CACHE.get("payload")
            if (
                isinstance(cached, dict)
                and isinstance(cached.get("items"), list)
                and now - float(_SUBNETS_CACHE.get("at") or 0) < _SUBNETS_TTL
            ):
                return _apply_subnets_query(cached, request)
            base = _list_subnets_base_rows()
            _SUBNETS_CACHE["payload"] = base
            _SUBNETS_CACHE["at"] = time.time()
            return _apply_subnets_query(base, request)
        finally:
            _SUBNETS_LOCK.release()

    try:
        return await _to_thread_timeout(_build, SUBNETS_HANDLER_TIMEOUT, label="subnets")
    except asyncio.TimeoutError:
        cached = _SUBNETS_CACHE.get("payload")
        if isinstance(cached, dict) and isinstance(cached.get("items"), list):
            return _apply_subnets_query(cached, request, status="timeout")
        return _list_subnets_registry_fallback(request, status="timeout")


def _list_subnets_base_rows() -> Dict[str, Any]:
    """Unfiltered enriched rows for /api/subnets cache (query applied per request)."""
    from internal.subnet_names import enrich_subnet_row
    from internal.subnet_universe import ensure_background_refresh, get_snapshot, universe_snapshot_feed_meta

    ensure_background_refresh()
    snap = get_snapshot()
    source_rows = list(snap.rows)
    used_registry = snap.status == "emergency_registry"
    feed_meta = universe_snapshot_feed_meta(snap)
    feed_meta = dict(feed_meta)
    feed_meta["universe_status"] = snap.status
    if snap.degraded:
        feed_meta["degraded"] = True
    items = []
    for s in source_rows:
        item = _tag_subnet_row(s, feed_meta)
        item.setdefault("id", s.get("netuid", 0))
        item.setdefault("netuid", item.get("id"))
        row = enrich_subnet_row(item)
        if used_registry:
            row = _null_unfetched_metrics(row)
        items.append(row)
    feed_meta["enrichment_status"] = subnet_enrichment_status(items)
    return {"items": items, "feed_meta": feed_meta, "universe_snapshot": snap}


def _subnet_sort_field_value(item: Dict[str, Any], sort_field: str) -> Any:
    value = item.get(sort_field)
    if value is None and sort_field == "total_stake":
        value = item.get("staking_data", {}).get("total_stake")
    elif value is None and sort_field == "apy":
        value = item.get("staking_data", {}).get("apy")
    return value


def _subnet_sortable_key(value: Any) -> Optional[tuple]:
    if isinstance(value, (int, float)):
        return (0, value)
    if isinstance(value, str):
        return (1, value.lower())
    return None


def _apply_subnets_query(
    base: Dict[str, Any],
    request: Request,
    *,
    status: str = "success",
    handler_status: Optional[str] = None,
    enrichment_status: Optional[str] = None,
) -> Dict[str, Any]:
    items = list(base.get("items") or [])
    feed_meta = base.get("feed_meta") or {}
    params = request.query_params
    status_filter = params.get("status")
    if status_filter:
        statuses = {s.strip().lower() for s in status_filter.split(",")}
        items = [i for i in items if str(i.get("status", "")).lower() in statuses]

    sort_field = params.get("sort", "id")
    order = params.get("order", "asc").lower()
    reverse = order == "desc"

    valued: List[tuple] = []
    missing_sort: List[Dict[str, Any]] = []
    for item in items:
        raw = _subnet_sort_field_value(item, sort_field)
        key = _subnet_sortable_key(raw)
        if key is None:
            missing_sort.append(item)
        else:
            valued.append((key, item))
    valued.sort(key=lambda pair: pair[0], reverse=reverse)
    items = [item for _, item in valued] + missing_sort

    try:
        limit = int(params.get("limit", 0))
        offset = int(params.get("offset", 0))
    except ValueError:
        limit = 0
        offset = 0

    total = len(items)
    if offset:
        items = items[offset:]
    if limit > 0:
        items = items[:limit]

    fields_param = params.get("fields")
    if fields_param:
        allowed = {f.strip() for f in fields_param.split(",") if f.strip()}
        if allowed:
            items = [
                {k: v for k, v in row.items() if k in allowed or k in ("id", "netuid")}
                for row in items
            ]

    return {
        "status": status,
        "meta": {
            "total": total,
            "limit": limit,
            "offset": offset,
            "source": feed_meta.get("source", "registry"),
            "sources": feed_meta.get("sources", ["registry"]),
            "universe_status": feed_meta.get("universe_status"),
            "handler_status": handler_status
            or ("timeout" if status == "timeout" else "ok"),
            "enrichment_status": enrichment_status
            or feed_meta.get("enrichment_status")
            or (
                "names_only"
                if str(feed_meta.get("source") or "registry") == "registry"
                else "live"
            ),
            "generated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "data_available": total > 0,
        },
        "subnets": items,
    }


def _null_unfetched_metrics(item: Dict[str, Any]) -> Dict[str, Any]:
    """Registry fallback never fetched chain metrics — don't paint missing as 0.0."""
    row = dict(item)
    if row.get("emission") in (None, 0, 0.0):
        row["emission"] = None
        row["emission_available"] = False
    sd = row.get("staking_data")
    if not isinstance(sd, dict):
        sd = {}
    else:
        sd = dict(sd)
    if sd.get("total_stake") in (None, 0, 0.0):
        sd["total_stake"] = None
        sd["stake_available"] = False
    if sd.get("apy") in (None, 0, 0.0):
        sd["apy"] = None
        sd["apy_available"] = False
    row["staking_data"] = sd
    return row


def _list_subnets_registry_fallback(request: Request, *, status: str = "success") -> Dict[str, Any]:
    """Instant universe LKG rows when cache miss under load or handler timeout."""
    from internal.subnet_names import enrich_subnet_row
    from internal.subnet_universe import get_lkg_or_emergency, universe_snapshot_feed_meta

    snap = get_lkg_or_emergency()
    source_rows = list(snap.rows)
    used_registry = snap.status == "emergency_registry"
    feed_meta = universe_snapshot_feed_meta(snap)
    feed_meta = dict(feed_meta)
    feed_meta["universe_status"] = snap.status
    items = []
    for s in source_rows:
        item = _tag_subnet_row(s, feed_meta)
        item.setdefault("id", s.get("netuid", 0))
        item.setdefault("netuid", item.get("id"))
        row = enrich_subnet_row(item)
        if used_registry:
            row = _null_unfetched_metrics(row)
        items.append(row)
    feed_meta["enrichment_status"] = subnet_enrichment_status(items)
    return _apply_subnets_query(
        {"items": items, "feed_meta": feed_meta},
        request,
        status=status,
        enrichment_status=feed_meta.get("enrichment_status"),
        handler_status="timeout" if status == "timeout" else "ok",
    )


@app.get("/api/subnet/{subnet_id}")
def get_subnet(subnet_id: int):
    from internal.subnet_names import enrich_subnet_row

    data = load_data("config/registry.json")
    subnet_data = data.get(str(subnet_id))
    if subnet_data is None:
        # Registry is gitignored runtime data, absent in a fresh checkout (CI).
        # Fall back to the live feed so a real netuid never 404s on a cold build.
        try:
            live_rows = load_subnets_source()
            for row in live_rows:
                if int(row.get("netuid", row.get("id", -1))) == subnet_id:
                    return {"subnet_id": subnet_id,
                            "data": enrich_subnet_row(dict(row))}
        except Exception:
            pass
        return JSONResponse(status_code=404, content={"error": "Subnet not found"})
    merged = enrich_subnet_row(dict(subnet_data))
    try:
        live_rows = load_subnets_source()
        for row in live_rows:
            if int(row.get("netuid", row.get("id", -1))) == subnet_id:
                merged.update({k: v for k, v in row.items() if v not in (None, "")})
                merged = enrich_subnet_row(merged)
                break
    except Exception:
        pass
    return {"subnet_id": subnet_id, "data": merged}


@app.get("/api/subnet/{subnet_id}/pool")
def get_subnet_pool(subnet_id: int):
    """Return the live on-chain TAO reserve used by the listener flow gauge."""
    try:
        from internal.chain_client import get_default_client

        pool = get_default_client().get_pool_state(subnet_id)
    except Exception as exc:
        logger.debug("subnet pool snapshot failed for %s: %s", subnet_id, exc)
        pool = None
    if not pool:
        return JSONResponse(
            status_code=503,
            content={"status": "unavailable", "subnet_id": subnet_id},
        )
    return {"status": "success", "subnet_id": subnet_id, "pool": pool}


@app.get("/api/summary")
def get_summary():
    """Lightweight aggregated hero-card data for the dashboard."""
    # Derive from the same shared/live universe exposed by /api/subnets.
    # config/registry.json is only an emergency fallback and must not define
    # the dashboard universe or its hero-card counts.
    live_payload = _list_subnets_base_rows()
    subnets = list(live_payload.get("items") or [])
    from internal.subnets.summary import summarize_subnets

    universe_summary = summarize_subnets(subnets)

    status_counts = {}
    total_stake = 0.0
    total_emission = 0.0
    total_mentions = 0
    overvalued = 0
    apys = []
    last_updated = None

    for subnet in subnets:
        status = subnet.get("status", "unknown")
        status_counts[status] = status_counts.get(status, 0) + 1
        total_stake += (subnet.get("staking_data") or {}).get("total_stake", 0.0) or 0.0
        total_emission += subnet.get("emission", 0.0) or 0.0
        total_mentions += subnet.get("social_mentions", 0) or 0
        if subnet.get("is_overvalued"):
            overvalued += 1
        apy = (subnet.get("staking_data") or {}).get("apy")
        if apy is not None:
            apys.append(apy)
        updated = subnet.get("last_updated")
        if updated and (last_updated is None or updated > last_updated):
            last_updated = updated

    # Featured highlights: top emitter, top staked, top APY, most mentioned.
    def top_by(field, n=1):
        def key(s):
            if field in ("total_stake", "apy"):
                return (s.get("staking_data") or {}).get(field, 0.0) or 0.0
            return s.get(field, 0.0) or 0.0

        ranked = sorted(subnets, key=key, reverse=True)[:n]
        return [
            {
                "id": s.get("id"),
                "name": s.get("name"),
                "status": s.get("status"),
                field: key(s),
            }
            for s in ranked
        ]

    def top_by_consensus(n=1):
        # Live membership rows carry no council consensus enrichment. Without
        # this guard every row scores 0.0 and the slice below returns an
        # arbitrary phantom row of nulls rather than an honest empty list.
        if not any(s.get("consensus") for s in subnets):
            return []
        ranked = sorted(
            subnets,
            key=lambda s: (s.get("consensus", {}) or {}).get("score", 0.0) or 0.0,
            reverse=True,
        )[:n]
        return [
            {
                "id": s.get("id"),
                "name": s.get("name"),
                "status": s.get("status"),
                "consensus_score": (s.get("consensus", {}) or {}).get("score"),
                "recommended_action": (s.get("consensus", {}) or {}).get(
                    "recommended_action"
                ),
            }
            for s in ranked
        ]

    def riskiest_by_consensus(n=1):
        flagged = [
            s
            for s in subnets
            if s.get("status") in ("at-risk", "deprecated") or s.get("is_overvalued")
        ]
        ranked = sorted(
            flagged,
            key=lambda s: (s.get("consensus", {}) or {}).get("score", 1.0) or 1.0,
        )[:n]
        return [
            {
                "id": s.get("id"),
                "name": s.get("name"),
                "status": s.get("status"),
                "consensus_score": (s.get("consensus", {}) or {}).get("score"),
                "recommended_action": (s.get("consensus", {}) or {}).get(
                    "recommended_action"
                ),
            }
            for s in ranked
        ]

    total = len(subnets) or 1
    status_distribution = {
        status: round(count / total, 4) for status, count in status_counts.items()
    }
    network_health = round(status_counts.get("active", 0) / total, 4)
    flagged_count = (
        status_counts.get("at-risk", 0)
        + status_counts.get("deprecated", 0)
        + overvalued
    )

    return {
        "status": "success",
        "summary": {
            "total_subnets": universe_summary["total_subnets"],
            "status_counts": status_counts,
            "status_distribution": status_distribution,
            "active_count": universe_summary["active_count"],
            "active_count_excluding_root": universe_summary["active_count_excluding_root"],
            "root_present": universe_summary["root_present"],
            "root_netuid": universe_summary["root_netuid"],
            "active_subnet_policy": universe_summary["active_subnet_policy"],
            "universe_status": (live_payload.get("feed_meta") or {}).get("universe_status"),
            "subnet_source": (live_payload.get("feed_meta") or {}).get("source"),
            "at_risk_count": status_counts.get("at-risk", 0),
            "deprecated_count": status_counts.get("deprecated", 0),
            "unknown_count": status_counts.get("unknown", 0),
            "total_stake": round(total_stake, 4),
            "total_emission": round(total_emission, 4),
            "total_social_mentions": total_mentions,
            "overvalued_count": overvalued,
            "flagged_count": flagged_count,
            "avg_apy": round(sum(apys) / len(apys), 6) if apys else 0.0,
            "network_health": network_health,
            "last_updated": last_updated,
        },
        "highlights": {
            "top_emitter": top_by("emission", 1),
            "top_staked": top_by("total_stake", 1),
            "top_apy": top_by("apy", 1),
            "most_mentioned": top_by("social_mentions", 1),
            "top_consensus": top_by_consensus(1),
            "riskiest": riskiest_by_consensus(1),
        },
    }


@app.get("/api/stats")
def get_stats():
    """Aggregated registry intelligence for dashboard hero panels."""
    # Derive stats from the same shared/live universe exposed by /api/subnets.
    # config/registry.json is only an emergency fallback and must not define the
    # dashboard universe or its active-subnet KPI.
    live_payload = _list_subnets_base_rows()
    subnets = list(live_payload.get("items") or [])
    from internal.subnets.summary import summarize_subnets

    universe_summary = summarize_subnets(subnets)
    status_counts = {}
    total_stake = 0.0
    total_emission = 0.0
    total_mentions = 0
    overvalued = 0
    apys = []

    for subnet in subnets:
        status = subnet.get("status", "unknown")
        status_counts[status] = status_counts.get(status, 0) + 1
        total_stake += subnet.get("staking_data", {}).get("total_stake", 0.0) or 0.0
        total_emission += subnet.get("emission", 0.0) or 0.0
        total_mentions += subnet.get("social_mentions", 0) or 0
        if subnet.get("is_overvalued"):
            overvalued += 1
        apy = subnet.get("staking_data", {}).get("apy")
        if apy is not None:
            apys.append(apy)

    def top_n(field, n=5):
        def key(s):
            value = s.get(field, 0) or 0
            if field in ("total_stake", "apy"):
                value = s.get("staking_data", {}).get(field, 0) or 0
            return value

        ranked = sorted(subnets, key=key, reverse=True)[:n]
        return [
            {
                "id": s.get("id"),
                "name": s.get("name"),
                "status": s.get("status"),
                "emission": s.get("emission"),
                "total_stake": s.get("staking_data", {}).get("total_stake"),
                "apy": s.get("staking_data", {}).get("apy"),
                "social_mentions": s.get("social_mentions"),
                "is_overvalued": s.get("is_overvalued"),
            }
            for s in ranked
        ]

    flagged = [
        {
            "id": s.get("id"),
            "name": s.get("name"),
            "status": s.get("status"),
            "risk_flags": s.get("risk_flags", []),
            "is_overvalued": s.get("is_overvalued"),
            "emission": s.get("emission"),
        }
        for s in subnets
        if s.get("status") in ("at-risk", "deprecated") or s.get("is_overvalued")
    ]

    return {
        "status": "success",
        "summary": {
            "total_subnets": universe_summary["total_subnets"],
            "status_counts": status_counts,
            "active_count": universe_summary["active_count"],
            "active_count_excluding_root": universe_summary["active_count_excluding_root"],
            "root_present": universe_summary["root_present"],
            "root_netuid": universe_summary["root_netuid"],
            "active_subnet_policy": universe_summary["active_subnet_policy"],
            "universe_status": (live_payload.get("feed_meta") or {}).get("universe_status"),
            "subnet_source": (live_payload.get("feed_meta") or {}).get("source"),
            "total_stake": round(total_stake, 4),
            "total_emission": round(total_emission, 4),
            "total_social_mentions": total_mentions,
            "overvalued_count": overvalued,
            "avg_apy": round(sum(apys) / len(apys), 6) if apys else 0.0,
        },
        "top_emitters": top_n("emission"),
        "top_staked": top_n("total_stake"),
        "top_mentioned": top_n("social_mentions"),
        "flagged_subnets": flagged,
    }


@app.get("/api/soul-map")
def get_soul_map():
    """Expose the persisted Soul-Map state and feedback history."""
    data = load_data("data/soul_map.json")
    return {"status": "success", "data": data}


@app.get("/api/recommendations")
def get_recommendations():
    """Registry-heuristic recommendations (not live council output)."""
    from internal.council.mindmap_bridge import MindmapBridge

    bridge = MindmapBridge()
    return {"status": "success", "data": bridge.get_brain_recommendations()}


@app.post("/api/mindmap/feedback")
@limit_or_noop(strict_limit(), override_defaults=True)
async def post_feedback(request: Request):
    """Close the mindmap feedback path into learning + soul-map alignment logs."""
    try:
        payload = await request.json()
    except Exception:
        payload = None
    if not isinstance(payload, dict):
        return {"status": "error", "detail": "JSON body required"}

    result: Dict[str, Any] = {"status": "received", "feedback": payload}

    subnet_id = payload.get("subnet_id")
    recommendation = payload.get("recommendation")
    actual_performance = payload.get("actual_performance")
    if subnet_id and recommendation:
        try:
            from datastore.learning_engine import LearningEngine

            engine = LearningEngine()
            result["learning"] = engine.record_feedback(
                int(subnet_id), str(recommendation), actual_performance or {}
            )
        except Exception as exc:
            logger.warning("mindmap→learning feedback failed: %s", exc)
            result["learning_error"] = str(exc)

    daily_output = payload.get("daily_output") or payload.get("selector_output")
    if isinstance(daily_output, dict) and daily_output.get("decisions"):
        try:
            from internal.council.mindmap_bridge import MindmapBridge

            bridge = MindmapBridge()
            brain = bridge.get_brain_recommendations(payload.get("context"))
            result["alignment"] = bridge.log_feedback(daily_output, brain)
        except Exception as exc:
            logger.warning("mindmap alignment log failed: %s", exc)
            result["alignment_error"] = str(exc)

    note = payload.get("note") or payload.get("message")
    if note and not (subnet_id and recommendation):
        try:
            from internal.council.mindmap_bridge import MindmapBridge

            bridge = MindmapBridge()
            bridge.append_learning_trail(
                {
                    "time": datetime.now(timezone.utc).isoformat() + "Z",
                    "subnet": payload.get("subnet") or payload.get("name"),
                    "evidence": {"note": note},
                    "signal": "user_feedback",
                    "decision": payload.get("decision"),
                    "prediction": payload.get("prediction"),
                    "judge": payload.get("judge"),
                }
            )
            result["trail"] = "appended"
        except Exception as exc:
            logger.warning("mindmap trail note failed: %s", exc)

    return result


@app.get("/health")
async def health():
    # Must stay async — sync /health queues behind wedged thread-pool workers on Fly.
    return PlainTextResponse("OK")


@app.get("/version")
async def version():
    """Deploy receipt: full SHA from SENTRY_RELEASE (GIT_SHA build-arg). Always 200."""
    from internal.deploy_version import build_version_payload

    return JSONResponse(build_version_payload())


@app.get("/robots.txt", response_class=PlainTextResponse)
async def robots_txt():
    return PlainTextResponse(
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /api/\n"
        "Disallow: /metrics\n"
        "Disallow: /preview/\n",
        media_type="text/plain",
    )


@app.get("/favicon.ico", include_in_schema=False)
async def favicon_ico():
    return RedirectResponse(url="/static/favicon.svg", status_code=307)


@app.get("/preview/tribunal")
async def preview_tribunal(request: Request):
    """SSR preview for tribunal hero v3 — hydrate off for visual sign-off."""
    from internal.preview.tribunal_hero import build_tribunal_hero_preview_context

    return templates.TemplateResponse(
        request,
        "preview/tribunal.html",
        build_tribunal_hero_preview_context(request),
    )


@app.get("/preview/k3-hold")
async def preview_k3_hold(request: Request):
    """SSR preview for K3 HOLD+candidate — hydrate off for phone sign-off."""
    from internal.preview.k3_hold import build_k3_hold_preview_context

    return templates.TemplateResponse(
        request,
        "preview/k3_hold.html",
        build_k3_hold_preview_context(request),
    )


@app.get("/preview/k3-pump-alert")
async def preview_k3_pump_alert(request: Request):
    """SSR preview for K3-8 Pump Alert lane — hydrate off for phone sign-off."""
    from internal.preview.k3_pump_alert import build_k3_pump_alert_preview_context

    return templates.TemplateResponse(
        request,
        "preview/k3_pump_alert.html",
        build_k3_pump_alert_preview_context(request),
    )


@app.get("/preview/k3-pump-alert-scan")
async def preview_k3_pump_alert_scan(request: Request):
    """SSR preview — scan variant: one headline number, collapsed strip, ladder-first."""
    from internal.preview.k3_pump_alert import build_k3_pump_alert_preview_context

    return templates.TemplateResponse(
        request,
        "preview/k3_pump_alert_scan.html",
        build_k3_pump_alert_preview_context(request),
    )


@app.get("/preview/pump-desk-polish")
async def preview_pump_desk_polish(request: Request):
    """SSR preview — P1 polish: proof rail, phase bar, full-desk CTA (home scan)."""
    from internal.preview.k3_pump_alert import build_k3_pump_alert_preview_context

    return templates.TemplateResponse(
        request,
        "preview/pump_desk_polish.html",
        build_k3_pump_alert_preview_context(request),
    )


@app.get("/preview/pump-desk-full")
async def preview_pump_desk_full(request: Request):
    """SSR preview — flagship deep-dive (proposed /pump route)."""
    from internal.preview.k3_pump_alert import build_k3_pump_alert_preview_context

    return templates.TemplateResponse(
        request,
        "preview/pump_desk_full.html",
        build_k3_pump_alert_preview_context(request),
    )


@app.get("/pump")
async def pump_desk_page(request: Request):
    """Flagship pump desk — reuse cached pump-alerts payload (no extra subnet wedge)."""
    payload = await _fetch_pump_alerts_payload()
    context: Dict[str, Any] = {
        "request": request,
        "public_base_url": _public_base_url(request),
        "pump_alerts": payload,
    }
    return templates.TemplateResponse(request, "pump.html", context)


@app.get("/Pump", include_in_schema=False)
async def pump_desk_legacy_route():
    """Keep legacy case-variant links on the canonical pump desk."""
    return RedirectResponse(url="/pump", status_code=308)


async def _fetch_pump_alerts_payload() -> Dict[str, Any]:
    """Shared pump desk payload — cached like GET /api/pump-alerts."""
    now = time.monotonic()
    with _PUMP_ALERTS_LOCK:
        cached = _PUMP_ALERTS_CACHE.get("payload")
        if isinstance(cached, dict) and now - float(_PUMP_ALERTS_CACHE.get("at") or 0) < _PUMP_ALERTS_TTL:
            return cached

    def _build():
        from internal.pump.desk_payload import load_pump_alerts_desk_payload

        return load_pump_alerts_desk_payload()

    try:
        timeout = float(os.environ.get("PUMP_ALERTS_BUILD_TIMEOUT_SECONDS", "12"))
        payload = await _to_thread_timeout(_build, timeout, label="pump-alerts")
    except asyncio.TimeoutError:
        with _PUMP_ALERTS_LOCK:
            stale = _PUMP_ALERTS_CACHE.get("payload")
            if isinstance(stale, dict) and stale.get("status") not in ("timeout", "unavailable", None):
                return stale
        from internal.pump.desk_payload import attach_pump_freshness

        return attach_pump_freshness(
            {
                "status": "timeout",
                "count": 0,
                "early_count": 0,
                "confirmed_count": 0,
                "alerts": [],
                "empty_message": "Pump desk busy — retry shortly.",
                "error": "timeout",
                "trust": {"ready": False, "line": ""},
                "desk": True,
            }
        )

    if payload.get("status") in ("timeout", "unavailable"):
        return payload

    with _PUMP_ALERTS_LOCK:
        _PUMP_ALERTS_CACHE["at"] = time.monotonic()
        _PUMP_ALERTS_CACHE["payload"] = payload
    return payload


@app.get("/api/pump-alerts")
async def api_pump_alerts():
    """Pump lane — file-backed ladder + registry enrichment; must stay sub-second."""
    return await _fetch_pump_alerts_payload()


# ---------------------------------------------------------------------------
# SimiVision picks (ported from server_original.py onto the FastAPI foundation)
#
# NOTE: pick-generation is read-only here except hour-pick recording via
# pick_history + learning loop (/api/pick-history). Scenario memory has its own slice.
# Subnets come from the deduped taomarketcap source so picks never repeat a subnet.
# ---------------------------------------------------------------------------

# taomarketcap-shaped static fallback used when live/cached data is unavailable.
_STATIC_SUBNETS = [
    {"netuid": 29, "name": "Coldint", "emission": 3.0, "apy": 42.5, "volume": 1250000,
     "market_cap": 45000000, "price": 28.50, "price_change_24h": 12.3,
     "price_change_7d": 18.2, "price_change_30d": 24.9, "status": "active"},
    {"netuid": 19, "name": "Inference", "emission": 2.1, "apy": 38.2, "volume": 980000,
     "market_cap": 32000000, "price": 15.20, "price_change_24h": 8.7,
     "price_change_7d": 12.1, "price_change_30d": 16.8, "status": "active"},
    {"netuid": 12, "name": "Compute", "emission": 1.8, "apy": 35.1, "volume": 750000,
     "market_cap": 28000000, "price": 12.40, "price_change_24h": 5.2,
     "price_change_7d": 9.4, "price_change_30d": 13.0, "status": "active"},
]


def _get_subnets_with_source(*, timeout: float | None = None):
    """Return (subnets, source) for picks — tradable only (excludes Root)."""
    from internal.subnets.tradable import tradable_subnets

    try:
        from internal.subnets.feed import get_council_subnet_feed

        subnets, src = get_council_subnet_feed(timeout=timeout)
        tradable = tradable_subnets(subnets)
        if tradable:
            return tradable, src
        return [], "none"
    except Exception as exc:
        logger.warning("council subnet feed failed: %s", exc)

    return [], "none"


def _get_subnets_hydrate():
    """Subnet rows for client hydrate — short TMC/live timeout, registry fallback."""
    from internal.subnets.feed import load_subnets_for_display
    from internal.subnets.tradable import tradable_subnets

    rows = load_subnets_for_display(timeout=4.0)
    tradable = tradable_subnets(rows)
    if tradable:
        meta_source = "taomarketcap" if any(
            not r.get("stale")
            and (
                str(r.get("source") or "").lower() == "taomarketcap"
                or (isinstance(r.get("sources"), list) and "taomarketcap" in r["sources"])
            )
            for r in tradable
        ) else "registry-fallback"
        return tradable, meta_source
    return tradable_subnets([dict(s) for s in _STATIC_SUBNETS]), "static-fallback"


def _display_subnets():
    """Read/display paths: TMC + registry hydrate, not strict publish feed."""
    return _get_subnets_hydrate()


def _market_mood_proxy(subnets: List[Dict[str, Any]]) -> float:
    """Market-wide 24h change proxy from the average subnet change."""
    changes = []
    for sn in subnets or []:
        raw = sn.get("price_change_24h")
        if raw is None or sn.get("stale"):
            continue
        try:
            changes.append(float(raw))
        except (TypeError, ValueError):
            continue
    return sum(changes) / len(changes) if changes else 0.0


def _market_context_with_weights(subnets: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Market context for Council scoring — includes learned expert weights."""
    tao_chg = _market_mood_proxy(subnets)
    gainers = 0
    losers = 0
    for sn in subnets or []:
        if sn.get("stale"):
            continue
        try:
            chg = float(sn.get("price_change_24h", 0) or 0)
        except (TypeError, ValueError):
            continue
        if chg > 0:
            gainers += 1
        elif chg < 0:
            losers += 1
    market_data = {
        "avg_change_24h": tao_chg,
        "gainers": gainers,
        "losers": losers,
    }
    return {
        "tao_change_24h": tao_chg,
        "weights": effective_weights(market_data),
    }

def _subnet_for_pick(subnets: List[Dict[str, Any]], pick: Dict[str, Any]) -> Dict[str, Any]:
    subnet_info = pick.get("subnet") if isinstance(pick.get("subnet"), dict) else {}
    netuid = pick.get("netuid") or subnet_info.get("netuid")
    if netuid is not None:
        for sn in subnets:
            if sn.get("netuid") == netuid:
                return sn
    if subnet_info:
        return {**subnet_info, "netuid": netuid}
    return {}


def _record_pick_in_learning_loop(
    pick: Dict[str, Any],
    subnets: List[Dict[str, Any]],
    market_context: Dict[str, Any],
    horizon_type: str,
) -> None:
    """Pick → prediction → resolver → weights (closes the learning loop)."""
    if not pick:
        return
    if str(pick.get("action") or "").upper() == "HOLD":
        try:
            from internal.learning.prediction_loop import record_hold_decision

            data_hold = pick.get("hold_kind") == "data"
            record_hold_decision(
                candidate=None if data_hold else pick,
                reason=pick.get("hold_reason") or pick.get("reason"),
                horizon_type=horizon_type,
                subnet=_subnet_for_pick(subnets, pick) or None,
                market_context=market_context,
                record_shadow=not data_hold,
            )
        except Exception as exc:
            logger.warning("HOLD learning record failed (%s): %s", horizon_type, exc)
        return
    try:
        from internal.learning.prediction_loop import record_pick

        subnet = _subnet_for_pick(subnets, pick)
        if subnet.get("price"):
            record = record_pick(
                pick,
                subnet,
                horizon_type=horizon_type,
                market_context=market_context,
            )
            if horizon_type == "hour":
                from internal.council import pick_history

                # Same history write and duplicate repair as pick_scheduler.
                if pick_history.settle_hour_pick_history(record, pick, subnet) == "indeterminate":
                    logger.warning("hour pick history indeterminate: %s", record.reason)
    except Exception as exc:
        logger.warning("Learning loop record failed (%s pick): %s", horizon_type, exc)


def _highest_emission_pick(subnets: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Pick-shaped fallback using the highest-emission subnet."""
    fresh = [s for s in (subnets or []) if not s.get("stale")]
    best = max(fresh, key=lambda s: s.get("emission", 0) or 0) if fresh else {}
    return {
        "subnet": {"netuid": best.get("netuid"), "name": best.get("name"), "symbol": best.get("symbol")},
        "score": 0.0,
        "confidence": 0.0,
        "expert_contributions": {},
        "scenario_tags": {"fallback": "highest-emission"},
        "signals": {
            "price_change_24h": best.get("price_change_24h"),
            "price_change_7d": best.get("price_change_7d"),
            "emission": best.get("emission"),
            "apy": best.get("apy"),
            "volume": best.get("volume"),
        },
        "action": "HOLD",
        "hold_kind": "data",
        "hold_reason": "Council scoring unavailable — showing highest-emission subnet only",
        "generated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }


def _safe_simivision_payload(
    subnets: Optional[List[Dict[str, Any]]] = None,
    source: Optional[str] = None,
    daily_pick: Optional[Dict[str, Any]] = None,
    market_context: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """SimiVision Weighing Room — council shortlist alternatives, shaped for UI."""
    from internal.simivision.weighing_room import (
        build_weighing_candidates_from_shortlist,
        shape_weighing_board,
    )

    if subnets is None:
        subnets, source = _display_subnets()
    source = source or "unknown"
    if market_context is None:
        market_context = _market_context_with_weights(subnets)

    raw_top, total_considered = build_weighing_candidates_from_shortlist(
        subnets, daily_pick, market_context
    )
    board_source = "council-shortlist" if raw_top else "council-shortlist-empty"
    updated_at = datetime.now(timezone.utc).isoformat() + "Z"
    top, weigh_meta = shape_weighing_board(
        raw_top,
        pool_count=total_considered,
        total_considered=total_considered,
        daily_pick=daily_pick,
        updated_at=updated_at,
    )
    caution_cells: List[Dict[str, Any]] = []
    try:
        from internal.simivision.caution_cells import build_caution_cells

        fading = {
            int(r["netuid"])
            for r in top
            if isinstance(r, dict)
            and r.get("deliberation_state") == "FADING"
            and r.get("netuid") is not None
        }
        caution_cells = build_caution_cells(
            subnets,
            daily_pick=daily_pick,
            market_context=market_context or {},
            fading_netuids=fading,
        )
    except Exception as exc:
        logger.warning("caution_cells build failed: %s", exc)
    meta = {
        "count": len(subnets),
        "source": board_source,
        "updated_at": updated_at,
        "caution_cells": caution_cells,
        **weigh_meta,
    }
    return {"status": "success", "data": {"top": top, "meta": meta}}


def _fallback_picks(subnets: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Highest-emission fallback, or no pick when no fresh row exists."""
    pick = _highest_emission_pick(subnets)
    return [pick] if pick["subnet"].get("netuid") is not None else []


def _ordered_hour_picks(
    subnets, market_context, limit: int = 3, feed_source: Optional[str] = None
) -> List[Dict[str, Any]]:
    """Canonical ordered hourly picks. Every rank goes through the same audit and
    publish gate (``build_audited_hour_pick``); a rank that fails it is dropped, so
    no subnet is served as a LONG without an approved audit. Excludes the #1 netuid
    so no subnet repeats. #1 is recorded into the learning loop (pick -> prediction)."""
    picks: List[Dict[str, Any]] = []
    subnets = [s for s in (subnets or []) if not s.get("stale")]
    if not subnets:
        return picks

    audited = None
    if _PICKS_ENGINE:
        try:
            audited = select_hourly_pick(subnets, market_context, feed_source=feed_source)
        except Exception as exc:
            logger.warning("select_hourly_pick failed: %s", exc)
    if not audited:
        audited = _highest_emission_pick(subnets)

    def _with_signals(pick):
        netuid = (pick.get("subnet") or {}).get("netuid") if isinstance(pick.get("subnet"), dict) else None
        if "signals" not in pick:
            # Prefer scored signal_impact; fall back to market snapshot metrics.
            if isinstance(pick.get("signal_impact"), dict):
                pick["signals"] = pick["signal_impact"]
            else:
                src = next((s for s in subnets if s.get("netuid") == netuid), {})
                pick["signals"] = {
                    "price_change_24h": src.get("price_change_24h"),
                    "price_change_7d": src.get("price_change_7d"),
                    "emission": src.get("emission"),
                    "apy": src.get("apy"),
                    "volume": src.get("volume"),
                }
        if not pick.get("impact"):
            try:
                from internal.subnets.impact import impact_profile

                src = next((s for s in subnets if s.get("netuid") == netuid), {})
                if src:
                    pick["impact"] = impact_profile(src)
            except Exception:
                pass
        return pick

    def _unify(payload, sn):
        subnet = payload.get("subnet") if isinstance(payload.get("subnet"), dict) else {}
        unified = dict(payload)
        unified.setdefault("netuid", subnet.get("netuid", sn.get("netuid")))
        unified.setdefault("name", subnet.get("name", sn.get("name")))
        unified.setdefault("symbol", subnet.get("symbol", sn.get("symbol")))
        unified.setdefault("score", payload.get("score", 0.0))
        unified.setdefault("confidence", payload.get("confidence", 0.0))
        unified.setdefault("scenario_tags", payload.get("scenario_tags", {}))
        unified.setdefault("signals", payload.get("signals", {}))
        return unified

    top_netuid = None
    if isinstance(audited.get("subnet"), dict):
        top_netuid = audited["subnet"].get("netuid")
        _with_signals(audited)
    src = next((s for s in subnets if s.get("netuid") == top_netuid), {})
    picks.append(_unify(audited, src))
    _record_pick_in_learning_loop(audited, subnets, market_context, "hour")

    if (
        _PICKS_ENGINE
        and is_live_feed(feed_source)
        and str(audited.get("action") or "").upper() != "HOLD"
    ):
        from internal.council.hourly_pick import build_audited_hour_pick
        from internal.council.recovery_context import prefer_own_chart
        from internal.council.score_cache import score_universe

        try:
            hour_scored, _ = score_universe(
                subnets,
                market_context,
                score_hour=score_subnet_for_hour,
                score_day=score_subnet_for_day,
            )
        except Exception as exc:
            logger.warning("hour rank fill skipped: %s", exc)
            return picks[:limit]
        scored = [
            item for item in prefer_own_chart(hour_scored)
            if top_netuid is None or item["subnet"].get("netuid") != top_netuid
        ]
        scored.sort(key=lambda x: x["score"]["total_score"], reverse=True)
        for item in scored[: max(0, limit - len(picks)) * 3]:
            if len(picks) >= limit:
                break
            live_row = next(
                (s for s in subnets if s.get("netuid") == item["subnet"].get("netuid")), None
            )
            if live_row is None:
                continue
            try:
                ranked = build_audited_hour_pick(
                    live_row, item["score"], subnets, feed_source=feed_source
                )
            except Exception as exc:
                logger.warning(
                    "hour rank netuid=%s dropped: audit failed: %s",
                    item["subnet"].get("netuid"), exc, exc_info=True,
                )
                continue
            if str(ranked.get("action") or "").upper() == "HOLD":
                continue
            payload = _unify(_with_signals(ranked), item["subnet"])
            picks.append(payload)
            try:
                from internal.learning.prediction_loop import record_pick_prediction

                record_pick_prediction(
                    payload,
                    item["subnet"],
                    horizon_type="hour",
                    market_context=market_context,
                    shadow=True,
                )
            except Exception:
                pass

    return picks[:limit]


def _simivision_build_inner():
    hydrate_timeout = float(os.environ.get("HYDRATE_SUBNETS_TIMEOUT_SECONDS", "4"))
    subnets, source = _get_subnets_with_source(timeout=hydrate_timeout)
    if not subnets:
        subnets, source = _get_subnets_hydrate()
    daily_pick: Optional[Dict[str, Any]] = None
    market_context: Optional[Dict[str, Any]] = None
    try:
        if _PICKS_ENGINE:
            market_context = _market_context_with_weights(subnets)
            daily_pick = _today_daily_pick_for_board()
    except Exception as exc:
        logger.warning("simivision daily-pick context skipped: %s", exc)
    return _safe_simivision_payload(
        subnets=subnets,
        source=source,
        daily_pick=daily_pick,
        market_context=market_context,
    )


def _kick_simivision_background_refresh() -> None:
    global _SIMIVISION_BG_REFRESHING
    with _SIMIVISION_BG_LOCK:
        if _SIMIVISION_BG_REFRESHING:
            return
        _SIMIVISION_BG_REFRESHING = True
    target = _SIMIVISION_CACHE

    def _run() -> None:
        global _SIMIVISION_BG_REFRESHING
        try:
            # Direct build on this thread — no nested ThreadPoolExecutor.
            # Abandoned pool workers after #761 timeouts starved judges (GIL).
            # Soul-map read path is now copy_blob=False for scoring, so this
            # finishes in seconds instead of hanging on deepcopy storms.
            payload = _simivision_build_inner()
            with _SIMIVISION_LOCK:
                target["payload"] = payload
                target["at"] = time.time()
        except Exception as exc:
            logger.warning("simivision background refresh failed: %s", exc)
        finally:
            with _SIMIVISION_BG_LOCK:
                _SIMIVISION_BG_REFRESHING = False

    threading.Thread(target=_run, name="simivision-cache-refresh", daemon=True).start()


def _build_simivision_cached():
    now = time.time()
    cached = _SIMIVISION_CACHE.get("payload")
    if isinstance(cached, dict) and now - float(_SIMIVISION_CACHE.get("at") or 0) < _SIMIVISION_TTL:
        return cached
    _kick_simivision_background_refresh()
    if isinstance(cached, dict):
        return cached
    return {"top": [], "meta": {"count": 0, "source": "busy"}}


@app.get("/api/simivision")
async def api_simivision():
    """SimiVision Weighing Room — deliberation board (Daily Call excluded)."""
    try:
        return await _to_thread_timeout(_build_simivision_cached, _SIMIVISION_HANDLER_TIMEOUT, label="simivision")
    except asyncio.TimeoutError:
        logger.warning("simivision timed out after %.1fs", _SIMIVISION_HANDLER_TIMEOUT)
        cached = _SIMIVISION_CACHE.get("payload")
        if isinstance(cached, dict):
            return cached
        return {"top": [], "meta": {"count": 0, "source": "timeout"}}
    except Exception as exc:
        logger.warning("simivision failed: %s", exc)
        return {"top": [], "meta": {"count": 0, "source": "error"}}


def _pending_top_picks() -> Dict[str, Any]:
    return {
        "hour_picks": [],
        "day_picks": [],
        "status": "pending_snapshot",
        "meta": {"source": "score_snapshot", "reason": "missing_or_stale"},
    }


def _snapshot_only_top_picks(status: str) -> Dict[str, Any]:
    """Disk-only top picks for busy/timeout/error — no subnet hydrate."""
    from internal.council.score_snapshots import build_top_picks_from_snapshot

    payload = build_top_picks_from_snapshot(None)
    if payload is not None and (payload.get("day_picks") or payload.get("hour_picks")):
        meta = dict(payload.get("meta") or {})
        meta["fallback_status"] = status
        meta["live_join"] = False
        payload = {**payload, "meta": meta}
        return payload
    pending = _pending_top_picks()
    pending["meta"] = {**(pending.get("meta") or {}), "fallback_status": status}
    return pending


def _build_top_picks() -> Dict[str, Any]:
    """Snapshot read only — full-universe scoring stays on the snapshot worker."""
    from internal.council.score_snapshots import build_top_picks_from_snapshot

    hydrate_timeout = float(os.environ.get("HYDRATE_SUBNETS_TIMEOUT_SECONDS", "4"))
    subnets, _ = _get_subnets_with_source(timeout=hydrate_timeout)
    if not subnets:
        subnets, _ = _get_subnets_hydrate()
    payload = build_top_picks_from_snapshot(subnets)
    if payload is not None:
        return payload
    return _pending_top_picks()


def _top_picks_cacheable(payload: Dict[str, Any]) -> bool:
    if payload.get("status") == "pending_snapshot":
        return False
    if payload.get("error"):
        return False
    return bool(payload.get("day_picks") or payload.get("hour_picks"))


def _kick_top_picks_background_refresh() -> None:
    global _TOP_PICKS_BG_REFRESHING
    with _TOP_PICKS_BG_LOCK:
        if _TOP_PICKS_BG_REFRESHING:
            return
        _TOP_PICKS_BG_REFRESHING = True

    def _run() -> None:
        global _TOP_PICKS_BG_REFRESHING
        try:
            if not _TOP_PICKS_LOCK.acquire(blocking=False):
                return
            try:
                payload = _build_top_picks()
                if _top_picks_cacheable(payload):
                    _TOP_PICKS_CACHE.update(payload=payload, at=time.time())
            finally:
                _TOP_PICKS_LOCK.release()
        except Exception as exc:
            logger.warning("top-picks background refresh failed: %s", exc)
        finally:
            with _TOP_PICKS_BG_LOCK:
                _TOP_PICKS_BG_REFRESHING = False

    threading.Thread(target=_run, name="top-picks-cache-refresh", daemon=True).start()


def _build_top_picks_cached() -> Dict[str, Any]:
    now = time.time()
    cached = _TOP_PICKS_CACHE.get("payload")
    if isinstance(cached, dict) and now - float(_TOP_PICKS_CACHE.get("at") or 0) < _TOP_PICKS_TTL:
        if _top_picks_cacheable(cached):
            return cached
    elif isinstance(cached, dict) and _top_picks_cacheable(cached):
        _kick_top_picks_background_refresh()
        return cached
    # A single cold caller earns a bounded real build so the first visible
    # horizon panel stays populated. Everyone else gets an honest busy
    # shape while that build is in flight rather than piling onto scoring.
    if not _TOP_PICKS_LOCK.acquire(blocking=False):
        return _snapshot_only_top_picks("busy")
    try:
        payload = _build_top_picks()
        if _top_picks_cacheable(payload):
            _TOP_PICKS_CACHE.update(payload=payload, at=time.time())
        return payload
    finally:
        _TOP_PICKS_LOCK.release()


@app.get("/api/top-picks")
async def api_top_picks():
    """Top 3 subnets by short-horizon (hour) and 24h (day) Council scores."""

    try:
        return await _to_thread_timeout(_build_top_picks_cached, PICK_HANDLER_TIMEOUT, label="top-picks")
    except asyncio.TimeoutError:
        logger.warning("top-picks timed out after %.1fs", PICK_HANDLER_TIMEOUT)
        cached = _TOP_PICKS_CACHE.get("payload")
        if isinstance(cached, dict) and _top_picks_cacheable(cached):
            return cached
        return _snapshot_only_top_picks("timeout")
    except Exception as exc:
        logger.warning("top-picks failed: %s", exc)
        out = _snapshot_only_top_picks("error")
        out["error"] = str(exc)
        return out


def _pick_netuid_from_daily_payload(payload: Any) -> Optional[int]:
    if not isinstance(payload, dict):
        return None
    for key in ("pick", "candidate"):
        block = payload.get(key)
        if isinstance(block, dict):
            subnet = block.get("subnet") if isinstance(block.get("subnet"), dict) else block
            netuid = subnet.get("netuid") if isinstance(subnet, dict) else block.get("netuid")
            if netuid is not None:
                return int(netuid)
        pred = block.get("prediction") if isinstance(block, dict) else None
        if isinstance(pred, dict) and pred.get("netuid") is not None:
            return int(pred["netuid"])
    return None


def _daily_pick_weighed_shortlist(pick_payload: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Council deliberation rows for hero weighed-against — uses live subnet prices."""
    if not isinstance(pick_payload, dict):
        return []
    from internal.council.shortlist_cache import cached_shortlist, peek_shortlist
    from internal.learning.dpick_shortlist import attach_shortlist_to_daily_pick

    def _build() -> List[Dict[str, Any]]:
        if not _WEIGHED_BUILD_LOCK.acquire(blocking=False):
            stale = peek_shortlist(pick_payload)
            return stale if stale is not None else []
        try:
            hydrate_timeout = float(os.environ.get("HYDRATE_SUBNETS_TIMEOUT_SECONDS", "4"))
            subnets, _ = _get_subnets_with_source(timeout=hydrate_timeout)
            if not subnets:
                subnets = [s for s in _get_subnets_hydrate()[0] if not s.get("stale")]
            if not subnets:
                return []
            market_context = _market_context_with_weights(subnets)
            enriched = attach_shortlist_to_daily_pick(dict(pick_payload), subnets, market_context)
            shortlist = enriched.get("shortlist")
            return shortlist if isinstance(shortlist, list) else []
        finally:
            _WEIGHED_BUILD_LOCK.release()

    return cached_shortlist(pick_payload, _build)


@app.get("/api/daily-pick/weighed")
async def api_daily_pick_weighed():
    """Deferred hydrate read — shortlist only, scored on live-priced subnets."""

    def _build():
        from internal.council.daily_pick_engine import get_today_pick_readonly

        existing = get_today_pick_readonly()
        if existing.get("pending"):
            return {"shortlist": []}
        return {"shortlist": _daily_pick_weighed_shortlist(existing)}

    try:
        return await _to_thread_timeout(_build, PICK_HANDLER_TIMEOUT, label="daily-pick-weighed")
    except asyncio.TimeoutError:
        logger.warning("daily-pick/weighed timed out after %.1fs", PICK_HANDLER_TIMEOUT)
        return {"shortlist": [], "status": "timeout"}
    except Exception as exc:
        logger.warning("daily-pick/weighed failed: %s", exc)
        return {"shortlist": [], "error": str(exc)}


def _daily_pick_timeout_hold() -> Dict[str, Any]:
    """Busy/timeout hydrate payload — never a clean scheduler HOLD."""
    return _attach_daily_pick_meta(
        {
            "status": "timeout",
            "date": datetime.now(timezone.utc).date().isoformat(),
            "action": "HOLD",
            "reason": "pick handler busy — retry shortly",
            "pick": None,
        }
    )


def _daily_pick_pending_hold() -> Dict[str, Any]:
    from internal.whales.enrichment_badge import empty_whale_flow_badge

    return _attach_daily_pick_meta(
        {
            "status": "pending",
            "date": datetime.now(timezone.utc).date().isoformat(),
            "action": "HOLD",
            "reason": "today's pick forming",
            "pick": None,
            "enrichment_badge": empty_whale_flow_badge("no_pick"),
        }
    )


def _hydrate_daily_pick_lite(stash: Dict[str, Any]) -> Dict[str, Any]:
    """One JSON load + lite enrich — never scores. Shared by single-flight GET."""
    from internal.council.daily_pick_engine import get_today_pick_readonly
    from internal.whales.enrichment_badge import empty_whale_flow_badge

    existing = get_today_pick_readonly()
    if existing.get("pending"):
        pending = _daily_pick_pending_hold()
        stash["payload"] = pending
        return pending
    # Stash stored JSON before enrich so waiters of THIS flight can shed to it
    # instead of rewriting a scheduler HOLD into the busy timeout payload.
    raw = dict(existing)
    raw["enrichment_badge"] = empty_whale_flow_badge("lite_read")
    stash["payload"] = _attach_daily_pick_meta(raw)
    result = _enrich_daily_pick_payload_lite(dict(existing))
    result["enrichment_badge"] = empty_whale_flow_badge("lite_read")
    return _attach_daily_pick_meta(result)


def _coalesce_daily_pick_flight():
    """One in-flight hydrate; extra GETs join that Future (hour-lock idea, shared result)."""
    global _DAILY_PICK_FLIGHT, _DAILY_PICK_STASH
    with _DAILY_PICK_FLIGHT_LOCK:
        fut = _DAILY_PICK_FLIGHT
        stash = _DAILY_PICK_STASH
        if fut is None or fut.done():
            stash = {}
            fut = _PICK_READ_EXECUTOR.submit(_hydrate_daily_pick_lite, stash)
            _DAILY_PICK_FLIGHT = fut
            _DAILY_PICK_STASH = stash
        return fut, stash


@app.get("/api/daily-pick")
async def api_daily_pick(full: bool = False):
    """Today's pick from stored JSON. Hydrate GET never waits on scoring.

    ``full`` is accepted so old clients do not 422, then ignored. Shortlist
    scoring lives on ``/api/daily-pick/weighed`` — this path stays lite.
    Concurrent hydrates share one pick-read job; extras get that result or
    last stored JSON (shed), not N parallel loads.
    """
    _ = full
    started = time.monotonic()
    timeout_s = PICK_READ_TIMEOUT
    fut, stash = _coalesce_daily_pick_flight()
    try:
        loop = asyncio.get_running_loop()
        # One wrap per concurrent.Future+loop — N wrap_future() on the same
        # Future deadlocks waiters under asyncio.gather (G0-style burst).
        aio = getattr(fut, "_daily_pick_aio", None)
        if aio is None or aio.get_loop() is not loop:
            aio = asyncio.wrap_future(fut, loop=loop)
            try:
                fut._daily_pick_aio = aio
            except Exception as _aio_set_exc:
                logger.warning("daily-pick wrap_future cache set failed: %s", _aio_set_exc)
        payload = await asyncio.wait_for(asyncio.shield(aio), timeout=timeout_s)
        stage = (
            "hydrate_get_miss"
            if isinstance(payload, dict) and payload.get("status") == "pending"
            else "hydrate_get_hit"
        )
        _daily_pick_stage_timing(stage, (time.monotonic() - started) * 1000)
        return payload
    except asyncio.TimeoutError:
        _daily_pick_stage_timing(
            "hydrate_get_timeout", (time.monotonic() - started) * 1000
        )
        last = stash.get("payload")
        # Shed-to-stash is only valid for TODAY's stored pick (UTC). A
        # pre-midnight scheduler HOLD stashed here was served as today's
        # pick after UTC rollover (2026-08-30 HOLD served on 2026-08-31).
        # Date-less synthesized holds (pending) keep their existing shed.
        from internal.council.daily_pick_engine import _today_str
        _stash_date = str(last.get("date") or "") if isinstance(last, dict) else ""
        if (
            isinstance(last, dict)
            and str(last.get("status") or "").lower() != "timeout"
            and (not _stash_date or _stash_date == _today_str())
        ):
            return last
        return _daily_pick_timeout_hold()
    except Exception:
        logger.exception("Error fetching daily pick")
        return _attach_daily_pick_meta(
            {
                "status": "error",
                "date": datetime.now(timezone.utc).date().isoformat(),
                "action": "HOLD",
                "reason": "Today's pick is temporarily unavailable.",
                "pick": None,
            }
        )


@app.get("/api/pick-explain/{netuid}")
def api_pick_explain(netuid: int):
    """§32 — why this subnet was or was not today's council pick."""
    try:
        subnets, _ = _display_subnets()
        market_context = _market_context_with_weights(subnets)
        from internal.council.pick_explain import explain_subnet

        return explain_subnet(netuid, subnets, market_context)
    except Exception as exc:
        logger.error("pick-explain failed for SN%d: %s", netuid, exc)
        return {"status": "error", "netuid": netuid, "error": str(exc)}


@app.get("/api/top-pick/day")
async def api_top_pick_day():
    """Top pick for the current day — read persisted pick only; never run pick engine on API."""

    def _build():
        from internal.council.daily_pick_engine import get_today_pick_readonly

        try:
            existing = get_today_pick_readonly()
        except Exception as exc:
            logger.warning("top-pick/day: daily picks unreadable, using fallback: %s", exc)
            existing = None
        if isinstance(existing, dict):
            day_pick = existing.get("pick")
            if day_pick:
                return {"picks": [day_pick]}
        hydrate_timeout = float(os.environ.get("HYDRATE_SUBNETS_TIMEOUT_SECONDS", "4"))
        subnets, _ = _get_subnets_with_source(timeout=hydrate_timeout)
        if not subnets:
            subnets, _ = _get_subnets_hydrate()
        return {"picks": _fallback_picks(subnets)}

    try:
        return await _to_thread_timeout(_build, PICK_HANDLER_TIMEOUT, label="top-pick-day")
    except asyncio.TimeoutError:
        return {"picks": [], "status": "timeout"}


@app.get("/api/top-pick/hour")
async def api_top_pick_hour():
    """Top short-horizon picks (audited #1 + distinct fill), with fallback.

    Response shape is always ``{"picks": [<pick>, ...]}`` — never a bare list.
    Cap + single-flight cache so cold scoring cannot wedge Fly (~9s thread pile-up).
    """

    hydrate_timeout = float(os.environ.get("HYDRATE_SUBNETS_TIMEOUT_SECONDS", "4"))

    def _cached_for(fingerprint):
        return _hour_pick_cache_get(fingerprint)

    def _build():
        from internal.council.score_cache import universe_cache_key

        subnets, feed_source = _get_subnets_with_source(timeout=hydrate_timeout)
        if not subnets:
            subnets, _ = _get_subnets_hydrate()
            feed_source = "registry"
        market_context = _market_context_with_weights(subnets)
        fingerprint = (universe_cache_key(subnets, market_context), feed_source)
        cached = _cached_for(fingerprint)
        if cached:
            return cached
        if not _HOUR_PICK_LOCK.acquire(blocking=False):
            subnets, _ = _get_subnets_hydrate()
            return {"picks": _fallback_picks(subnets), "status": "busy"}
        try:
            # Re-check cache after winning the lock (another thread may have filled it).
            cached = _cached_for(fingerprint)
            if cached:
                return cached
            picks: List[Dict[str, Any]] = []
            try:
                picks = _ordered_hour_picks(subnets, market_context, limit=3, feed_source=feed_source)
            except Exception as e:
                logger.error("Error fetching hour pick: %s", e)
            if not picks:
                picks = _fallback_picks(subnets)
            payload = {"picks": picks}
            _hour_pick_cache_put(payload, fingerprint)
            return payload
        finally:
            _HOUR_PICK_LOCK.release()

    try:
        return await _to_thread_timeout(_build, PICK_HANDLER_TIMEOUT, label="top-pick-hour")
    except asyncio.TimeoutError:
        # No cache serve and no feed read here: both would run on the event loop, so a
        # timed-out request gets the HOLD fallback built from the in-memory static rows.
        from internal.subnets.tradable import tradable_subnets

        static_rows = tradable_subnets([dict(s) for s in _STATIC_SUBNETS])
        return {"picks": [_highest_emission_pick(static_rows)], "status": "timeout"}
    except Exception as exc:
        logger.error("top-pick/hour failed: %s", exc)
        return {"picks": [], "error": str(exc)}


from internal.instant_bailout import wrap_instant_bailout

app = wrap_instant_bailout(
    app,
    get_homepage_html=_bailout_homepage_html,
    schedule_warm=lambda: _schedule_homepage_warm(None),
    # Edge-cache the shell so concurrent bursts hit CDN/Fly cache, not the app.
    homepage_cache_control=f"public, max-age={_CACHE_PATHS['/']}".encode("ascii"),
    homepage_is_warm=_homepage_shell_is_warm,
)

if _restless_sdk is not None:
    try:
        _restless_client = _restless_sdk.Restless(os.environ.get("RESTLESS_KEY"))

        @_restless_client.setup
        def _restless_capture(request):  # noqa: F811
            # Public dashboard: no stable per-user id; omit owner per restless-sdk rules.
            return {
                "api_key": _restless_client.mask(request.header("authorization")),
            }

        class _RestlessOncePerRequest:
            """Stop restless-sdk<=0.1.1 from re-running the app when an exception is re-raised.

            Starlette's ServerErrorMiddleware re-raises after sending the 500; restless's
            fail-open path catches that and calls the app again on the same request.
            """

            def __init__(self, inner):
                self._inner = inner

            async def __call__(self, scope, receive, send):
                if scope.get("type") != "http":
                    await self._inner(scope, receive, send)
                    return
                if scope.get("_restless_app_invoked"):
                    orig = scope.get("_restless_app_exc")
                    if orig is not None:
                        raise orig
                    return
                scope["_restless_app_invoked"] = True
                try:
                    await self._inner(scope, receive, send)
                except Exception as exc:
                    scope["_restless_app_exc"] = exc
                    raise

        _restless_inner_app = app
        _restless_asgi = _restless_client.asgi(_RestlessOncePerRequest(_restless_inner_app))

        class _RestlessOutermostASGI:
            """Outermost capture layer; delegate attrs (e.g. routes) to the FastAPI stack."""

            async def __call__(self, scope, receive, send):
                await _restless_asgi(scope, receive, send)

            def __getattr__(self, name: str):
                return getattr(_restless_inner_app, name)

        app = _RestlessOutermostASGI()
    except Exception as _restless_exc:  # pragma: no cover
        logger.warning("Restless SDK unavailable: %s", _restless_exc)


if __name__ == "__main__":
    import uvicorn

    from internal.web_uvicorn import UVICORN_WEB_KWARGS

    port = int(os.environ.get("PORT", 50745))
    uvicorn.run("server:app", host="0.0.0.0", port=port, reload=True, **UVICORN_WEB_KWARGS)

