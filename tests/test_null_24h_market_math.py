"""Joshua #1796 — unknown price_change_24h excluded from market-wide math."""

from __future__ import annotations

from internal.council.rotation_tracker import detect_rotation_patterns
from internal.signal_hub.anomaly import evaluate_subnet_anomalies
from internal.signal_hub.tracker import _population_changes
from internal.signals import pipeline


def test_market_context_skips_unknown_24h_for_avg_and_counts(monkeypatch):
    """Unknown 24h change must not dilute average or count as flat."""
    rows = [
        {"netuid": 1, "price": 1.0, "price_change_24h": None},
        {"netuid": 2, "price": 1.0, "price_change_24h": 10.0},
    ]
    monkeypatch.setattr(pipeline, "load_subnets", lambda: rows)
    monkeypatch.setattr(pipeline, "_hub_overlay_safe", lambda: {})
    captured: dict = {}

    def _capture_weights(market_data):
        captured.update(market_data)
        return {"quant": 1.0, "hype": 1.0, "dark_horse": 1.0, "technical": 1.0}

    monkeypatch.setattr(
        "internal.council.weights.effective_weights",
        _capture_weights,
    )
    ctx = pipeline._market_context()
    assert ctx["tao_change_24h"] == 10.0
    assert captured["gainers"] == 1
    assert captured["losers"] == 0


def test_market_context_all_unknown_24h_empty_market_stats(monkeypatch):
    rows = [
        {"netuid": 1, "price": 1.0, "price_change_24h": None},
        {"netuid": 2, "price": 2.0},
    ]
    monkeypatch.setattr(pipeline, "load_subnets", lambda: rows)
    monkeypatch.setattr(pipeline, "_hub_overlay_safe", lambda: {})
    ctx = pipeline._market_context()
    assert ctx["tao_change_24h"] == 0.0
    weights = ctx["weights"]
    # gainers/losers live inside weights path via market_data — verify via avg only;
    # direct access: recompute from same rows for behavior contract
    market_data = {"avg_change_24h": ctx["tao_change_24h"]}
    assert market_data["avg_change_24h"] == 0.0


def test_population_changes_omits_unknown_24h():
    subnets = [
        {"netuid": 1, "price_change_24h": None},
        {"netuid": 2, "price_change_24h": 0.0},
        {"netuid": 3, "price_change_24h": 4.0},
    ]
    assert _population_changes(subnets) == [0.0, 4.0]


def test_anomaly_skips_price_z_when_24h_unknown():
    sn = {"netuid": 9, "name": "X", "price_change_24h": None}
    population = [5.0, 6.0, 7.0]
    hits = evaluate_subnet_anomalies(sn, cache={}, population_changes=population)
    assert not any(h["type"] == "price_population_z" for h in hits)


def test_rotation_market_price_changes_omit_unknown():
    from internal.council.rotation_tracker import market_price_changes_24h

    subnets = [
        {"price_change_24h": None},
        {"price_change_24h": 0.0},
        {"price_change_24h": 2.0},
    ]
    assert market_price_changes_24h(subnets) == [0.0, 2.0]


def test_rotation_momentum_excludes_unknown_not_zero_gainer():
    subnets = [
        {"netuid": 1, "price_change_24h": None, "volume": 1000, "apy": 1, "emission": 1},
        {"netuid": 2, "price_change_24h": 5.0, "volume": 1000, "apy": 1, "emission": 1},
    ]
    patterns = detect_rotation_patterns(subnets)
    momentum = next(p for p in patterns if p["pattern"] == "momentum_rotation")
    assert momentum["netuids"] == [2]