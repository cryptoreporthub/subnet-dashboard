"""SB-36: the web lifespan must not start the council-weight-rebalance boot thread under pytest.

The thread sleeps 18s and then may save council weights, so a thread left behind by one
test fires inside whichever test happens to be running 18s later.
"""

from __future__ import annotations

import threading

import pytest
from fastapi.testclient import TestClient

THREAD_NAME = "council-weight-rebalance"


def _rebalance_threads() -> set[threading.Thread]:
    return {t for t in threading.enumerate() if t.name == THREAD_NAME}


@pytest.fixture
def blocked_boot(monkeypatch):
    """Replace the boot body with one that parks until released, so a leaked thread stays visible and harmless."""
    import server

    # CI runs with DISABLE_BACKGROUND_SCANS=1; clear it so these tests prove the PYTEST_CURRENT_TEST half of the gate.
    monkeypatch.delenv("DISABLE_BACKGROUND_SCANS", raising=False)
    release = threading.Event()
    monkeypatch.setattr(server, "_council_weight_rebalance_boot", lambda: release.wait(30))
    before = _rebalance_threads()
    yield server, before
    release.set()
    for t in _rebalance_threads() - before:
        t.join(timeout=5)


def test_lifespan_leaves_no_rebalance_thread_under_pytest(blocked_boot):
    server, before = blocked_boot
    with TestClient(server.app):
        leaked = _rebalance_threads() - before
        assert not leaked, f"lifespan started boot threads under pytest: {sorted(t.name for t in leaked)}"


def test_lifespan_starts_the_rebalance_thread_through_the_helper(monkeypatch):
    import server

    calls = []
    monkeypatch.setattr(server, "_start_council_weight_rebalance_thread", lambda: calls.append(1))
    with TestClient(server.app):
        pass
    assert calls == [1]


def test_helper_returns_none_and_starts_nothing_under_pytest(blocked_boot):
    server, before = blocked_boot
    assert server._start_council_weight_rebalance_thread() is None
    assert _rebalance_threads() == before


def test_helper_is_gated_by_disable_background_scans(blocked_boot, monkeypatch):
    server, before = blocked_boot
    # Remove PYTEST_CURRENT_TEST so that only the env flag closes the gate.
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("DISABLE_BACKGROUND_SCANS", "1")
    assert server._start_council_weight_rebalance_thread() is None
    assert _rebalance_threads() == before


def test_helper_starts_named_daemon_thread_when_gate_open(monkeypatch):
    import server

    ran = threading.Event()
    monkeypatch.setattr(server, "_council_weight_rebalance_boot", ran.set)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("DISABLE_BACKGROUND_SCANS", raising=False)

    thread = server._start_council_weight_rebalance_thread()
    assert thread is not None
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert ran.is_set()
    assert thread.daemon
    assert thread.name == THREAD_NAME
