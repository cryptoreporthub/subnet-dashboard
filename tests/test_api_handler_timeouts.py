"""Regression: bare thread-offload handlers must return degraded JSON on timeout."""

from __future__ import annotations

import asyncio
import concurrent.futures
import threading
import time
from datetime import datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport

from internal.judges import council_routes
from internal.letter import routes as letter_routes
from server import app


@pytest.fixture(autouse=True)
def _private_simivision_cache(monkeypatch):
    """Give each test its own SimiVision cache so stubs never leak into other modules."""
    import server as srv

    deadline = time.time() + 10
    while time.time() < deadline and srv._SIMIVISION_BG_REFRESHING:
        time.sleep(0.02)
    if srv._SIMIVISION_BG_REFRESHING:
        pytest.fail("simivision refresh still running before test setup")
    monkeypatch.setattr(srv, "_SIMIVISION_CACHE", {"at": 0.0, "payload": None})
    monkeypatch.setattr(srv, "_SIMIVISION_BG_REFRESHING", False)
    yield
    deadline = time.time() + 5
    while time.time() < deadline and srv._SIMIVISION_BG_REFRESHING:
        time.sleep(0.02)
    assert not srv._SIMIVISION_BG_REFRESHING, "simivision refresh still running at teardown"


@pytest.fixture(autouse=True)
def _reset_daily_pick_flight():
    """Rank-1 coalesce reuses a process-global Future; don't leak hangs across tests."""
    import server as srv

    srv._DAILY_PICK_FLIGHT = None
    srv._DAILY_PICK_STASH = {}
    yield
    flight = srv._DAILY_PICK_FLIGHT
    if flight is not None:
        try:
            flight.result(timeout=5.0)
        except Exception:
            pass
    srv._DAILY_PICK_FLIGHT = None
    srv._DAILY_PICK_STASH = {}


def test_api_judges_timeout_returns_degraded(monkeypatch):
    """Cold miss returns busy immediately — request path never blocks on scoring."""
    council_routes._JUDGES_CACHE["payload"] = None
    council_routes._JUDGES_CACHE["at"] = 0.0
    council_routes._BG_REFRESHING.clear()
    monkeypatch.setattr(council_routes, "_load_judges_cache_file", lambda: None)
    monkeypatch.setattr(council_routes, "JUDGES_HANDLER_TIMEOUT", 0.05)
    kicked = {"n": 0}

    def _kick(cache, lock, build):
        kicked["n"] += 1

    monkeypatch.setattr(council_routes, "_kick_background_refresh", _kick)

    t0 = time.time()
    resp = TestClient(app).get("/api/judges")
    elapsed = time.time() - t0
    assert resp.status_code == 200
    assert elapsed < 1.0
    assert resp.json() == {
        "success": False,
        "error": "busy",
        "judges": [],
        "count": 0,
    }
    assert kicked["n"] == 1


def test_api_judges_timeout_returns_stale_cache(monkeypatch):
    monkeypatch.setattr(council_routes, "JUDGES_HANDLER_TIMEOUT", 0.05)
    stale = {"success": True, "judges": [{"netuid": 7}], "count": 1, "source": "registry"}
    council_routes._JUDGES_CACHE["payload"] = stale
    council_routes._JUDGES_CACHE["at"] = time.time() - 999
    council_routes._BG_REFRESHING.clear()
    monkeypatch.setattr(council_routes, "_kick_background_refresh", lambda *a, **k: None)

    def _slow():
        time.sleep(2)
        return {"success": True, "judges": [{"netuid": 1}], "count": 1}

    monkeypatch.setattr(council_routes, "_api_judges_sync_inner", _slow)
    resp = TestClient(app).get("/api/judges")
    assert resp.status_code == 200
    assert resp.json() == stale


def test_api_judges_ttl_miss_serves_stale_immediately(monkeypatch):
    monkeypatch.setattr(council_routes, "JUDGES_HANDLER_TIMEOUT", 0.05)
    stale = {"success": True, "judges": [{"netuid": 7}], "count": 1, "source": "registry"}
    council_routes._JUDGES_CACHE["payload"] = stale
    council_routes._JUDGES_CACHE["at"] = time.time() - 999
    council_routes._BG_REFRESHING.clear()
    kicked = {"n": 0}
    monkeypatch.setattr(
        council_routes,
        "_kick_background_refresh",
        lambda *a, **k: kicked.__setitem__("n", kicked["n"] + 1),
    )

    def _slow():
        time.sleep(2)
        return {"success": True, "judges": [{"netuid": 1}], "count": 1}

    monkeypatch.setattr(council_routes, "_api_judges_sync_inner", _slow)
    started = time.time()
    resp = TestClient(app).get("/api/judges")
    elapsed = time.time() - started
    assert resp.status_code == 200
    assert resp.json() == stale
    assert elapsed < 0.5
    assert kicked["n"] == 1


