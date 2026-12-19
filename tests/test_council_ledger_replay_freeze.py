"""Replay-freeze: pure scores honor frozen disposition map (Gemini P1#1)."""

from __future__ import annotations

from internal.council.memory_scoring import disposition_score_adjustment


def test_disposition_uses_frozen_map_not_live_weights(monkeypatch):
    bullish = {"recommended_action": "long", "conviction": 100}
    frozen = {"7": bullish}

    def boom(*_a, **_k):
        raise AssertionError("live weights must not load when frozen map provided")

    monkeypatch.setattr("internal.council.memory_scoring._load_disposition", boom)
    adj = disposition_score_adjustment({"netuid": 7}, dispositions_by_netuid=frozen)
    assert adj > 0


def test_disposition_empty_frozen_map_skips_live_weights(monkeypatch):
    def boom(*_a, **_k):
        raise AssertionError("live weights must not load when frozen dict passed")

    monkeypatch.setattr("internal.council.memory_scoring._load_disposition", boom)
    assert disposition_score_adjustment({"netuid": 7}, dispositions_by_netuid={}) == 0.0


def test_snapshot_disposition_merge_message_intel_wins_over_pump(monkeypatch):
    from internal.council_ledger.snapshot import resolve_scoring_snapshot

    shared_long = {"recommended_action": "long", "conviction": 100}

    def fake_load(copy_blob=False):
        return {
            "soul_map_state": {
                "message_intel_dispositions": {"7": shared_long},
                "pump_dispositions": {"7": {"recommended_action": "short", "conviction": 100}},
            }
        }

    monkeypatch.setattr("internal.council.weights._load_raw", fake_load)
    sn = {
        "netuid": 7,
        "market_cap": 15_000_000,
        "volume": 600_000,
        "price": 10.0,
        "price_change_24h": 1.0,
        "status": "active",
    }
    snap = resolve_scoring_snapshot(
        [sn],
        {
            "market_context": {
                "weights": {"quant": 0.25, "hype": 0.25, "dark_horse": 0.25, "technical": 0.25},
                "skip_pump_overlay": True,
                "telegram_conviction_rows": [],
            },
            "snapshot_status": "ok",
            "snapshot_degraded": False,
        },
        as_of="2027-01-01T00:00:00Z",
    )
    assert snap.market_context["soul_map_dispositions_by_netuid"]["7"]["recommended_action"] == "long"
    shared_long["recommended_action"] = "mutated"
    assert snap.market_context["soul_map_dispositions_by_netuid"]["7"]["recommended_action"] == "long"
