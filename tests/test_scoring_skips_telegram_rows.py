"""Regression test: scoring paths never run the Telegram conviction query."""
from __future__ import annotations

import pytest

import internal.council.ab_benchmark as ab
import internal.council.pick_explain as pe
import internal.council.scoring_context as sc
import internal.council.state_vector as sv
import internal.message_intel.rollup as rollup
import internal.simivision.caution_cells as cc


def _subnets(n: int = 5):
    return [
        {
            "netuid": i,
            "name": f"SN{i}",
            "symbol": f"S{i}",
            "price": 1.0 + i * 0.1,
            "price_change_1h": 1.0,
            "price_change_24h": -8.0 if i == 2 else 4.0,
            "volume_24h": 100000 + i * 1000,
            "volume": 100000 + i * 1000,
            "market_cap": 5000000,
            "liquidity_usd": 500000,
            "yield_trap": i == 2,
        }
        for i in range(1, n + 1)
    ]


@pytest.fixture
def forbid_telegram_query(monkeypatch):
    calls = []

    def boom(db=None):
        calls.append(True)
        raise AssertionError("scoring must not run _query_conviction_rows")

    monkeypatch.setattr(rollup, "_query_conviction_rows", boom)
    monkeypatch.setattr("internal.council.scenario_memory.get_scenarios", lambda *a, **k: [])
    return calls


def test_score_subnet_for_day_never_queries_telegram(forbid_telegram_query):
    for sn in _subnets(5):
        out = sv.score_subnet_for_day(sn, {})
        assert "telegram_evidence_calibration" not in out
    assert forbid_telegram_query == []


def test_enrich_scoring_market_context_never_queries_telegram(forbid_telegram_query):
    ctx = sc.enrich_scoring_market_context({})
    assert "telegram_conviction_rows" not in ctx
    assert "telegram_conviction_index" not in ctx
    assert "telegram_calibration_health" not in ctx
    assert "scenario_memory_scenarios" in ctx
    assert forbid_telegram_query == []


def test_record_snapshot_never_queries_telegram(tmp_path, monkeypatch, forbid_telegram_query):
    monkeypatch.setattr(ab, "_judge_rankings", lambda rows, ctx: [])
    snap = ab.record_snapshot(_subnets(5), {}, captured_at="2026-12-28T19:00:00Z", path=str(tmp_path / "ab.json"))
    assert len(snap["daily_model"]) == 5
    assert forbid_telegram_query == []


def test_build_caution_cells_never_queries_telegram(tmp_path, monkeypatch, forbid_telegram_query):
    monkeypatch.setattr(cc, "SEEN_PATH", str(tmp_path / "seen.json"))
    monkeypatch.setattr("internal.learning.trail_bus.emit_signal_triggered", lambda *a, **k: None)
    cells = cc.build_caution_cells(_subnets(5), market_context={}, fading_netuids={2})
    assert isinstance(cells, list)
    assert forbid_telegram_query == []


def test_explain_subnet_never_queries_telegram(monkeypatch, forbid_telegram_query):
    monkeypatch.setattr(
        "internal.council.daily_pick_engine.get_today_pick_readonly",
        lambda: {"date": "2026-12-28", "pick": {"subnet": {"netuid": 1}}, "candidate": {"subnet": {"netuid": 1}}},
    )
    out = pe.explain_subnet(1, _subnets(5), {})
    assert out["status"] == "ok"
    assert "telegram_evidence_calibration" not in out
    assert "calibration_source" not in out
    assert forbid_telegram_query == []


def test_record_snapshot_loads_scenario_memory_once(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(
        "internal.council.scenario_memory.get_scenarios", lambda *a, **k: calls.append(1) or []
    )
    monkeypatch.setattr(ab, "_judge_rankings", lambda rows, ctx: [])
    ab.record_snapshot(_subnets(5), {}, captured_at="2026-12-28T19:00:00Z", path=str(tmp_path / "ab.json"))
    assert len(calls) == 1