def test_api_judges_cold_miss_does_not_score_on_request_path(monkeypatch):
    council_routes._JUDGES_CACHE["payload"] = None
    council_routes._JUDGES_CACHE["at"] = 0.0
    council_routes._BG_REFRESHING.clear()
    monkeypatch.setattr(council_routes, "_load_judges_cache_file", lambda: None)
    called = {"score": 0}

    def _score(*a, **k):
        called["score"] += 1
        return []

    monkeypatch.setattr("internal.judges.subnet_judges.score_all_subnets", _score)
    monkeypatch.setattr(council_routes, "_kick_background_refresh", lambda *a, **k: None)

    resp = TestClient(app).get("/api/judges")
    assert resp.status_code == 200
    assert resp.json()["error"] == "busy"
    assert called["score"] == 0


def test_api_judges_cold_miss_serves_volume_stale(monkeypatch):
    council_routes._JUDGES_CACHE["payload"] = None
    council_routes._JUDGES_CACHE["at"] = 0.0
    council_routes._BG_REFRESHING.clear()
    file_payload = {
        "success": True,
        "judges": [{"netuid": 9}],
        "count": 1,
        "meta": {"count": 1},
    }
    monkeypatch.setattr(council_routes, "_load_judges_cache_file", lambda: file_payload)
    monkeypatch.setattr(council_routes, "_kick_background_refresh", lambda *a, **k: None)
    monkeypatch.setattr("internal.judges.subnet_judges.score_all_subnets", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no score")))

    resp = TestClient(app).get("/api/judges")
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    assert body["judges"][0]["netuid"] == 9
    assert body["meta"]["source"] == "volume_stale"


def test_api_judges_fresh_cache_returns_without_scoring(monkeypatch):
    cached = {"success": True, "judges": [{"netuid": 3}], "count": 1}
    council_routes._JUDGES_CACHE["payload"] = cached
    council_routes._JUDGES_CACHE["at"] = time.time()
    called = {"score": 0}

    def _score(*a, **k):
        called["score"] += 1
        return []

    monkeypatch.setattr("internal.judges.subnet_judges.score_all_subnets", _score)
    resp = TestClient(app).get("/api/judges")
    assert resp.status_code == 200
    assert resp.json() == cached
    assert called["score"] == 0


def test_score_all_judges_request_path_use_chain_false(monkeypatch):
    seen = {}

    def _score(subnets, market_context=None, use_chain=True):
        seen["use_chain"] = use_chain
        return [{"netuid": 1, "consensus": {"score": 0.5}}]

    monkeypatch.setattr("internal.judges.subnet_judges.score_all_subnets", _score)
    council_routes._score_all_judges([{"netuid": 1, "emission": 1.0}])
    assert seen.get("use_chain") is False


def test_api_learning_health_timeout_returns_degraded(monkeypatch):
    import asyncio

    import httpx

    import internal.learning.loop_health as loop_health
    import internal.learning.routes as learning_routes

    learning_routes._LEARNING_HEALTH_CACHE["payload"] = None
    learning_routes._LEARNING_HEALTH_CACHE["at"] = 0.0
    monkeypatch.setattr(learning_routes, "LEARNING_HEALTH_TIMEOUT", 0.05)

    def _slow():
        time.sleep(0.2)
        return {"status": "ok", "pending": 0}

    monkeypatch.setattr(loop_health, "build_learning_loop_health", _slow)

    async def _fetch():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            t0 = time.time()
            resp = await client.get("/api/learning/health")
            return resp, time.time() - t0

    resp, elapsed = asyncio.run(_fetch())

    assert resp.status_code == 200
    body = resp.json()
    assert body.get("status") == "degraded"
    assert body.get("meta", {}).get("source") == "timeout"
    assert body.get("error") == "timeout"
    assert elapsed < 1.0
    time.sleep(0.25)


def test_api_learning_health_malformed_payload_returns_degraded(monkeypatch):
    import internal.learning.loop_health as loop_health
    import internal.learning.routes as learning_routes

    learning_routes._LEARNING_HEALTH_CACHE["payload"] = None
    learning_routes._LEARNING_HEALTH_CACHE["at"] = 0.0
    monkeypatch.setattr(loop_health, "build_learning_loop_health", lambda: {"status": "ok"})

    resp = TestClient(app).get("/api/learning/health")

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "degraded"
    assert body["meta"]["source"] == "invalid_payload"
    assert body["error"] == "invalid_payload"
    assert set(body["ledger"]) >= {"required", "present", "gap"}


def test_api_learning_health_warm_cache_skips_builder(monkeypatch):
    import internal.learning.loop_health as loop_health
    import internal.learning.routes as learning_routes

    learning_routes._LEARNING_HEALTH_CACHE["payload"] = None
    learning_routes._LEARNING_HEALTH_CACHE["at"] = 0.0
    monkeypatch.setattr(learning_routes, "_LEARNING_HEALTH_CACHE_TTL", 60.0)
    calls = {"n": 0}

    def _build_once():
        calls["n"] += 1
        if calls["n"] > 1:
            raise AssertionError("cached health must not call builder twice")
        return {
            "status": "ok",
            "checked_at": "2026-08-07T00:00:00Z",
            "pending": 3,
            "last_resolver_tick": "2026-08-07T00:00:00Z",
            "resolver": {
                "running": True,
                "last_ok": True,
                "age_seconds": 0,
                "refresh_minutes": 15,
                "peer": "inline_worker",
            },
            "worker_peer": {"alive": True},
            "watchdog": {},
            "daily_pick": {},
            "ledger": {"required": False, "present": False, "gap": False},
            "snapshot_age_seconds": 0,
            "score_snapshot": {},
        }

    monkeypatch.setattr(loop_health, "build_learning_loop_health", _build_once)

    import internal.ops.bot_policy as bot_policy

    class _TickingDatetime(datetime):
        ticks = 0

        @classmethod
        def now(cls, tz=None):
            _TickingDatetime.ticks += 1
            return datetime(2026, 8, 7, 0, 0, 1, tzinfo=tz) + timedelta(
                seconds=0.5 * _TickingDatetime.ticks
            )

    monkeypatch.setattr(bot_policy, "datetime", _TickingDatetime)

    client = TestClient(app)
    first = client.get("/api/learning/health")
    second = client.get("/api/learning/health")

    assert first.status_code == 200
    assert second.status_code == 200
    first_body, second_body = first.json(), second.json()
    first_age = first_body["freshness"].pop("age_seconds")
    second_age = second_body["freshness"].pop("age_seconds")
    assert first_body == second_body
    assert (first_age, second_age) == (1.5, 2.0)
    assert calls["n"] == 1


def test_api_learning_health_timeout_includes_worker_peer(monkeypatch, tmp_path):
    import asyncio

    import httpx

    import internal.learning.loop_health as loop_health
    import internal.learning.routes as learning_routes

    learning_routes._LEARNING_HEALTH_CACHE["payload"] = None
    learning_routes._LEARNING_HEALTH_CACHE["at"] = 0.0
    monkeypatch.setattr(learning_routes, "LEARNING_HEALTH_TIMEOUT", 0.05)
    monkeypatch.setenv("WORKER_HEARTBEAT_PATH", str(tmp_path / ".worker_heartbeat"))
    monkeypatch.setenv("RUN_MODE", "web")
    monkeypatch.setenv("INLINE_WORKER", "1")
    monkeypatch.delenv("WORKER_SPLIT_V2", raising=False)

    from internal.worker_heartbeat import touch_heartbeat

    touch_heartbeat()

    def _slow():
        time.sleep(0.2)
        return {"status": "ok", "pending": 0}

    monkeypatch.setattr(loop_health, "build_learning_loop_health", _slow)

    async def _fetch():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get("/api/learning/health")

    resp = asyncio.run(_fetch())
    assert resp.status_code == 200
    body = resp.json()
    assert body.get("status") == "degraded"
    assert body.get("meta", {}).get("source") == "timeout"
    peer = body.get("worker_peer") or {}
    assert peer.get("expected") is True
    assert peer.get("alive") is True
    assert peer.get("source") == "file"
    assert peer.get("peer") == "inline_worker"
    time.sleep(0.25)


def test_learning_health_ok_while_judges_blocked(monkeypatch):
    council_routes._JUDGES_CACHE["payload"] = None
    council_routes._JUDGES_CACHE["at"] = 0.0
    council_routes._BG_REFRESHING.clear()
    gate = threading.Event()

    def _block():
        gate.wait(timeout=5)
        return {"success": True, "judges": [], "count": 0}

    monkeypatch.setattr(council_routes, "_api_judges_sync_inner", _block)

    client = TestClient(app)
    judges_thread = threading.Thread(target=lambda: client.get("/api/judges"))
    judges_thread.start()
    time.sleep(0.05)

    health = client.get("/api/learning/health")
    gate.set()
    judges_thread.join(timeout=5)

    assert health.status_code == 200
    body = health.json()
    assert "status" in body
    assert body.get("error") != "timeout"


def test_api_simivision_cold_miss_returns_busy_immediately(monkeypatch):
    import server as srv

    kicked = {"n": 0}

    def _kick():
        kicked["n"] += 1

    monkeypatch.setattr(srv, "_kick_simivision_background_refresh", _kick)

    t0 = time.time()
    resp = TestClient(app).get("/api/simivision")
    elapsed = time.time() - t0

    assert resp.status_code == 200
    assert elapsed < 1.0
    body = resp.json()
    assert body.get("meta", {}).get("source") == "busy"
    assert body.get("top") == []
    assert kicked["n"] == 1


def test_api_simivision_ttl_miss_serves_stale_immediately(monkeypatch):
    import server as srv

    stale = {"top": [{"netuid": 7, "name": "cached"}], "meta": {"count": 1, "source": "cache"}}
    srv._SIMIVISION_CACHE["payload"] = stale
    srv._SIMIVISION_CACHE["at"] = time.time() - 999
    kicked = {"n": 0}
    monkeypatch.setattr(
        srv, "_kick_simivision_background_refresh", lambda: kicked.__setitem__("n", kicked["n"] + 1)
    )

    t0 = time.time()
    resp = TestClient(app).get("/api/simivision")
    elapsed = time.time() - t0

    assert resp.status_code == 200
    assert resp.json() == stale
    assert elapsed < 0.5
    assert kicked["n"] == 1


def test_simivision_bg_success_clears_flag(monkeypatch):
    import server as srv

    warm = {
        "status": "success",
        "data": {"top": [{"netuid": 9, "name": "ok"}], "meta": {"count": 1, "source": "test"}},
    }
    monkeypatch.setattr(srv, "_simivision_build_inner", lambda: warm)

    srv._kick_simivision_background_refresh()
    deadline = time.time() + 3
    while time.time() < deadline and srv._SIMIVISION_BG_REFRESHING:
        time.sleep(0.05)

    assert srv._SIMIVISION_BG_REFRESHING is False
    assert srv._SIMIVISION_CACHE.get("payload") == warm


def test_simivision_bg_refresh_build_may_read_cached_rows(monkeypatch):
    import threading

    import server as srv

    monkeypatch.setattr(srv, "_SIMIVISION_LOCK", threading.Lock())
    warm = {"status": "success", "data": {"top": [], "meta": {"count": 0, "source": "test"}}}

    def _build():
        srv._simivision_weighing_rows_cached()
        return warm

    monkeypatch.setattr(srv, "_simivision_build_inner", _build)

    srv._kick_simivision_background_refresh()
    deadline = time.time() + 3
    while time.time() < deadline and srv._SIMIVISION_BG_REFRESHING:
        time.sleep(0.05)

    assert srv._SIMIVISION_BG_REFRESHING is False
    assert srv._SIMIVISION_CACHE.get("payload") == warm


def test_simivision_cache_reader_does_not_wait_on_running_build(monkeypatch):
    import threading

    import server as srv

    monkeypatch.setattr(srv, "_SIMIVISION_LOCK", threading.Lock())
    started, gate = threading.Event(), threading.Event()

    def _build():
        started.set()
        gate.wait(10)
        return {"status": "success", "data": {"top": []}}

    monkeypatch.setattr(srv, "_simivision_build_inner", _build)
    try:
        srv._kick_simivision_background_refresh()
        assert started.wait(3)
        reader = threading.Thread(target=srv._simivision_weighing_rows_cached, daemon=True)
        reader.start()
        reader.join(1.0)
        assert not reader.is_alive(), "cache reader blocked behind a running build"
    finally:
        gate.set()
        deadline = time.time() + 3
        while time.time() < deadline and srv._SIMIVISION_BG_REFRESHING:
            time.sleep(0.05)


def test_score_universe_avoids_soul_map_deepcopy_storm(tmp_path, monkeypatch):
    """Scoring 20 subnets must not deepcopy soul_map hundreds of times."""
    import copy

    import internal.store.soul_map_io as soul_map_io
    from internal.council.score_cache import clear_score_cache, score_universe
    from internal.council.state_vector import score_subnet_for_day, score_subnet_for_hour
    from internal.store.soul_map_io import write_soul_map

    soul_path = tmp_path / "soul_map.json"
    write_soul_map(
        lambda blob: blob.update({"adversarial_state": {"impact_strength": 1.0}}),
        path=str(soul_path),
    )
    monkeypatch.setattr("internal.council.weights.SOUL_MAP_PATH", str(soul_path))

    deepcopies = {"n": 0}
    real_deepcopy = copy.deepcopy

    def counting_deepcopy(x, *a, **k):
        if isinstance(x, dict) and ("adversarial_state" in x or "soul_map_state" in x):
            deepcopies["n"] += 1
        return real_deepcopy(x, *a, **k)

    monkeypatch.setattr(soul_map_io.copy, "deepcopy", counting_deepcopy)
    monkeypatch.setattr(copy, "deepcopy", counting_deepcopy)

    clear_score_cache()
    rows = [
        {
            "netuid": i,
            "name": f"SN{i}",
            "emission": 1.0,
            "apy": 10.0,
            "price_change_24h": 1.0,
            "market_cap": 10000,
        }
        for i in range(1, 21)
    ]
    t0 = time.time()
    hour, day = score_universe(
        rows,
        {"tao_change_24h": 0.0, "weights": {}},
        score_hour=score_subnet_for_hour,
        score_day=score_subnet_for_day,
    )
    elapsed = time.time() - t0
    assert len(day) == 20
    assert len(hour) == 20
    # Before fix: ~280 soul_map deepcopies and multi-second CPU. Bound generously.
    assert deepcopies["n"] < 20, deepcopies["n"]
    assert elapsed < 5.0, elapsed


def test_api_mindmap_summary_cold_miss_returns_success_quickly(monkeypatch):
    from internal.learning import routes as learning_routes

    learning_routes._MINDMAP_SUMMARY_CACHE["payload"] = None
    learning_routes._MINDMAP_SUMMARY_CACHE["at"] = 0.0

    t0 = time.time()
    resp = TestClient(app).get("/api/mindmap/summary")
    elapsed = time.time() - t0

    assert resp.status_code == 200
    assert elapsed < 1.0
    body = resp.json()
    assert body.get("status") == "success"
    assert "data" in body
    assert isinstance(body.get("data", {}).get("dpick", {}).get("shortlist"), list)


def test_api_mindmap_summary_fresh_cache_returns_without_rebuild(monkeypatch):
    from internal.learning import routes as learning_routes

    cached = {
        "status": "success",
        "data": {"dpick": {"shortlist": [{"netuid": 3}]}},
    }
    learning_routes._MINDMAP_SUMMARY_CACHE["payload"] = cached
    learning_routes._MINDMAP_SUMMARY_CACHE["at"] = time.time()
    built = {"n": 0}

    def _boom():
        built["n"] += 1
        raise AssertionError("fresh TTL must short-circuit without rebuild")

    monkeypatch.setattr(learning_routes, "_build_mindmap_summary", _boom)

    t0 = time.time()
    resp = TestClient(app).get("/api/mindmap/summary")
    elapsed = time.time() - t0

    assert resp.status_code == 200
    assert resp.json() == cached
    assert elapsed < 0.5
    assert built["n"] == 0


def test_api_mindmap_summary_ttl_miss_rebuilds_inline(monkeypatch):
    from internal.learning import routes as learning_routes

    stale = {
        "status": "success",
        "data": {"dpick": {"shortlist": [{"netuid": 7}]}},
    }
    learning_routes._MINDMAP_SUMMARY_CACHE["payload"] = stale
    learning_routes._MINDMAP_SUMMARY_CACHE["at"] = time.time() - 999

    t0 = time.time()
    resp = TestClient(app).get("/api/mindmap/summary")
    elapsed = time.time() - t0

    assert resp.status_code == 200
    assert elapsed < 1.0
    body = resp.json()
    assert body.get("status") == "success"
    assert "data" in body


def test_api_mindmap_summary_does_not_call_get_or_create_today_pick(monkeypatch):
    from internal.learning import routes as learning_routes

    def _boom(*_args, **_kwargs):
        raise AssertionError("get_or_create_today_pick must not run on mindmap summary")

    monkeypatch.setattr(
        "internal.council.daily_pick_engine.get_or_create_today_pick",
        _boom,
    )
    monkeypatch.setattr(
        "internal.learning.dpick_shortlist.build_deliberation_shortlist",
        _boom,
    )

    learning_routes._build_mindmap_summary()

    learning_routes._MINDMAP_SUMMARY_CACHE["payload"] = None
    learning_routes._MINDMAP_SUMMARY_CACHE["at"] = 0.0

    resp = TestClient(app).get("/api/mindmap/summary")
    assert resp.status_code == 200
    body = resp.json()
    assert body.get("status") == "success"


def test_api_mindmap_summary_does_not_call_learning_snapshot(monkeypatch):
    from internal.learning import routes as learning_routes

    def _boom():
        raise AssertionError("_learning_snapshot must not run on mindmap summary")

    monkeypatch.setattr(learning_routes, "_learning_snapshot", _boom)

    learning_routes._MINDMAP_SUMMARY_CACHE["payload"] = None
    learning_routes._MINDMAP_SUMMARY_CACHE["at"] = 0.0

    t0 = time.time()
    resp = TestClient(app).get("/api/mindmap/summary")
    elapsed = time.time() - t0

    assert resp.status_code == 200
    assert elapsed < 1.0
    assert resp.json().get("status") == "success"


def test_api_letter_weekly_timeout_returns_degraded(monkeypatch):
    monkeypatch.setattr(letter_routes, "LETTER_HANDLER_TIMEOUT", 0.05)

    def _slow():
        time.sleep(2)
        return {"status": "ok", "empty": False, "week_of": "2026-01-01", "markdown": "x"}

    monkeypatch.setattr(letter_routes, "build_weekly_letter", _slow)
    resp = TestClient(app).get("/api/letter/weekly")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "timeout"
    assert body["empty"] is True
    assert body["markdown"] == ""


def test_api_mindmap_state_timeout_returns_degraded(monkeypatch):
    import internal.learning.routes as learning_routes

    monkeypatch.setattr(learning_routes, "MINDMAP_STATE_HANDLER_TIMEOUT", 0.05)

    def _slow():
        time.sleep(2)
        return {"status": "success", "trail": [{"netuid": 1}], "trail_count": 1}

    monkeypatch.setattr(
        "internal.learning.mindmap_aggregator.build_mindmap_state", _slow
    )
    resp = TestClient(app).get("/api/mindmap/state")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "timeout"
    assert body["trail"] == []
    assert body["summaries"] == {}


def test_api_mindmap_state_timeout_serves_stale_cache(monkeypatch):
    import internal.learning.mindmap_aggregator as agg
    import internal.learning.routes as learning_routes

    stale = {
        "status": "success",
        "trail": [{"netuid": 7}],
        "trail_count": 1,
        "summaries": {"council": {"text": "cached"}},
    }
    monkeypatch.setattr(agg, "_LAST_GOOD_STATE", stale)
    monkeypatch.setattr(learning_routes, "MINDMAP_STATE_HANDLER_TIMEOUT", 0.05)

    def _slow():
        time.sleep(2)
        return {"status": "success", "trail": [], "trail_count": 0}

    monkeypatch.setattr("internal.learning.mindmap_aggregator.build_mindmap_state", _slow)
    resp = TestClient(app).get("/api/mindmap/state")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "cached"
    assert body["trail"] == stale["trail"]


def test_api_mindmap_graph_timeout_returns_degraded(monkeypatch):
    import internal.mindmap.routes as graph_routes

    monkeypatch.setattr(graph_routes, "MINDMAP_GRAPH_HANDLER_TIMEOUT", 0.05)
    monkeypatch.setattr(graph_routes, "_cache", {})
    monkeypatch.setattr(graph_routes, "_build_locks", {})

    def _slow(focus=None):
        time.sleep(2)
        return {"status": "success", "nodes": [{"id": "sn:1"}], "edges": []}

    monkeypatch.setattr(graph_routes, "_cached_or_build", _slow)
    def _boom(*_a, **_k):
        raise AssertionError("timeout path must not build integration_status on the loop")

    monkeypatch.setattr(
        "internal.learning.mindmap_aggregator._build_integration_status",
        _boom,
    )
    resp = TestClient(app).get("/api/mindmap/graph")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "timeout"
    assert body["nodes"] == []
    assert body.get("integration_status") == {}


def test_api_mindmap_graph_timeout_serves_stale_cache(monkeypatch):
    import internal.mindmap.routes as graph_routes

    monkeypatch.setattr(graph_routes, "MINDMAP_GRAPH_HANDLER_TIMEOUT", 0.05)
    stale = {
        "status": "success",
        "nodes": [{"id": "sn:7", "kind": "subnet"}],
        "edges": [],
        "integration_status": {"council_trail": "closed"},
    }
    monkeypatch.setattr(
        graph_routes,
        "_cache",
        {None: {"at": time.time() - 999, "data": stale}},
    )
    monkeypatch.setattr(graph_routes, "_build_locks", {})

    def _slow(focus=None):
        time.sleep(2)
        return {"status": "success", "nodes": [{"id": "sn:1"}], "edges": []}

    monkeypatch.setattr(graph_routes, "_cached_or_build", _slow)
    resp = TestClient(app).get("/api/mindmap/graph")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "cached"
    assert body["nodes"] == stale["nodes"]


def test_api_mindmap_story_path_timeout_returns_degraded(monkeypatch):
    import internal.learning.routes as learning_routes

    monkeypatch.setattr(learning_routes, "_STORY_PATH_CACHE", {"at": 0.0, "payload": None})
    monkeypatch.setattr(learning_routes, "MINDMAP_STORY_PATH_HANDLER_TIMEOUT", 0.05)

    def _slow():
        time.sleep(2)
        return {
            "status": "success",
            "data_available": True,
            "steps": [{"id": "signals"}],
        }

    monkeypatch.setattr(learning_routes, "_build_mindmap_story_path", _slow)
    resp = TestClient(app).get("/api/mindmap/story-path")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "timeout"
    assert body["data_available"] is False
    assert body["steps"] == []


def test_api_mindmap_story_path_timeout_serves_stale_cache(monkeypatch):
    import internal.learning.routes as learning_routes

    stale = {
        "status": "success",
        "data_available": True,
        "steps": [{"id": "council", "title": "BUY Foo"}],
    }
    monkeypatch.setattr(
        learning_routes,
        "_STORY_PATH_CACHE",
        {"at": time.time() - 999, "payload": stale},
    )
    monkeypatch.setattr(learning_routes, "MINDMAP_STORY_PATH_HANDLER_TIMEOUT", 0.05)

    def _slow():
        time.sleep(2)
        return {"status": "success", "data_available": True, "steps": []}

    monkeypatch.setattr(learning_routes, "_build_mindmap_story_path", _slow)
    resp = TestClient(app).get("/api/mindmap/story-path")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "cached"
    assert body["steps"] == stale["steps"]


def test_daily_pick_timeout_is_stale_not_fresh_hold(monkeypatch):
    """Timeout HOLD must be marked stale — never a clean scheduler HOLD."""
    import server as srv

    monkeypatch.setattr(srv, "PICK_READ_TIMEOUT", 0.05)
    release = threading.Event()

    def _hang(_path=None):
        release.wait(timeout=5)
        return []

    monkeypatch.setattr("internal.council.daily_pick_engine._load", _hang)
    monkeypatch.setattr(
        "internal.council.daily_pick_engine._save",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("timeout must not persist")),
    )

    try:
        t0 = time.time()
        resp = TestClient(app).get("/api/daily-pick")
        elapsed = time.time() - t0
        assert resp.status_code == 200
        assert elapsed < 1.0
        body = resp.json()
        assert body["status"] == "timeout"
        assert body["action"] == "HOLD"
        assert body["pick"] is None
        assert (body.get("_meta") or {}).get("stale") is True
        assert "busy" in (body.get("reason") or "")
    finally:
        release.set()


