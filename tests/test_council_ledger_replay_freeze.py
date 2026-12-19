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