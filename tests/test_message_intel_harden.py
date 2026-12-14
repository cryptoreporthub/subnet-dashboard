"""Hardening: heartbeat refresh, netuid enrichment, telegram pump chip."""

from __future__ import annotations

import os
import stat
import threading
import time
from datetime import datetime, timezone
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from server import app


_TRACKED: list = []
_JOIN_BUDGET = 5.0


def _track(thread, *events):
    """Register a test-started thread and the events that release it for teardown."""
    _TRACKED.append((thread, events))


def _join_tracked():
    leaked = []
    for thread, events in _TRACKED:
        for event in events:
            event.set()
        thread.join(timeout=_JOIN_BUDGET)
        if thread.is_alive():
            leaked.append(thread.name)
    _TRACKED.clear()
    return leaked


def _isolation_body(monkeypatch, tmp_path):
    from internal.message_intel import listener_service
    from internal.message_intel.store import reset_db_cache

    monkeypatch.setenv(
        "MESSAGE_INTEL_LISTENER_HEARTBEAT", str(tmp_path / ".message_intel_listener")
    )
    listener_service._stop_listener_watchdog(join_timeout=_JOIN_BUDGET)
    listener_service._stop_heartbeat_loop(join_timeout=_JOIN_BUDGET)
    reset_db_cache()
    listener_service._clear_forced_backfill_cache()
    try:
        yield
    finally:
        for name in dir(listener_service):
            if name.startswith("_test_pause_"):
                event = getattr(listener_service, name)
                if event is not None:
                    event.set()
        leaked = _join_tracked()
        watchdog_stopped = listener_service._stop_listener_watchdog(join_timeout=_JOIN_BUDGET)
        heartbeat_stopped = listener_service._stop_heartbeat_loop(join_timeout=_JOIN_BUDGET)
        listener_service._pending_start_backfill = False
        listener_service._feed_stale_watchdog_strikes = 0
        listener_service._watchdog_strike_generation = -1
        listener_service._watchdog_strike_listener_id = 0
        listener_service._listener = None
        listener_service._clear_forced_backfill_cache()
        listener_service._test_reached_after_recovery = None
        listener_service._test_pause_after_recovery = None
        listener_service._test_reached_before_strike_increment = None
        listener_service._test_pause_before_strike_increment = None
        listener_service._test_reached_before_strike_clear = None
        listener_service._test_pause_before_strike_clear = None
        listener_service._test_reached_before_restart = None
        listener_service._test_pause_before_restart = None
        reset_db_cache()
        assert not leaked, f"tracked test threads outlived teardown: {leaked}"
        assert watchdog_stopped and heartbeat_stopped, "listener service threads outlived teardown"


@pytest.fixture(autouse=True)
def _listener_service_isolation(monkeypatch, tmp_path):
    yield from _isolation_body(monkeypatch, tmp_path)


def test_isolation_setup_does_not_skip_teardown_when_a_stop_reports_a_survivor(tmp_path):
    from internal.message_intel import listener_service

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(listener_service, "_stop_listener_watchdog", lambda **_: False)
        mp.setattr(listener_service, "_stop_heartbeat_loop", lambda **_: False)
        isolation = _isolation_body(mp, tmp_path)
        next(isolation)
        listener_service._pending_start_backfill = True
        with pytest.raises(AssertionError):
            next(isolation)
        assert listener_service._pending_start_backfill is False


@pytest.fixture
def intel_env(tmp_path, monkeypatch):
    db_path = str(tmp_path / "message_intel.db")
    monkeypatch.setenv("MESSAGE_INTEL_DB", db_path)
    from internal.message_intel import store

    store.reset_db_cache()
    yield {"db_path": db_path}


@pytest.fixture
def client(intel_env):
    with TestClient(app) as c:
        yield c


def test_list_messages_enriches_netuid(client):
    payload = {
        "source": "telegram",
        "group_name": "SubnetAlpha",
        "content": "Subnet 7 is extremely bullish with strong emission growth!",
        "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "author_id": "u1",
        "author_name": "Alpha",
    }
    with patch("internal.message_intel.engine._load_pipeline") as mock_pipe:
        from message_intel.nlp_engine import NLPAnalyzer

        mock_pipe.return_value = (
            NLPAnalyzer(),
            type("PT", (), {"db": None, "snapshot": lambda *a, **k: None})(),
        )
        assert client.post("/api/message-intel/ingest", json=payload).json()["status"] == "success"

    listed = client.get("/api/message-intel?limit=5").json()
    assert listed["status"] == "success"
    assert listed["count"] >= 1
    row = listed["messages"][0]
    assert row.get("netuid") == 7
    trending = listed.get("meta", {}).get("trending") or []
    if trending:
        assert "heat" in trending[0]
        assert "avg_conviction" in trending[0]


def test_telegram_chip_from_chatter():
    from internal.learning.pump_alert import _telegram_chip

    assert _telegram_chip({}) is None
    assert _telegram_chip({"signal_snapshot": {"chatter_intensity": 0.05}}) is None
    chip = _telegram_chip({"signal_snapshot": {"chatter_intensity": 0.72}})
    assert chip and "Telegram hot" in chip
    warm = _telegram_chip({"signal_snapshot": {"chatter_intensity": 0.4}})
    assert warm and "warming" in warm


def test_heartbeat_touch_on_ingest_path(monkeypatch, tmp_path):
    from internal.message_intel import listener_service

    hb = tmp_path / ".hb"
    monkeypatch.setenv("MESSAGE_INTEL_LISTENER_HEARTBEAT", str(hb))
    listener_service._touch_listener_heartbeat()
    assert hb.exists()
    first = hb.read_text(encoding="utf-8")
    listener_service._touch_listener_heartbeat()
    second = hb.read_text(encoding="utf-8")
    assert "ts" in second
    assert first  # file still valid JSON payload


def test_live_stats_includes_last_message_age(client):
    payload = {
        "source": "telegram",
        "group_name": "SubnetAlpha",
        "content": "Subnet 7 is extremely bullish!",
        "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "message_id": "9001",
        "group_id": "-1001",
    }
    with patch("internal.message_intel.engine._load_pipeline") as mock_pipe:
        from message_intel.nlp_engine import NLPAnalyzer

        mock_pipe.return_value = (
            NLPAnalyzer(),
            type("PT", (), {"db": None, "snapshot": lambda *a, **k: None})(),
        )
        client.post("/api/message-intel/ingest", json=payload)
    from internal.message_intel.store import live_stats

    stats = live_stats()
    assert stats.get("last_message_at")
    assert stats.get("last_message_age_seconds") is not None


def _alive_thread():
    class _Thr:
        def __init__(self):
            self._alive = True

        def is_alive(self):
            return self._alive

        def join(self, timeout=None):
            self._alive = False

    return _Thr()


def _backfill_ready_listener(**overrides):
    base = {
        "_running": True,
        "_thread": _alive_thread(),
        "group_connected": True,
        "_monitor_entity": object(),
        "_loop": object(),
        "_client": object(),
    }
    base.update(overrides)

    class _Fake:
        pass

    fake = _Fake()
    for key, val in base.items():
        setattr(fake, key, val)
    return fake


def test_listener_backfill_when_feed_stale(monkeypatch):
    from internal.message_intel import listener_service

    monkeypatch.setenv("TELEGRAM_FEED_STALE_SECONDS", "60")
    monkeypatch.setenv("TELEGRAM_BACKFILL_INTERVAL_SECONDS", "0")
    listener_service._last_backfill_attempt = 0.0
    listener_service._last_backfill_outcome = None
    listener_service._last_backfill_outcome_at = 0.0

    fake = _backfill_ready_listener()
    fake.called = False

    def trigger_backfill(self, limit=None):
        self.called = True
        return True

    fake.trigger_backfill = lambda limit=None: trigger_backfill(fake, limit)
    listener_service._listener = fake
    monkeypatch.setattr(
        listener_service,
        "_feed_stale_fields",
        lambda: {"feed_stale": True, "last_message_age_seconds": 9999.0},
    )
    assert listener_service._maybe_backfill_if_stale()
    assert fake.called
    listener_service._listener = None