def test_daily_pick_cached_hit_skips_scoring_engine(monkeypatch):
    import server as srv
    from internal.council.daily_pick_engine import _today_str

    def _boom(*_a, **_k):
        raise AssertionError("cached daily-pick GET must not call the scoring engine")

    monkeypatch.setattr("internal.council.daily_pick_engine.get_or_create_today_pick", _boom)
    monkeypatch.setattr("internal.council.daily_pick.select_daily_pick", _boom)
    monkeypatch.setattr(srv, "get_or_create_today_pick", _boom)
    monkeypatch.setattr(
        "internal.council.daily_pick_engine._find_today",
        lambda _rows: {
            "date": _today_str(),
            "status": "ok",
            "action": "HOLD",
            "reason": "Directional conflict: council signal is bearish; no LONG published.",
            "candidate": {"subnet": {"netuid": 78, "name": "SN78"}},
            "pick": None,
        },
    )

    t0 = time.time()
    resp = TestClient(app).get("/api/daily-pick")
    elapsed = time.time() - t0
    assert resp.status_code == 200
    assert elapsed < 1.0
    body = resp.json()
    assert body["status"] != "timeout"
    assert body["action"] == "HOLD"
    assert "Directional conflict" in (body.get("reason") or "")
    assert (body.get("_meta") or {}).get("stale") is False


