"""Regression tests for rss-heartbeat thread-name and top-frame logging."""

from __future__ import annotations

import logging
import threading
import types

import pytest

import internal.process_memory as pm


def _snapshot_messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.message for r in caplog.records if r.name == "process_memory"]


def test_log_memory_snapshot_includes_live_thread_names_and_top_frames(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    caplog.set_level(logging.INFO, logger="process_memory")
    monkeypatch.setattr("internal.process_memory.read_rss_kb", lambda pid=None: 123456)
    monkeypatch.setattr(pm, "_MAX_HEARTBEAT_THREADS", max(24, threading.active_count() + 8))
    monkeypatch.setattr(pm, "_MAX_HEARTBEAT_THREAD_FRAMES_CHARS", 8000)

    ready = threading.Event()
    release = threading.Event()

    def _pinned_worker_frame() -> None:
        ready.set()
        release.wait(timeout=5.0)

    worker = threading.Thread(
        target=_pinned_worker_frame,
        name="test-heartbeat-worker",
        daemon=True,
    )
    worker.start()
    try:
        assert ready.wait(timeout=5.0)
        pm.log_memory_snapshot("rss-heartbeat run_mode=worker")
    finally:
        release.set()
        worker.join(timeout=5.0)

    msgs = _snapshot_messages(caplog)
    assert len(msgs) == 1
    msg = msgs[0]
    assert "rss-heartbeat run_mode=worker" in msg
    assert "rss_kb=123456" in msg
    assert "threads=" in msg
    assert "thread_frames=" in msg
    assert "MainThread=" in msg
    assert "test-heartbeat-worker=" in msg
    # Verify filename:lineno:funcname shape on our thread entry
    frames_part = msg.split("thread_frames=", 1)[1]
    entries = dict(item.split("=", 1) for item in frames_part.split(",") if "=" in item)
    assert "test-heartbeat-worker" in entries
    parts = entries["test-heartbeat-worker"].split(":")
    assert len(parts) == 3, entries["test-heartbeat-worker"]
    assert parts[0].endswith(".py")
    assert parts[1].isdigit()
    assert parts[2]


def test_log_memory_snapshot_handles_missing_ident_missing_frame_and_frame_error(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    caplog.set_level(logging.INFO, logger="process_memory")
    monkeypatch.setattr("internal.process_memory.read_rss_kb", lambda pid=None: 42000)

    class _BadFrame:
        @property
        def f_code(self):
            raise RuntimeError("boom reading f_code")

    fake_threads = [
        types.SimpleNamespace(name="no-ident-thread", ident=None),
        types.SimpleNamespace(name="exited-thread", ident=999001),
        types.SimpleNamespace(name="broken-frame-thread", ident=999002),
        types.SimpleNamespace(
            name="ok-thread",
            ident=999003,
        ),
    ]
    ok_frame = types.SimpleNamespace(
        f_code=types.SimpleNamespace(
            co_filename="/app/internal/pump/scheduler.py",
            co_name="_run_pump_scan",
        ),
        f_lineno=214,
    )
    monkeypatch.setattr(pm.threading, "enumerate", lambda: fake_threads)
    monkeypatch.setattr(pm.threading, "active_count", lambda: len(fake_threads))
    monkeypatch.setattr(
        pm.sys,
        "_current_frames",
        lambda: {999002: _BadFrame(), 999003: ok_frame},
    )

    pm.log_memory_snapshot("rss-heartbeat run_mode=worker")

    msgs = _snapshot_messages(caplog)
    assert len(msgs) == 1
    msg = msgs[0]
    assert "rss_kb=42000" in msg
    assert "threads=4" in msg
    assert "no-ident-thread=no_ident" in msg
    assert "exited-thread=no_frame" in msg
    assert "broken-frame-thread=frame_error" in msg
    assert "ok-thread=pump/scheduler.py:214:_run_pump_scan" in msg


def test_log_memory_snapshot_survives_current_frames_exception_and_unknown_rss(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    caplog.set_level(logging.INFO, logger="process_memory")
    monkeypatch.setattr("internal.process_memory.read_rss_kb", lambda pid=None: None)

    def _boom():
        raise RuntimeError("sys._current_frames failed")

    monkeypatch.setattr(pm.sys, "_current_frames", _boom)

    pm.log_memory_snapshot("rss-heartbeat run_mode=web")

    msgs = _snapshot_messages(caplog)
    assert len(msgs) == 1
    msg = msgs[0]
    assert "rss-heartbeat run_mode=web" in msg
    assert "rss_kb=unknown" in msg
    assert "thread_frames=unavailable" in msg


def test_format_thread_frames_resolves_module_caps_at_call_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Runtime rebind of module cap constants must affect no-arg ``_format_thread_frames``."""
    fake_threads = [
        types.SimpleNamespace(name=f"worker-{i}", ident=4000 + i) for i in range(20)
    ]
    fake_frames = {
        4000 + i: types.SimpleNamespace(
            f_code=types.SimpleNamespace(
                co_filename="/app/internal/foo.py",
                co_name="bar",
            ),
            f_lineno=1,
        )
        for i in range(20)
    }
    monkeypatch.setattr(pm.threading, "enumerate", lambda: fake_threads)
    monkeypatch.setattr(pm.sys, "_current_frames", lambda: dict(fake_frames))
    monkeypatch.setattr(pm, "_MAX_HEARTBEAT_THREADS", 3)

    out = pm._format_thread_frames()
    listed = [p for p in out.split(",") if "=" in p]
    assert len(listed) == 3
    assert out.endswith(",+17_more")


def test_log_memory_snapshot_respects_runtime_rebound_caps(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    caplog.set_level(logging.INFO, logger="process_memory")
    monkeypatch.setattr("internal.process_memory.read_rss_kb", lambda pid=None: 99)
    monkeypatch.setattr(pm, "_MAX_HEARTBEAT_THREADS", 2)
    monkeypatch.setattr(pm, "_MAX_HEARTBEAT_THREAD_FRAMES_CHARS", 5000)

    fake_threads = [
        types.SimpleNamespace(name=f"snap-thread-{i}", ident=5000 + i) for i in range(10)
    ]
    fake_frames = {
        5000 + i: types.SimpleNamespace(
            f_code=types.SimpleNamespace(
                co_filename="/app/internal/process_memory.py",
                co_name="worker",
            ),
            f_lineno=10 + i,
        )
        for i in range(10)
    }
    monkeypatch.setattr(pm.threading, "enumerate", lambda: fake_threads)
    monkeypatch.setattr(pm.threading, "active_count", lambda: len(fake_threads))
    monkeypatch.setattr(pm.sys, "_current_frames", lambda: dict(fake_frames))

    pm.log_memory_snapshot("rss-heartbeat run_mode=test")

    msg = _snapshot_messages(caplog)[0]
    frames_part = msg.split("thread_frames=", 1)[1]
    listed = [p for p in frames_part.split(",") if "=" in p]
    assert len(listed) == 2
    assert "+8_more" in frames_part


def test_format_thread_frames_bounds_thread_count_and_length(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_threads = [
        types.SimpleNamespace(name=f"worker-thread-{i:03d}", ident=1000 + i)
        for i in range(60)
    ]
    fake_frames = {
        1000 + i: types.SimpleNamespace(
            f_code=types.SimpleNamespace(
                co_filename="/app/internal/council/resolver_scheduler.py",
                co_name="_run_resolver_cycle",
            ),
            f_lineno=100 + i,
        )
        for i in range(60)
    }
    monkeypatch.setattr(pm.threading, "enumerate", lambda: fake_threads)
    monkeypatch.setattr(pm.sys, "_current_frames", lambda: dict(fake_frames))

    by_count = pm._format_thread_frames(max_threads=5, max_chars=2000)
    assert by_count.endswith(",+55_more"), by_count
    assert len([p for p in by_count.split(",") if "=" in p]) == 5

    by_chars = pm._format_thread_frames(max_threads=60, max_chars=180)
    assert len(by_chars) <= 180, len(by_chars)
    assert "_more" in by_chars, by_chars
    assert "resolver_scheduler.py:" in by_chars, by_chars
    assert "no_frame" not in by_chars, by_chars


def test_format_thread_frames_sanitizes_names_and_keeps_single_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_threads = [
        types.SimpleNamespace(name="bad name=with,chars\nand\ttabs", ident=555),
    ]
    fake_frames = {
        555: types.SimpleNamespace(
            f_code=types.SimpleNamespace(
                co_filename="/secret/home/user/repo/internal/process_memory.py",
                co_name="my_func",
            ),
            f_lineno=88,
        )
    }
    monkeypatch.setattr(pm.threading, "enumerate", lambda: fake_threads)
    monkeypatch.setattr(pm.sys, "_current_frames", lambda: fake_frames)

    out = pm._format_thread_frames()
    assert "\n" not in out
    assert "\t" not in out
    assert " " not in out
    assert "/secret/home/user" not in out
    assert out == "bad_name_with_chars_and_tabs=internal/process_memory.py:88:my_func"


def test_format_thread_frames_prioritizes_heavy_worker_threads_above_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Known heavy-worker threads appearing after 24 ordinary threads must not be dropped."""
    ordinary = [
        types.SimpleNamespace(name=f"request-work_{i:02d}", ident=2000 + i)
        for i in range(30)
    ]
    heavy = [
        types.SimpleNamespace(name="MainThread", ident=3001),
        types.SimpleNamespace(name="resolver-cycle-work_0", ident=3002),
        types.SimpleNamespace(name="pump-ladder-body", ident=3003),
        types.SimpleNamespace(name="score-snap-write_0", ident=3004),
        types.SimpleNamespace(name="daily-pick-work_0", ident=3005),
        types.SimpleNamespace(name="hour-pick-tick", ident=3006),
    ]
    all_threads = ordinary + heavy
    fake_frames = {
        t.ident: types.SimpleNamespace(
            f_code=types.SimpleNamespace(
                co_filename="/app/internal/worker.py",
                co_name="run_job",
            ),
            f_lineno=42,
        )
        for t in all_threads
    }
    monkeypatch.setattr(pm.threading, "enumerate", lambda: list(all_threads))
    monkeypatch.setattr(pm.sys, "_current_frames", lambda: dict(fake_frames))

    out = pm._format_thread_frames(max_threads=24, max_chars=4000)
    assert out.endswith(",+12_more"), out
    entries = [p for p in out.split(",") if "=" in p]
    assert len(entries) == 24
    names = {p.split("=", 1)[0] for p in entries}
    for expected in (
        "MainThread",
        "resolver-cycle-work_0",
        "pump-ladder-body",
        "score-snap-write_0",
        "daily-pick-work_0",
        "hour-pick-tick",
    ):
        assert expected in names, f"{expected} was dropped from {sorted(names)}"


def test_format_thread_frames_prioritizes_hour_pick_work_above_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scheduled hour-pick-work executor thread must be prioritized ahead of the 24-thread cap."""
    ordinary = [
        types.SimpleNamespace(name=f"request-work_{i:02d}", ident=4000 + i)
        for i in range(30)
    ]
    heavy = [
        types.SimpleNamespace(name="hour-pick-work_0", ident=5001),
    ]
    all_threads = ordinary + heavy
    fake_frames = {
        t.ident: types.SimpleNamespace(
            f_code=types.SimpleNamespace(
                co_filename="/app/internal/council/pick_scheduler.py",
                co_name="_run_hour_pick",
            ),
            f_lineno=600,
        )
        for t in all_threads
    }
    monkeypatch.setattr(pm.threading, "enumerate", lambda: list(all_threads))
    monkeypatch.setattr(pm.sys, "_current_frames", lambda: dict(fake_frames))

    out = pm._format_thread_frames(max_threads=24, max_chars=4000)
    names = {p.split("=", 1)[0] for p in out.split(",") if "=" in p}
    assert "hour-pick-work_0" in names, f"hour-pick-work_0 dropped from {sorted(names)}"