def test_listener_start_backfill_deferred_until_ready(monkeypatch):
    from internal.message_intel import listener_service

    monkeypatch.setenv("TELEGRAM_GAP_BACKFILL_SECONDS", "60")
    listener_service._last_backfill_attempt = 0.0
    listener_service._last_backfill_outcome = None
    listener_service._last_backfill_outcome_at = 0.0
    listener_service._pending_start_backfill = True

    fake = _backfill_ready_listener(group_connected=False, _monitor_entity=None)
    fake.called = False
    fake.trigger_backfill = lambda limit=None: setattr(fake, "called", True) or True
    listener_service._listener = fake
    monkeypatch.setattr(
        listener_service,
        "_feed_stale_fields",
        lambda: {"feed_stale": False, "last_message_age_seconds": 120.0},
    )
    listener_service._maybe_backfill_on_listener_start()
    assert not fake.called
    assert listener_service._last_backfill_attempt == 0.0
    assert listener_service._pending_start_backfill

    fake.group_connected = True
    fake._monitor_entity = object()
    listener_service._maybe_backfill_on_listener_start()
    assert fake.called
    assert not listener_service._pending_start_backfill
    listener_service._listener = None


def test_listener_start_backfill_when_gap_old(monkeypatch):
    from internal.message_intel import listener_service

    monkeypatch.setenv("TELEGRAM_GAP_BACKFILL_SECONDS", "60")
    listener_service._last_backfill_attempt = 0.0
    listener_service._listener_generation = 2
    listener_service._clear_forced_backfill_cache()
    listener_service._pending_start_backfill = True

    fake = _backfill_ready_listener()
    fake.called = False
    fake.trigger_backfill = lambda limit=None: setattr(fake, "called", True) or True
    listener_service._listener = fake
    monkeypatch.setattr(
        listener_service,
        "_feed_stale_fields",
        lambda: {"feed_stale": False, "last_message_age_seconds": 120.0},
    )
    listener_service._maybe_backfill_on_listener_start()
    assert fake.called
    listener_service._listener = None


def _watchdog_lifecycle_env(monkeypatch):
    from internal.message_intel import listener_service

    monkeypatch.setenv("MESSAGE_INTEL_LISTENER", "auto")
    monkeypatch.setenv("TELEGRAM_API_ID", "12345")
    monkeypatch.setenv("TELEGRAM_API_HASH", "deadbeef")
    monkeypatch.setenv("TELEGRAM_FEED_STALE_SECONDS", "60")
    monkeypatch.setenv("TELEGRAM_FEED_STALE_RESTART_SECONDS", "100")
    monkeypatch.setenv("TELEGRAM_BACKFILL_INTERVAL_SECONDS", "0")
    monkeypatch.setattr(
        "internal.message_intel.session.telegram_session_arg",
        lambda: "fake-session",
    )
    monkeypatch.setattr(
        "internal.message_intel.session.has_telegram_session",
        lambda: True,
    )
    listener_service._feed_stale_watchdog_strikes = 0
    listener_service._last_backfill_attempt = 0.0
    listener_service._last_backfill_outcome = None
    listener_service._last_backfill_outcome_at = 0.0
    listener_service._pending_start_backfill = False
    listener_service._listener = None
    assert listener_service._stop_listener_watchdog(join_timeout=5.0)
    assert listener_service._stop_heartbeat_loop(join_timeout=5.0)
    listener_service._listener_generation = 0
    listener_service._clear_forced_backfill_cache()
    return listener_service


def test_feed_stale_watchdog_restart_real_lifecycle(monkeypatch):
    instances = []

    class _StubTelegramListener:
        def __init__(self, **kwargs):
            self._running = False
            self._thread = None
            self.group_connected = True
            self._monitor_entity = object()
            self._loop = object()
            self._client = object()
            self.stop_calls = 0
            instances.append(self)

        def start(self):
            self._running = True
            self._thread = _alive_thread()
            return True

        def stop(self):
            self.stop_calls += 1
            self._running = False
            if self._thread is not None:
                self._thread.join()

        def trigger_backfill(self, limit=None):
            return False

    monkeypatch.setattr(
        "message_intel.telegram_listener.TelegramListener",
        _StubTelegramListener,
    )
    listener_service = _watchdog_lifecycle_env(monkeypatch)
    monkeypatch.setattr(
        listener_service,
        "_feed_stale_fields",
        lambda: {"feed_stale": True, "last_message_age_seconds": 5000.0},
    )

    assert listener_service.start_message_intel_listeners() is True
    first = instances[0]
    assert first._running

    listener_service._maybe_restart_listener_if_feed_stale()
    assert first.stop_calls == 0
    listener_service._maybe_restart_listener_if_feed_stale()
    assert first.stop_calls >= 1
    assert len(instances) >= 2
    assert instances[-1] is not first
    assert listener_service._listener is instances[-1]
    listener_service.stop_message_intel_listeners()


def test_feed_stale_watchdog_no_strike_on_quiet_group_empty_scan(monkeypatch):
    listener_service = _watchdog_lifecycle_env(monkeypatch)

    class _QuietListener:
        _running = True
        _thread = _alive_thread()
        group_connected = True
        _monitor_entity = object()
        _loop = object()
        _client = object()

        def trigger_backfill(self, limit=None):
            return True

        def stop(self):
            self._running = False

    quiet = _QuietListener()
    listener_service._listener = quiet
    monkeypatch.setattr(
        listener_service,
        "_feed_stale_fields",
        lambda: {"feed_stale": True, "last_message_age_seconds": 5000.0},
    )

    for _ in range(4):
        listener_service._maybe_restart_listener_if_feed_stale()
    assert listener_service._feed_stale_watchdog_strikes == 0
    assert quiet._running
    listener_service._listener = None


def test_feed_stale_watchdog_strikes_when_backfill_raises(monkeypatch):
    listener_service = _watchdog_lifecycle_env(monkeypatch)
    monkeypatch.setenv("TELEGRAM_FEED_STALE_WATCHDOG_STRIKES", "2")

    class _FailListener:
        _running = True
        _thread = _alive_thread()
        group_connected = True
        _monitor_entity = object()
        _loop = object()
        _client = object()

        def trigger_backfill(self, limit=None):
            return False

        def stop(self):
            self._running = False

    fail = _FailListener()
    listener_service._listener = fail
    listener_service._listener_generation = 1
    monkeypatch.setattr(
        listener_service,
        "_feed_stale_fields",
        lambda: {"feed_stale": True, "last_message_age_seconds": 5000.0},
    )
    listener_service._maybe_restart_listener_if_feed_stale()
    assert listener_service._feed_stale_watchdog_strikes == 1
    listener_service._listener = None


def test_restart_aborts_when_retired_thread_still_alive(monkeypatch):
    instances = []

    class _StubTelegramListener:
        def __init__(self, **kwargs):
            self._running = False
            self._thread = None
            self.group_connected = True
            self._monitor_entity = object()
            self._loop = object()
            self._client = object()
            self.stop_calls = 0
            instances.append(self)

        def start(self):
            self._running = True
            self._thread = _alive_thread()
            return True

        def stop(self):
            self.stop_calls += 1
            self._running = False

        def trigger_backfill(self, limit=None):
            return False

    monkeypatch.setattr(
        "message_intel.telegram_listener.TelegramListener",
        _StubTelegramListener,
    )
    listener_service = _watchdog_lifecycle_env(monkeypatch)
    monkeypatch.setenv("MESSAGE_INTEL_LISTENER_JOIN_SECONDS", "0.01")
    hold = threading.Event()
    zombie = None
    try:
        assert listener_service.start_message_intel_listeners() is True
        zombie = threading.Thread(target=hold.wait, daemon=True)
        zombie.start()
        instances[0]._thread = zombie

        assert listener_service.restart_message_intel_listeners() is False
        assert len(instances) == 1
        assert listener_service._listener is instances[0]
        assert listener_service.start_message_intel_listeners() is False
        assert len(instances) == 1
    finally:
        hold.set()
        if zombie is not None:
            zombie.join(timeout=2)
        listener_service._stop_heartbeat_loop()
        instances[0]._thread = None
        instances[0]._running = False
        listener_service._listener = None
        listener_service._pending_start_backfill = False