def test_daily_pick_enrich_timeout_returns_stored_hold_not_timeout(monkeypatch):
    """Slow lite enrich must not rewrite a scheduler HOLD into timeout HOLD."""
    import server as srv
    from internal.council.daily_pick_engine import _today_str

    monkeypatch.setattr(srv, "PICK_READ_TIMEOUT", 0.05)
    stored = {
        "date": _today_str(),
        "status": "ok",
        "action": "HOLD",
        "reason": "Directional conflict: council signal is bearish; no LONG published.",
        "candidate": {"subnet": {"netuid": 78, "name": "SN78"}},
        "pick": None,
    }
    monkeypatch.setattr(
        "internal.council.daily_pick_engine._find_today", lambda _rows: stored
    )
    release = threading.Event()

    def _slow_enrich(payload):
        release.wait(timeout=5)
        return payload

    monkeypatch.setattr(srv, "_enrich_daily_pick_payload_lite", _slow_enrich)
    try:
        t0 = time.time()
        resp = TestClient(app).get("/api/daily-pick")
        elapsed = time.time() - t0
        assert resp.status_code == 200
        assert elapsed < 1.0
        body = resp.json()
        assert body["status"] != "timeout"
        assert body["action"] == "HOLD"
        assert "Directional conflict" in (body.get("reason") or "")
        assert body.get("candidate")
    finally:
        release.set()


