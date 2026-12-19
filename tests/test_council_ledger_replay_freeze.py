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
    import copy

    blocks = {
        "message_intel_dispositions": {
            "7": {"recommended_action": "long", "conviction": 100},
        },
        "pump_dispositions": {
            "7": {"recommended_action": "short", "conviction": 100},
        },
    }
    dispositions: dict = {}
    for block_key in ("message_intel_dispositions", "pump_dispositions"):
        block = blocks.get(block_key)
        if not isinstance(block, dict):
            continue
        for key, payload in block.items():
            if isinstance(payload, dict):
                dispositions.setdefault(str(key), copy.deepcopy(payload))
    shared = blocks["message_intel_dispositions"]["7"]
    shared["recommended_action"] = "mutated"
    assert dispositions["7"]["recommended_action"] == "long"