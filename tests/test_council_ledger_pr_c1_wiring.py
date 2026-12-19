"""PR-C1 kill switch + scheduler wiring smoke (issue #1743: 25, 25b)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest


def test_kill_switch_off_restores_legacy(monkeypatch, tmp_path):
    monkeypatch.setenv("COUNCIL_LEDGER_ENABLED", "off")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    from internal.council_ledger.paths import council_ledger_enabled

    assert council_ledger_enabled() is False
    db = tmp_path / "council.db"
    assert not db.exists()


def test_pick_score_cache_untouched_when_ledger_on(monkeypatch, tmp_path):
    from internal.council import daily_pick, pick_score_cache

    monkeypatch.setenv("COUNCIL_LEDGER_ENABLED", "on")
    cache_path = tmp_path / "pick_score_cache.json"
    latency_path = tmp_path / "pick_score_latency.jsonl"
    monkeypatch.setattr(pick_score_cache, "CACHE_PATH", str(cache_path))
    monkeypatch.setattr(daily_pick, "LATENCY_PATH", str(latency_path))

    calls = {"cache": 0}

    def _boom(*_a, **_k):
        calls["cache"] += 1
        raise AssertionError("pick_score_cache must not run when ledger on")

    monkeypatch.setattr(pick_score_cache, "begin_session", _boom)
    daily_pick._log_score_latency([], "run-test")
    assert calls["cache"] == 0
    assert not latency_path.exists()