def test_daily_pick_ignores_saturated_dashboard_executor(monkeypatch):
    """Hydrate GET uses the pick-read pool — a jammed scoring pool must not 8s-wait."""
    import server as srv
    from internal.council.daily_pick_engine import _today_str

    release = threading.Event()

    def _block():
        release.wait(timeout=5)

    futs = [srv._DASHBOARD_EXECUTOR.submit(_block) for _ in range(8)]
    monkeypatch.setattr(
        "internal.council.daily_pick_engine._find_today",
        lambda _rows: {
            "date": _today_str(),
            "action": "HOLD",
            "candidate": {"subnet": {"netuid": 3}},
        },
    )
    try:
        t0 = time.time()
        with TestClient(app) as client:
            resp = client.get("/api/daily-pick")
            health = client.get("/health")
        elapsed = time.time() - t0
        assert elapsed < 1.0
        assert resp.status_code == 200
        body = resp.json()
        assert body.get("status") != "timeout"
        assert body.get("candidate") or body.get("pick")
        assert health.status_code == 200
        assert health.text.strip() == "OK"
    finally:
        release.set()
        for fut in futs:
            fut.result(timeout=6)


def test_daily_pick_full_query_stays_on_pick_read_pool(monkeypatch):
    """?full=true must not opt back into the 8s scoring executor or subnet hydrate."""
    import server as srv
    from internal.council.daily_pick_engine import _today_str

    def _boom(*_a, **_k):
        raise AssertionError("full=true must not hydrate subnets or full-enrich")

    monkeypatch.setattr(srv, "_get_subnets_hydrate", _boom)
    monkeypatch.setattr(srv, "_enrich_daily_pick_payload", _boom)
    monkeypatch.setattr(
        "internal.council.daily_pick_engine.get_or_create_today_pick",
        _boom,
    )
    srv._DAILY_PICK_FLIGHT = None
    srv._DAILY_PICK_STASH = {}
    release = threading.Event()

    def _block():
        release.wait(timeout=5)

    futs = [srv._DASHBOARD_EXECUTOR.submit(_block) for _ in range(8)]
    monkeypatch.setattr(
        "internal.council.daily_pick_engine._find_today",
        lambda _rows: {
            "date": _today_str(),
            "action": "HOLD",
            "candidate": {"subnet": {"netuid": 3}},
        },
    )
    try:
        t0 = time.time()
        with TestClient(app) as client:
            resp = client.get("/api/daily-pick", params={"full": "true"})
            health = client.get("/health")
        elapsed = time.time() - t0
        assert elapsed < 1.0
        assert resp.status_code == 200
        body = resp.json()
        assert body.get("status") != "timeout"
        assert body.get("candidate") or body.get("pick")
        assert health.status_code == 200
    finally:
        release.set()
        for fut in futs:
            fut.result(timeout=6)