def test_forced_backfill_singleflight_two_threads(monkeypatch):
    from internal.message_intel import listener_service

    monkeypatch.setenv("TELEGRAM_FEED_STALE_SECONDS", "60")
    monkeypatch.setenv("TELEGRAM_BACKFILL_INTERVAL_SECONDS", "0")
    listener_service._listener_generation = 1
    listener_service._clear_forced_backfill_cache()
    listener_service._last_backfill_attempt = 0.0
    calls = []

    fake = _backfill_ready_listener()
    gate = threading.Event()

    def trigger_backfill(limit=None):
        calls.append(1)
        gate.wait(timeout=2)
        return True

    fake.trigger_backfill = trigger_backfill
    listener_service._listener = fake
    monkeypatch.setattr(
        listener_service,
        "_feed_stale_fields",
        lambda: {"feed_stale": True, "last_message_age_seconds": 5000.0},
    )

    outcomes: list[str] = []

    def _run():
        outcomes.append(listener_service._attempt_listener_backfill(force=True))

    t1 = threading.Thread(target=_run)
    t2 = threading.Thread(target=_run)
    t1.start()
    t2.start()
    gate.set()
    t1.join(timeout=3)
    t2.join(timeout=3)
    assert len(calls) == 1
    assert outcomes == ["ok", "ok"]
    listener_service._listener = None


def test_forced_backfill_cache_invalidated_on_listener_generation(monkeypatch):
    from internal.message_intel import listener_service

    monkeypatch.setenv("TELEGRAM_FEED_STALE_SECONDS", "60")
    monkeypatch.setenv("TELEGRAM_BACKFILL_INTERVAL_SECONDS", "0")
    listener_service._listener_generation = 1
    listener_service._clear_forced_backfill_cache()
    listener_service._last_backfill_attempt = 0.0
    calls: list[int] = []

    def _make(gen: int):
        fake = _backfill_ready_listener()
        fake.generation = gen

        def trigger_backfill(limit=None):
            calls.append(gen)
            return True

        fake.trigger_backfill = trigger_backfill
        return fake

    listener_service._listener = _make(1)
    monkeypatch.setattr(
        listener_service,
        "_feed_stale_fields",
        lambda: {"feed_stale": True, "last_message_age_seconds": 5000.0},
    )
    assert listener_service._attempt_listener_backfill(force=True) == "ok"
    assert calls == [1]

    listener_service._bump_listener_generation()
    listener_service._listener = _make(2)
    assert listener_service._attempt_listener_backfill(force=True) == "ok"
    assert calls == [1, 2]
    listener_service._listener = None