def test_daily_pick_stage_timing_on_fast_degraded(monkeypatch, caplog):
    import logging

    import server as srv

    monkeypatch.setenv("DAILY_PICK_STAGE_TIMING", "1")
    monkeypatch.setattr("internal.council.daily_pick_engine._find_today", lambda _rows: None)
    caplog.set_level(logging.INFO, logger="server")
    resp = TestClient(app).get("/api/daily-pick")
    assert resp.status_code == 200
    assert resp.json()["status"] == "pending"
    assert "daily_pick_stage" in caplog.text
    assert "hydrate_get_miss" in caplog.text


def test_daily_pick_concurrent_gets_single_flight(monkeypatch):
    """n=8 overlapping hydrates share one load; HTTP GET 200; elapsed ≪ 0.5s × 8.

    Starlette TestClient / httpx ASGITransport run requests serially, so
    overlap is the handler's coalesce (same path GET uses) plus one HTTP GET.
    """
    import server as srv

    srv._DAILY_PICK_FLIGHT = None
    srv._DAILY_PICK_STASH = {}
    calls = {"n": 0}
    stored = {
        "date": "2099-01-01",
        "status": "ok",
        "action": "HOLD",
        "reason": "Directional conflict: council signal is bearish; no LONG published.",
        "candidate": {"subnet": {"netuid": 78, "name": "SN78"}},
        "pick": None,
    }
    ready = threading.Barrier(8)

    def _slow_hydrate(stash):
        calls["n"] += 1
        time.sleep(0.15)
        payload = dict(stored)
        stash["payload"] = payload
        return payload

    monkeypatch.setattr(srv, "_hydrate_daily_pick_lite", _slow_hydrate)
    monkeypatch.setattr(srv, "PICK_READ_TIMEOUT", 0.5)

    def _join(_i):
        ready.wait(timeout=2)
        fut, _stash = srv._coalesce_daily_pick_flight()
        return fut.result(timeout=3)

    t0 = time.time()
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        payloads = list(pool.map(_join, range(8)))
    elapsed = time.time() - t0
    assert elapsed < 1.0
    assert calls["n"] == 1
    assert all(isinstance(p, dict) and p.get("candidate") for p in payloads)
    assert all(p.get("status") != "timeout" for p in payloads)

    async def _eight_handlers():
        return await asyncio.gather(*[srv.api_daily_pick(full=False) for _ in range(8)])

    srv._DAILY_PICK_FLIGHT = None
    srv._DAILY_PICK_STASH = {}
    calls["n"] = 0
    handler_payloads = asyncio.run(_eight_handlers())
    assert calls["n"] == 1
    assert all(isinstance(p, dict) and p.get("candidate") for p in handler_payloads)
    assert all(p.get("status") != "timeout" for p in handler_payloads)

    with TestClient(app) as client:
        resp = client.get("/api/daily-pick")
    assert resp.status_code == 200
    assert resp.json().get("status") != "timeout"


def test_simivision_concurrent_kicks_start_one_build(monkeypatch):
    import threading

    import server as srv

    builds = []
    started, gate = threading.Event(), threading.Event()

    def _build():
        builds.append(1)
        started.set()
        gate.wait(10)
        return {"status": "success", "data": {"top": []}}

    monkeypatch.setattr(srv, "_simivision_build_inner", _build)
    try:
        srv._kick_simivision_background_refresh()
        assert started.wait(3)
        kickers = [threading.Thread(target=srv._kick_simivision_background_refresh) for _ in range(20)]
        for k in kickers:
            k.start()
        for k in kickers:
            k.join(3)
        assert len(builds) == 1
    finally:
        gate.set()
        deadline = time.time() + 3
        while time.time() < deadline and srv._SIMIVISION_BG_REFRESHING:
            time.sleep(0.05)