def test_concurrent_restart_at_most_one_live_owner(monkeypatch):
    instances = []

    class _StubTelegramListener:
        def __init__(self, **kwargs):
            self._running = False
            self._thread = None
            self.group_connected = True
            self._monitor_entity = object()
            self._loop = object()
            self._client = object()
            instances.append(self)

        def start(self):
            self._running = True
            self._thread = _alive_thread()
            return True

        def stop(self):
            self._running = False
            if self._thread is not None:
                self._thread.join()

        def trigger_backfill(self, limit=None):
            return False

    monkeypatch.setattr(
        "message_intel.telegram_listener.TelegramListener",
        _StubTelegramListener,
    )
    listener_service = _watchdog_lifecycle_env(monkeypatch)
    assert listener_service.start_message_intel_listeners() is True

    results: list[bool] = []

    def _restart():
        results.append(listener_service.restart_message_intel_listeners())

    threads = [threading.Thread(target=_restart, daemon=True) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    live = [inst for inst in instances if inst._running]
    assert len(live) <= 1
    assert listener_service._listener in instances
    listener_service.stop_message_intel_listeners()


def test_forced_backfill_cache_not_published_after_restart_midflight(monkeypatch):
    from internal.message_intel import listener_service

    monkeypatch.setenv("TELEGRAM_FEED_STALE_SECONDS", "60")
    monkeypatch.setenv("TELEGRAM_BACKFILL_INTERVAL_SECONDS", "0")
    listener_service._clear_forced_backfill_cache()
    listener_service._last_backfill_attempt = 0.0
    calls: list[int] = []
    in_backfill = threading.Event()
    release_backfill = threading.Event()

    def _make_listener(tag: int):
        fake = _backfill_ready_listener()

        def trigger_backfill(limit=None):
            calls.append(tag)
            in_backfill.set()
            release_backfill.wait(timeout=3)
            return True

        fake.trigger_backfill = trigger_backfill
        return fake

    listener_service._listener = _make_listener(1)
    listener_service._listener_generation = 1
    monkeypatch.setattr(
        listener_service,
        "_feed_stale_fields",
        lambda: {"feed_stale": True, "last_message_age_seconds": 5000.0},
    )

    outcome_holder: list[str] = []

    def _backfill():
        outcome_holder.append(listener_service._attempt_listener_backfill(force=True))

    t_backfill = threading.Thread(target=_backfill)
    t_backfill.start()
    _track(t_backfill, release_backfill)
    assert in_backfill.wait(timeout=3)

    listener_service._bump_listener_generation()
    listener_service._listener = _make_listener(2)

    release_backfill.set()
    t_backfill.join(timeout=3)
    assert outcome_holder == ["not_ready"]

    listener_service._attempt_listener_backfill(force=True)
    assert calls == [1, 2]
    listener_service._listener = None


def test_watchdog_ignores_stale_failed_outcome_after_restart_midflight(monkeypatch):
    from internal.message_intel import listener_service

    monkeypatch.setenv("TELEGRAM_FEED_STALE_SECONDS", "60")
    monkeypatch.setenv("TELEGRAM_FEED_STALE_RESTART_SECONDS", "100")
    monkeypatch.setenv("TELEGRAM_FEED_STALE_WATCHDOG_STRIKES", "1")
    listener_service._clear_forced_backfill_cache()
    listener_service._last_backfill_attempt = 0.0
    calls: list[int] = []
    in_backfill = threading.Event()
    release_backfill = threading.Event()

    def _make_listener(tag: int):
        fake = _backfill_ready_listener()

        def trigger_backfill(limit=None):
            calls.append(tag)
            if tag == 100:
                in_backfill.set()
                release_backfill.wait(timeout=3)
                return False
            return True

        fake.trigger_backfill = trigger_backfill
        fake.stop = lambda: setattr(fake, "_running", False)
        return fake

    listener_service._listener = _make_listener(100)
    listener_service._listener_generation = 100
    listener_service._sync_watchdog_strikes_to_listener_owner()
    monkeypatch.setattr(
        listener_service,
        "_feed_stale_fields",
        lambda: {"feed_stale": True, "last_message_age_seconds": 5000.0},
    )

    def _stale_backfill():
        listener_service._attempt_listener_backfill(force=True)

    t_backfill = threading.Thread(target=_stale_backfill)
    t_backfill.start()
    _track(t_backfill, release_backfill)
    assert in_backfill.wait(timeout=3)

    listener_service._bump_listener_generation()
    listener_service._listener = _make_listener(101)

    release_backfill.set()
    t_backfill.join(timeout=3)

    listener_service._maybe_restart_listener_if_feed_stale()
    assert listener_service._feed_stale_watchdog_strikes == 0
    assert 101 in calls
    listener_service._listener = None


def _stale_watchdog_env(monkeypatch, listener_service, *, strikes: str = "1"):
    monkeypatch.setenv("TELEGRAM_FEED_STALE_SECONDS", "60")
    monkeypatch.setenv("TELEGRAM_FEED_STALE_RESTART_SECONDS", "100")
    monkeypatch.setenv("TELEGRAM_FEED_STALE_WATCHDOG_STRIKES", strikes)
    listener_service._clear_forced_backfill_cache()
    listener_service._last_backfill_attempt = 0.0
    listener_service._sync_watchdog_strikes_to_listener_owner()
    monkeypatch.setattr(
        listener_service,
        "_feed_stale_fields",
        lambda: {"feed_stale": True, "last_message_age_seconds": 5000.0},
    )


def test_watchdog_fenced_after_failed_recovery_concurrent_restart(monkeypatch):
    from internal.message_intel import listener_service

    instances = []

    class _Stub:
        def __init__(self, tag: int):
            self.tag = tag
            self._running = True
            self._thread = _alive_thread()
            self.group_connected = True
            self._monitor_entity = object()
            self._loop = object()
            self._client = object()
            instances.append(self)

        def trigger_backfill(self, limit=None):
            return False

        def stop(self):
            self._running = False
            if self._thread is not None:
                self._thread.join()

    old = _Stub(1)
    new = _Stub(2)
    listener_service._listener = old
    listener_service._listener_generation = 10
    _stale_watchdog_env(monkeypatch, listener_service, strikes="1")

    reached = threading.Event()
    release = threading.Event()
    done = threading.Event()
    listener_service._test_reached_after_recovery = reached
    listener_service._test_pause_after_recovery = release

    def _watchdog():
        listener_service._maybe_restart_listener_if_feed_stale()
        done.set()

    t = threading.Thread(target=_watchdog)
    t.start()
    _track(t, release)
    assert reached.wait(timeout=3)
    listener_service._bump_listener_generation()
    listener_service._listener = new
    release.set()
    assert done.wait(timeout=3)
    t.join(timeout=3)
    assert listener_service._listener is new
    assert new._running
    listener_service._listener = None
    listener_service._test_pause_after_recovery = None


def test_watchdog_two_strike_restart_fenced_same_invocation(monkeypatch):
    from internal.message_intel import listener_service

    instances = []

    class _Stub:
        def __init__(self, tag: int):
            self.tag = tag
            self._running = True
            self._thread = _alive_thread()
            self.group_connected = True
            self._monitor_entity = object()
            self._loop = object()
            self._client = object()
            instances.append(self)

        def trigger_backfill(self, limit=None):
            return False

        def stop(self):
            self._running = False
            if self._thread is not None:
                self._thread.join()

    old = _Stub(1)
    new = _Stub(2)
    listener_service._listener = old
    listener_service._listener_generation = 20
    _stale_watchdog_env(monkeypatch, listener_service, strikes="2")
    listener_service._feed_stale_watchdog_strikes = 1
    listener_service._watchdog_strike_generation = 20
    listener_service._watchdog_strike_listener_id = id(old)

    reached = threading.Event()
    release = threading.Event()
    done = threading.Event()
    listener_service._test_reached_before_restart = reached
    listener_service._test_pause_before_restart = release

    def _watchdog():
        listener_service._maybe_restart_listener_if_feed_stale()
        done.set()

    t = threading.Thread(target=_watchdog)
    t.start()
    _track(t, release)
    assert reached.wait(timeout=3)
    listener_service._bump_listener_generation()
    listener_service._listener = new
    release.set()
    assert done.wait(timeout=3)
    t.join(timeout=3)
    assert listener_service._listener is new
    assert new._running
    listener_service._listener = None
    listener_service._test_pause_before_restart = None


def test_watchdog_strike_increment_fenced_before_lifecycle_race(monkeypatch):
    """Stale recovery must not poison strikes after concurrent owner swap."""
    from internal.message_intel import listener_service

    instances = []

    class _Stub:
        def __init__(self, tag: int):
            self.tag = tag
            self._running = True
            self._thread = _alive_thread()
            self.group_connected = True
            self._monitor_entity = object()
            self._loop = object()
            self._client = object()
            instances.append(self)

        def trigger_backfill(self, limit=None):
            return False

        def stop(self):
            self._running = False
            if self._thread is not None:
                self._thread.join()

    old = _Stub(1)
    new = _Stub(2)
    listener_service._listener = old
    listener_service._listener_generation = 30
    _stale_watchdog_env(monkeypatch, listener_service, strikes="2")

    reached = threading.Event()
    release = threading.Event()
    done = threading.Event()
    listener_service._test_reached_before_strike_increment = reached
    listener_service._test_pause_before_strike_increment = release

    def _watchdog():
        listener_service._maybe_restart_listener_if_feed_stale()
        done.set()

    t = threading.Thread(target=_watchdog)
    t.start()
    _track(t, release)
    assert reached.wait(timeout=3)
    listener_service._bump_listener_generation()
    listener_service._listener = new
    release.set()
    assert done.wait(timeout=3)
    t.join(timeout=3)

    assert listener_service._listener is new
    assert listener_service._feed_stale_watchdog_strikes == 0
    assert new._running

    restarts: list[int] = []

    def _counting_restart(expected_owner=None):
        restarts.append(id(expected_owner) if expected_owner is not None else 0)
        return False

    monkeypatch.setattr(listener_service, "restart_message_intel_listeners", _counting_restart)

    listener_service._maybe_restart_listener_if_feed_stale()
    assert listener_service._feed_stale_watchdog_strikes == 1
    assert restarts == []

    listener_service._maybe_restart_listener_if_feed_stale()
    assert listener_service._feed_stale_watchdog_strikes == 0
    assert len(restarts) == 1
    assert restarts[0] == id(listener_service._listener)

    listener_service._listener = None
    listener_service._test_pause_before_strike_increment = None


def _stub_listener(tag: int, *, running: bool, instances: list):
    class _Stub:
        def __init__(self):
            self.tag = tag
            self._running = running
            self._thread = _alive_thread()
            self.group_connected = True
            self._monitor_entity = object()
            self._loop = object()
            self._client = object()
            instances.append(self)

        def trigger_backfill(self, limit=None):
            return False

        def stop(self):
            self._running = False
            if self._thread is not None:
                self._thread.join()

    return _Stub()


def test_watchdog_early_clear_not_running_fenced_against_new_strikes(monkeypatch):
    from internal.message_intel import listener_service

    instances: list = []
    old = _stub_listener(1, running=False, instances=instances)
    new = _stub_listener(2, running=True, instances=instances)
    listener_service._listener = old
    listener_service._listener_generation = 40

    reached = threading.Event()
    release = threading.Event()
    done = threading.Event()
    listener_service._test_reached_before_strike_clear = reached
    listener_service._test_pause_before_strike_clear = release

    def _watchdog():
        listener_service._maybe_restart_listener_if_feed_stale()
        done.set()

    t = threading.Thread(target=_watchdog)
    t.start()
    _track(t, release)
    assert reached.wait(timeout=3)
    listener_service._bump_listener_generation()
    listener_service._listener = new
    listener_service._feed_stale_watchdog_strikes = 1
    listener_service._watchdog_strike_generation = listener_service._listener_generation
    listener_service._watchdog_strike_listener_id = id(new)
    release.set()
    assert done.wait(timeout=3)
    t.join(timeout=3)

    assert listener_service._feed_stale_watchdog_strikes == 1
    assert listener_service._listener is new
    listener_service._listener = None
    listener_service._test_pause_before_strike_clear = None


def test_watchdog_early_clear_not_feed_stale_fenced_against_new_strikes(monkeypatch):
    from internal.message_intel import listener_service

    instances: list = []
    old = _stub_listener(1, running=True, instances=instances)
    new = _stub_listener(2, running=True, instances=instances)
    listener_service._listener = old
    listener_service._listener_generation = 50
    monkeypatch.setattr(
        listener_service,
        "_feed_stale_fields",
        lambda: {"feed_stale": False, "last_message_age_seconds": 10.0},
    )

    reached = threading.Event()
    release = threading.Event()
    done = threading.Event()
    listener_service._test_reached_before_strike_clear = reached
    listener_service._test_pause_before_strike_clear = release

    def _watchdog():
        listener_service._maybe_restart_listener_if_feed_stale()
        done.set()

    t = threading.Thread(target=_watchdog)
    t.start()
    _track(t, release)
    assert reached.wait(timeout=3)
    listener_service._bump_listener_generation()
    listener_service._listener = new
    listener_service._feed_stale_watchdog_strikes = 1
    listener_service._watchdog_strike_generation = listener_service._listener_generation
    listener_service._watchdog_strike_listener_id = id(new)
    release.set()
    assert done.wait(timeout=3)
    t.join(timeout=3)

    assert listener_service._feed_stale_watchdog_strikes == 1
    assert listener_service._listener is new
    listener_service._listener = None
    listener_service._test_pause_before_strike_clear = None



def _live_threads(name):
    return [t for t in threading.enumerate() if t.name == name and t.is_alive()]


def _wait_until(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


def _install_stub_listener(monkeypatch):
    instances = []

    class _StubTelegramListener:
        def __init__(self, **kwargs):
            self._running = False
            self._thread = None
            self.group_connected = True
            self._monitor_entity = object()
            self._loop = object()
            self._client = object()
            instances.append(self)

        def start(self):
            self._running = True
            self._thread = _alive_thread()
            return True

        def stop(self):
            self._running = False
            if self._thread is not None:
                self._thread.join()

        def trigger_backfill(self, limit=None):
            return False

    monkeypatch.setattr(
        "message_intel.telegram_listener.TelegramListener",
        _StubTelegramListener,
    )
    return instances


def _stub_backfill_hooks(monkeypatch, listener_service):
    for hook in (
        "_maybe_backfill_on_listener_start",
        "_maybe_backfill_if_quiet",
        "_maybe_backfill_if_stale",
    ):
        monkeypatch.setattr(listener_service, hook, lambda *a, **k: None)


def test_watchdog_start_is_a_singleton(monkeypatch):
    from internal.message_intel import listener_service

    monkeypatch.setenv("MESSAGE_INTEL_LISTENER", "off")
    monkeypatch.setenv("MESSAGE_INTEL_LISTENER_WATCHDOG_SECONDS", "60")
    before = _live_threads("mi-listener-watchdog")
    for _ in range(3):
        listener_service._start_listener_watchdog()
    started = [t for t in _live_threads("mi-listener-watchdog") if t not in before]
    assert len(started) == 1


def test_stop_message_intel_listeners_stops_the_watchdog(monkeypatch):
    from internal.message_intel import listener_service

    monkeypatch.setenv("MESSAGE_INTEL_LISTENER", "off")
    monkeypatch.setenv("MESSAGE_INTEL_LISTENER_WATCHDOG_SECONDS", "60")
    before = _live_threads("mi-listener-watchdog")
    listener_service._start_listener_watchdog()
    started = [t for t in _live_threads("mi-listener-watchdog") if t not in before]
    assert len(started) == 1
    listener_service.stop_message_intel_listeners()
    assert _wait_until(lambda: not started[0].is_alive())
    assert _live_threads("mi-listener-watchdog") == []


def test_heartbeat_loop_binds_its_own_stop_event(monkeypatch):
    from internal.message_intel import listener_service

    monkeypatch.setattr(listener_service, "_listener_running_local", lambda: True)
    touches = []
    second_touched = threading.Event()

    def _touch(stop_event=None):
        touches.append(threading.get_ident())
        second_touched.set()

    monkeypatch.setattr(listener_service, "_touch_listener_heartbeat", _touch)

    gate = threading.Event()
    heartbeat_threads = []
    real_thread = threading.Thread

    class _GatedThread(real_thread):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            if self.name == "mi-listener-heartbeat":
                heartbeat_threads.append(self)

        def run(self):
            if heartbeat_threads and self is heartbeat_threads[0]:
                gate.wait(timeout=5)
            super().run()

    monkeypatch.setattr(threading, "Thread", _GatedThread)

    listener_service._start_heartbeat_loop()
    first = heartbeat_threads[0]
    listener_service._stop_heartbeat_loop()
    listener_service._start_heartbeat_loop()
    second = heartbeat_threads[1]
    assert second_touched.wait(timeout=2), "second heartbeat loop never ran"
    assert second.is_alive()

    gate.set()
    first.join(timeout=2.0)
    assert not first.is_alive(), "stopped heartbeat thread kept running on the newer loop's event"
    assert first.ident not in touches, "stopped heartbeat thread touched the file"
    assert _live_threads("mi-listener-heartbeat") == [second]


def test_restart_waits_for_the_retired_heartbeat_pass(monkeypatch):
    _install_stub_listener(monkeypatch)
    listener_service = _watchdog_lifecycle_env(monkeypatch)
    _stub_backfill_hooks(monkeypatch, listener_service)

    real_touch = listener_service._touch_listener_heartbeat
    entered = threading.Event()
    finished = threading.Event()
    claimed = []
    touches = []

    def _touch(stop_event=None):
        slow = threading.current_thread().name == "mi-listener-heartbeat" and not claimed
        if slow:
            claimed.append(True)
            entered.set()
            time.sleep(0.3)
        generation = listener_service._listener_generation
        real_touch(stop_event=stop_event)
        touches.append((generation, threading.get_ident()))
        if slow:
            finished.set()

    monkeypatch.setattr(listener_service, "_touch_listener_heartbeat", _touch)

    assert listener_service.start_message_intel_listeners() is True
    old = _live_threads("mi-listener-heartbeat")[0]
    assert entered.wait(timeout=2.0), "heartbeat pass never started"
    if finished.is_set():
        pytest.fail("inconclusive: the slow heartbeat pass was not mid-flight before the restart")
    generation_before = listener_service._listener_generation

    assert listener_service.restart_message_intel_listeners() is True
    alive_on_return = old.is_alive()
    old.join(timeout=2.0)
    late = [g for g, ident in touches if ident == old.ident and g > generation_before]
    assert not alive_on_return, "retired heartbeat thread outlived the restart"
    assert late == [], "retired heartbeat thread touched the file after the generation bump"
    assert (generation_before, old.ident) in touches

    results = []
    threads = [
        threading.Thread(
            target=lambda: results.append(listener_service.restart_message_intel_listeners()),
            daemon=True,
        )
        for _ in range(4)
    ]
    for t in threads:
        _track(t)
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert True in results

    assert listener_service._stop_heartbeat_loop(join_timeout=5.0) is True
    assert listener_service._retired_heartbeat_threads == []
    assert _live_threads("mi-listener-heartbeat") == []
    listener_service.stop_message_intel_listeners()


def test_retire_without_listener_joins_retired_heartbeat_then_clears_only_if_still_none():
    from internal.message_intel import listener_service

    path = listener_service._heartbeat_path()

    def _park_retired(on_exit=None):
        release = threading.Event()

        def _body():
            release.wait()
            if on_exit is not None:
                on_exit()

        thread = threading.Thread(target=_body, daemon=True, name="mi-retired-heartbeat")
        thread.start()
        _track(thread, release)
        listener_service._retired_heartbeat_threads.append(thread)
        timer = threading.Timer(0.2, release.set)
        timer.daemon = True
        timer.start()
        return thread, timer

    listener_service._listener = None
    listener_service._touch_listener_heartbeat()
    thread, timer = _park_retired()
    assert listener_service._retire_listener(heartbeat_join_timeout=2.0) is True
    alive_on_return = thread.is_alive()
    timer.join(timeout=2.0)
    assert not alive_on_return, "retire returned before the retired heartbeat thread exited"
    assert not os.path.exists(path), "heartbeat file survived retire with no listener"

    def _listener_comes_up():
        listener_service._listener = _backfill_ready_listener()
        listener_service._touch_listener_heartbeat()

    thread, timer = _park_retired(on_exit=_listener_comes_up)
    assert listener_service._retire_listener(heartbeat_join_timeout=2.0) is True
    alive_on_return = thread.is_alive()
    timer.join(timeout=2.0)
    assert not alive_on_return, "retire returned before the retired heartbeat thread exited"
    assert listener_service._listener is not None
    assert os.path.exists(path), "retire cleared the heartbeat of a listener that came up mid-join"


def test_parked_heartbeat_writer_cannot_recreate_file_after_shutdown(monkeypatch, tmp_path):
    listener_service, _starts = _fence_env(monkeypatch, tmp_path, stub_running=True)
    path = listener_service._heartbeat_path()
    entered = threading.Event()
    release = threading.Event()
    real_chmod = os.chmod

    def _chmod(target, mode, *args, **kwargs):
        if threading.current_thread().name == "mi-listener-heartbeat":
            entered.set()
            release.wait(timeout=10.0)
        return real_chmod(target, mode, *args, **kwargs)

    monkeypatch.setattr(os, "chmod", _chmod)
    heartbeat = None
    try:
        assert listener_service.start_message_intel_listeners() is True
        heartbeat = _live_threads("mi-listener-heartbeat")[0]
        _track(heartbeat, release)
        assert entered.wait(timeout=5.0), "heartbeat writer never reached the parked chmod"

        listener_service.stop_message_intel_listeners()
        assert not os.path.exists(path), "heartbeat file survived shutdown"
    finally:
        release.set()
    heartbeat.join(timeout=5.0)
    assert not heartbeat.is_alive(), "heartbeat thread did not exit after release"
    assert not os.path.exists(path), "parked heartbeat writer recreated the file after shutdown"
    assert [n for n in os.listdir(os.path.dirname(path)) if n.endswith(".tmp")] == []


def test_stop_joins_a_retired_watchdog_still_in_a_pass(monkeypatch, tmp_path):
    listener_service, _starts = _fence_env(monkeypatch, tmp_path, stub_running=False)
    entered, release = _gate_on_watchdog(monkeypatch, listener_service, "_reset_listener_if_dead")
    timer = threading.Timer(0.3, release.set)
    timer.daemon = True
    try:
        listener_service._start_listener_watchdog()
        assert entered.wait(timeout=5.0), "watchdog never reached the gate"
        (first,) = _live_threads("mi-listener-watchdog")
        listener_service._stop_listener_watchdog(join_timeout=0.0)
        listener_service._start_listener_watchdog()
        assert first.is_alive(), "first watchdog should still be parked"

        timer.start()
        assert listener_service._stop_listener_watchdog(join_timeout=5.0) is True
        assert _live_threads("mi-listener-watchdog") == [], "a watchdog outlived the stop"
        assert not first.is_alive()
    finally:
        release.set()
        timer.cancel()


def test_watchdog_survives_a_pass_that_raises(monkeypatch, tmp_path):
    listener_service, _starts = _fence_env(monkeypatch, tmp_path, stub_running=True)
    assert listener_service.start_message_intel_listeners() is True
    calls = []

    def _boom():
        if threading.current_thread().name != "mi-listener-watchdog":
            return
        calls.append(1)
        raise RuntimeError("backfill exploded")

    monkeypatch.setattr(listener_service, "_maybe_backfill_if_quiet", _boom)
    listener_service._start_listener_watchdog()
    (watchdog,) = _live_threads("mi-listener-watchdog")
    assert _wait_until(lambda: len(calls) >= 2, timeout=5.0), (
        "watchdog stopped running passes after one raised"
    )
    assert watchdog.is_alive()
    listener_service.stop_message_intel_listeners()
    assert _wait_until(lambda: not watchdog.is_alive())


@pytest.mark.parametrize(
    "raw, expected",
    [("-1", 300.0), ("0", 300.0), ("nan", 300.0), ("inf", 300.0), ("bad", 300.0), ("0.001", 5.0)],
)
def test_watchdog_interval_is_clamped(monkeypatch, raw, expected):
    from internal.message_intel import listener_service

    monkeypatch.setenv("MESSAGE_INTEL_LISTENER_WATCHDOG_SECONDS", raw)
    assert listener_service._listener_watchdog_interval_seconds() == expected


def test_heartbeat_write_is_atomic_against_concurrent_reads(monkeypatch):
    from internal.message_intel import listener_service

    listener_service._listener = None
    path = listener_service._heartbeat_path()
    listener_service._touch_listener_heartbeat()
    writers_done = threading.Event()
    none_reads = []
    reads = []

    def _write():
        for _ in range(1000):
            listener_service._touch_listener_heartbeat()

    def _read():
        while not writers_done.is_set():
            reads.append(1)
            if listener_service._heartbeat_age_seconds() is None:
                none_reads.append(1)

    writers = [threading.Thread(target=_write, daemon=True) for _ in range(2)]
    readers = [threading.Thread(target=_read, daemon=True) for _ in range(2)]
    for t in readers + writers:
        _track(t, writers_done)
        t.start()
    for t in writers:
        t.join(timeout=30)
    writers_done.set()
    for t in readers:
        t.join(timeout=10)
    assert len(reads) > 0
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o644
    assert len(none_reads) == 0, f"{len(none_reads)} of {len(reads)} reads saw a torn heartbeat"
    assert [n for n in os.listdir(os.path.dirname(path)) if n.endswith(".tmp")] == []


def test_isolation_teardown_releases_parked_threads_when_body_never_finishes(monkeypatch, tmp_path):
    from internal.message_intel import listener_service

    tracked_release = threading.Event()
    pause_release = threading.Event()
    tracked = threading.Thread(target=tracked_release.wait, daemon=True, name="parked-tracked")
    paused = threading.Thread(target=pause_release.wait, daemon=True, name="parked-paused")
    body = _isolation_body(monkeypatch, tmp_path)
    next(body)
    try:
        tracked.start()
        paused.start()
        _track(tracked, tracked_release)
        listener_service._test_pause_before_restart = pause_release
        with pytest.raises(StopIteration):
            next(body)
        tracked.join(timeout=2.0)
        paused.join(timeout=2.0)
        assert not tracked.is_alive(), "tracked thread survived teardown"
        assert not paused.is_alive(), "thread parked on a _test_pause_ event survived teardown"
    finally:
        tracked_release.set()
        pause_release.set()


def test_watchdog_survives_restart_and_stops_on_shutdown(monkeypatch):
    _install_stub_listener(monkeypatch)
    listener_service = _watchdog_lifecycle_env(monkeypatch)
    monkeypatch.setenv("MESSAGE_INTEL_LISTENER_WATCHDOG_SECONDS", "60")

    assert listener_service.start_message_intel_listeners() is True
    before = _live_threads("mi-listener-watchdog")
    listener_service._start_listener_watchdog()
    watchdog = [t for t in _live_threads("mi-listener-watchdog") if t not in before][0]

    assert listener_service.restart_message_intel_listeners() is True
    assert watchdog.is_alive()
    assert not _wait_until(lambda: not watchdog.is_alive(), timeout=0.3), (
        "watchdog stopped by the restart"
    )

    listener_service.stop_message_intel_listeners()
    assert _wait_until(lambda: not watchdog.is_alive())


def _fence_env(monkeypatch, tmp_path, *, stub_running):
    """Real session-file creds, a counting stub listener, and a fast watchdog tick."""
    from internal.message_intel import listener_service

    starts = []

    class _CountingListener:
        def __init__(self, **kwargs):
            self._running = False
            self._thread = None
            self.group_connected = True
            self._monitor_entity = object()
            self._loop = object()
            self._client = object()

        def start(self):
            starts.append(1)
            self._running = stub_running
            self._thread = _alive_thread()
            return True

        def stop(self):
            self._running = False
            if self._thread is not None:
                self._thread.join()

        def trigger_backfill(self, limit=None):
            return False

    monkeypatch.setattr("message_intel.telegram_listener.TelegramListener", _CountingListener)
    monkeypatch.setenv("MESSAGE_INTEL_LISTENER", "auto")
    monkeypatch.setenv("TELEGRAM_API_ID", "12345")
    monkeypatch.setenv("TELEGRAM_API_HASH", "deadbeef")
    monkeypatch.delenv("TELEGRAM_SESSION_STRING", raising=False)
    monkeypatch.setenv("TELEGRAM_SESSION_PATH", str(tmp_path / "tg"))
    (tmp_path / "tg.session").write_text("stub", encoding="utf-8")
    monkeypatch.setenv("TELEGRAM_FEED_STALE_SECONDS", "60")
    monkeypatch.setenv("TELEGRAM_FEED_STALE_RESTART_SECONDS", "100")
    monkeypatch.setenv("TELEGRAM_FEED_STALE_WATCHDOG_STRIKES", "1")
    monkeypatch.setenv("TELEGRAM_BACKFILL_INTERVAL_SECONDS", "0")
    monkeypatch.setattr(listener_service, "_listener_watchdog_interval_seconds", lambda: 0.01)
    monkeypatch.setattr(
        listener_service,
        "_feed_stale_fields",
        lambda: {"feed_stale": True, "last_message_age_seconds": 5000.0},
    )
    _stub_backfill_hooks(monkeypatch, listener_service)
    assert listener_service._stop_listener_watchdog(join_timeout=5.0)
    assert listener_service._stop_heartbeat_loop(join_timeout=5.0)
    listener_service._listener = None
    listener_service._pending_start_backfill = False
    listener_service._clear_listener_heartbeat()
    return listener_service, starts


def _gate_on_watchdog(monkeypatch, listener_service, name, *, min_timeout=None):
    """Park the first matching call made by the watchdog thread until released."""
    original = getattr(listener_service, name)
    entered = threading.Event()
    release = threading.Event()
    claimed = []

    def _wrapped(*args, **kwargs):
        on_watchdog = threading.current_thread().name == "mi-listener-watchdog"
        wanted = min_timeout is None or (args and args[0] > min_timeout)
        if on_watchdog and wanted and not claimed:
            claimed.append(True)
            entered.set()
            release.wait(timeout=10.0)
        return original(*args, **kwargs)

    monkeypatch.setattr(listener_service, name, _wrapped)
    return entered, release


def _stop_while_watchdog_parked(listener_service, entered, release):
    try:
        listener_service._start_listener_watchdog()
        assert entered.wait(timeout=5.0), "watchdog never reached the gate"
        listener_service.stop_message_intel_listeners()
    finally:
        release.set()
    assert _wait_until(lambda: not _live_threads("mi-listener-watchdog"), timeout=5.0), (
        "watchdog thread did not exit after release"
    )


def test_stopped_watchdog_pass_does_not_start_a_dead_listener(monkeypatch, tmp_path):
    listener_service, starts = _fence_env(monkeypatch, tmp_path, stub_running=False)
    entered, release = _gate_on_watchdog(monkeypatch, listener_service, "_reset_listener_if_dead")

    _stop_while_watchdog_parked(listener_service, entered, release)

    assert len(starts) == 0, "a stopped watchdog pass created a listener after shutdown"
    assert listener_service._listener is None
    assert not os.path.exists(listener_service._heartbeat_path())


def test_restart_after_stop_starts_fresh_watchdog_while_old_pass_is_parked(monkeypatch, tmp_path):
    listener_service, _starts = _fence_env(monkeypatch, tmp_path, stub_running=False)
    entered, release = _gate_on_watchdog(monkeypatch, listener_service, "_reset_listener_if_dead")
    try:
        listener_service._start_listener_watchdog()
        assert entered.wait(timeout=5.0), "watchdog never reached the gate"
        (old,) = _live_threads("mi-listener-watchdog")
        listener_service.stop_message_intel_listeners()

        listener_service._start_listener_watchdog()
        fresh = [t for t in _live_threads("mi-listener-watchdog") if t is not old]
        assert len(fresh) == 1, "restart after stop did not start a new watchdog"
        assert not listener_service._watchdog_stop.is_set()
    finally:
        release.set()
    assert _wait_until(lambda: not old.is_alive(), timeout=5.0), "old watchdog did not exit"

    try:
        live = _live_threads("mi-listener-watchdog")
        assert live == fresh, "expected only the fresh watchdog to remain"
        assert listener_service._watchdog_thread is fresh[0]
        assert not listener_service._watchdog_stop.is_set()
    finally:
        listener_service._stop_listener_watchdog(join_timeout=5.0)


def test_stopped_watchdog_feed_stale_restart_does_not_start_a_listener(monkeypatch, tmp_path):
    listener_service, starts = _fence_env(monkeypatch, tmp_path, stub_running=True)
    assert listener_service.start_message_intel_listeners() is True
    assert len(starts) == 1
    entered, release = _gate_on_watchdog(
        monkeypatch, listener_service, "_join_retired_heartbeats", min_timeout=0
    )

    _stop_while_watchdog_parked(listener_service, entered, release)

    assert len(starts) == 1, "a stopped feed-stale restart created a listener after shutdown"
    assert listener_service._listener is None
    assert not os.path.exists(listener_service._heartbeat_path())


def test_stop_clears_pending_backfill_set_by_a_pass_that_started_before_the_fence(
    monkeypatch, tmp_path
):
    listener_service, starts = _fence_env(monkeypatch, tmp_path, stub_running=False)
    entered, release = _gate_on_watchdog(monkeypatch, listener_service, "_reset_listener_if_dead")
    real_stop_watchdog = listener_service._stop_listener_watchdog

    first_call = []

    def _stop_watchdog_after_the_pass_starts(*args, **kwargs):
        if not first_call:
            first_call.append(True)
            release.set()
            assert _wait_until(lambda: starts, timeout=5.0), "parked pass never started a listener"
            assert _wait_until(
                lambda: listener_service._pending_start_backfill is True, timeout=5.0
            ), "parked pass never set the pending backfill"
        return real_stop_watchdog(*args, **kwargs)

    monkeypatch.setattr(listener_service, "_stop_listener_watchdog", _stop_watchdog_after_the_pass_starts)
    listener_service._listener = None
    try:
        listener_service._start_listener_watchdog()
        assert entered.wait(timeout=5.0), "watchdog never reached the gate"
        listener_service.stop_message_intel_listeners()
    finally:
        release.set()
        monkeypatch.setattr(listener_service, "_stop_listener_watchdog", real_stop_watchdog)
    assert _wait_until(lambda: not _live_threads("mi-listener-watchdog"), timeout=5.0)
    assert len(starts) == 1
    assert listener_service._pending_start_backfill is False


def test_touch_heartbeat_closes_descriptor_when_fdopen_fails(monkeypatch, tmp_path):
    listener_service, _starts = _fence_env(monkeypatch, tmp_path, stub_running=False)
    heartbeat_dir = os.path.dirname(listener_service._heartbeat_path())
    real_mkstemp = listener_service.tempfile.mkstemp
    fds = []

    def _recording_mkstemp(*args, **kwargs):
        fd, tmp = real_mkstemp(*args, **kwargs)
        fds.append(fd)
        return fd, tmp

    def _raising_fdopen(*args, **kwargs):
        raise OSError("boom")

    monkeypatch.setattr(listener_service.tempfile, "mkstemp", _recording_mkstemp)
    monkeypatch.setattr(listener_service.os, "fdopen", _raising_fdopen)

    with pytest.raises(OSError):
        listener_service._touch_listener_heartbeat()

    (fd,) = fds
    with pytest.raises(OSError):
        os.fstat(fd)
    assert not [name for name in os.listdir(heartbeat_dir) if name.startswith(".hb.")]


def test_touch_heartbeat_reports_fdopen_error_not_a_second_close(monkeypatch, tmp_path):
    listener_service, _starts = _fence_env(monkeypatch, tmp_path, stub_running=False)
    heartbeat_dir = os.path.dirname(listener_service._heartbeat_path())
    real_fdopen = os.fdopen

    def _bad_codec_fdopen(fd, mode="r", *args, **kwargs):
        kwargs["encoding"] = "no-such-codec-xyz"
        return real_fdopen(fd, mode, *args, **kwargs)

    monkeypatch.setattr(listener_service.os, "fdopen", _bad_codec_fdopen)

    with pytest.raises(LookupError) as excinfo:
        listener_service._touch_listener_heartbeat()

    assert type(excinfo.value) is LookupError
    assert not [name for name in os.listdir(heartbeat_dir) if name.startswith(".hb.")]


def test_touch_heartbeat_with_stop_set_creates_no_temp_file(monkeypatch, tmp_path):
    listener_service, _starts = _fence_env(monkeypatch, tmp_path, stub_running=False)
    heartbeat_dir = os.path.dirname(listener_service._heartbeat_path())
    real_mkstemp = listener_service.tempfile.mkstemp
    calls = []

    def _recording_mkstemp(*args, **kwargs):
        calls.append(args)
        return real_mkstemp(*args, **kwargs)

    monkeypatch.setattr(listener_service.tempfile, "mkstemp", _recording_mkstemp)
    stop = threading.Event()
    stop.set()

    listener_service._touch_listener_heartbeat(stop)

    assert calls == []
    assert not [name for name in os.listdir(heartbeat_dir) if name.startswith(".hb.")]


class _ParkingLock:
    """Stand-in for the heartbeat file lock that parks the heartbeat thread on entry."""

    def __init__(self, real, entered, release):
        self._real, self._entered, self._release = real, entered, release

    def __enter__(self):
        if threading.current_thread().name == "mi-listener-heartbeat":
            self._entered.set()
            self._release.wait(timeout=10.0)
        self._real.acquire()
        return self

    def __exit__(self, *exc):
        self._real.release()


def test_heartbeat_stop_check_runs_inside_the_file_lock(monkeypatch, tmp_path):
    listener_service, _starts = _fence_env(monkeypatch, tmp_path, stub_running=True)
    path = listener_service._heartbeat_path()
    entered, release = threading.Event(), threading.Event()
    monkeypatch.setattr(
        listener_service,
        "_heartbeat_file_lock",
        _ParkingLock(listener_service._heartbeat_file_lock, entered, release),
    )
    try:
        assert listener_service.start_message_intel_listeners() is True
        heartbeat = _live_threads("mi-listener-heartbeat")[0]
        _track(heartbeat, release)
        assert entered.wait(timeout=5.0), "heartbeat writer never reached the lock"
        listener_service.stop_message_intel_listeners()
    finally:
        release.set()
    heartbeat.join(timeout=5.0)
    assert not heartbeat.is_alive(), "heartbeat thread did not exit after release"
    assert not os.path.exists(path), "writer past an unlocked stop check recreated the file"


def test_clear_waits_on_the_file_lock_held_by_a_parked_replace(monkeypatch, tmp_path):
    listener_service, _starts = _fence_env(monkeypatch, tmp_path, stub_running=True)
    path = listener_service._heartbeat_path()
    in_replace, release = threading.Event(), threading.Event()
    clear_entered, clear_returned = threading.Event(), threading.Event()
    real_replace = os.replace
    real_clear = listener_service._clear_listener_heartbeat

    def _replace(src, dst, *args, **kwargs):
        if threading.current_thread().name == "mi-listener-heartbeat":
            in_replace.set()
            release.wait(timeout=10.0)
        return real_replace(src, dst, *args, **kwargs)

    def _clear():
        clear_entered.set()
        try:
            return real_clear()
        finally:
            clear_returned.set()

    monkeypatch.setattr(os, "replace", _replace)
    monkeypatch.setattr(listener_service, "_clear_listener_heartbeat", _clear)
    stopper = threading.Thread(target=listener_service.stop_message_intel_listeners, daemon=True)
    try:
        assert listener_service.start_message_intel_listeners() is True
        heartbeat = _live_threads("mi-listener-heartbeat")[0]
        _track(heartbeat, release)
        _track(stopper)
        assert in_replace.wait(timeout=5.0), "heartbeat never reached the replace"
        stopper.start()
        assert clear_entered.wait(timeout=5.0), "stop never reached the clear"
        assert not clear_returned.wait(timeout=0.3), "clear ran while a replace held the lock"
    finally:
        release.set()
    stopper.join(timeout=5.0)
    heartbeat.join(timeout=5.0)
    assert not stopper.is_alive() and not heartbeat.is_alive()
    assert not os.path.exists(path), "heartbeat file survived shutdown"


def _park_and_count(monkeypatch, listener_service, thread_name, park, counted):
    """Park `park` on the named thread; count calls to `counted` made on that thread."""
    entered, release = threading.Event(), threading.Event()
    counts = {name: 0 for name in counted}

    def _parker(*a, **k):
        if threading.current_thread().name == thread_name:
            entered.set()
            release.wait(timeout=10.0)

    def _counter(name):
        def _count(*a, **k):
            if threading.current_thread().name == thread_name:
                counts[name] += 1

        return _count

    monkeypatch.setattr(listener_service, park, _parker)
    for name in counted:
        monkeypatch.setattr(listener_service, name, _counter(name))
    return entered, release, counts


def test_stopped_watchdog_skips_the_remaining_steps_of_its_pass(monkeypatch, tmp_path):
    listener_service, _starts = _fence_env(monkeypatch, tmp_path, stub_running=True)
    entered, release, counts = _park_and_count(
        monkeypatch,
        listener_service,
        "mi-listener-watchdog",
        "_maybe_backfill_if_quiet",
        ["_maybe_backfill_if_stale", "_maybe_restart_listener_if_feed_stale"],
    )
    try:
        assert listener_service.start_message_intel_listeners() is True
        listener_service._start_listener_watchdog()
        (watchdog,) = _live_threads("mi-listener-watchdog")
        _track(watchdog, release)
        assert entered.wait(timeout=5.0), "watchdog never reached the parked step"
        listener_service._stop_listener_watchdog(join_timeout=0.0)
    finally:
        release.set()
    watchdog.join(timeout=5.0)
    assert not watchdog.is_alive(), "watchdog thread did not exit after release"
    assert counts == {"_maybe_backfill_if_stale": 0, "_maybe_restart_listener_if_feed_stale": 0}
    listener_service.stop_message_intel_listeners()


@pytest.mark.parametrize(
    "park, later",
    [
        ("_maybe_backfill_on_listener_start", ["_maybe_backfill_if_quiet", "_maybe_backfill_if_stale"]),
        ("_maybe_backfill_if_quiet", ["_maybe_backfill_if_stale"]),
    ],
)
def test_stopped_heartbeat_skips_the_remaining_steps_of_its_pass(
    monkeypatch, tmp_path, park, later
):
    listener_service, _starts = _fence_env(monkeypatch, tmp_path, stub_running=True)
    entered, release, counts = _park_and_count(
        monkeypatch, listener_service, "mi-listener-heartbeat", park, later
    )
    try:
        assert listener_service.start_message_intel_listeners() is True
        (heartbeat,) = _live_threads("mi-listener-heartbeat")
        _track(heartbeat, release)
        assert entered.wait(timeout=5.0), "heartbeat never reached the parked step"
        listener_service._stop_heartbeat_loop(join_timeout=0.0)
    finally:
        release.set()
    heartbeat.join(timeout=5.0)
    assert not heartbeat.is_alive(), "heartbeat thread did not exit after release"
    assert counts == {name: 0 for name in later}
    listener_service.stop_message_intel_listeners()
