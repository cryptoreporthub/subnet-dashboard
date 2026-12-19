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

    def fake_load(*_a, copy_blob=False, **_k):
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


def test_snapshot_calibration_health_uses_frozen_config_not_env(monkeypatch):
    from internal.council_ledger.snapshot import resolve_scoring_snapshot

    monkeypatch.setenv("TELEGRAM_EVIDENCE_CALIBRATION", "0")
    monkeypatch.setenv("TELEGRAM_EVIDENCE_CALIBRATION_ENABLED", "0")
    frozen = {
        "version": "telegram-outcomes-v1",
        "enabled": True,
        "min_samples": 10,
        "min_hit_rate": 0.55,
        "max_age_days": 30,
        "current_window_hours": 72,
        "max_adjustment_points": 2.0,
    }
    snap = resolve_scoring_snapshot(
        [],
        {
            "telegram_calibration_config": frozen,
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
    assert snap.telegram_calibration_config["enabled"] is True
    health = snap.market_context["telegram_calibration_health"]
    assert health["enabled"] is True
    assert "disabled_by_environment" not in (health.get("withheld_reasons") or [])


def test_snapshot_calibration_config_matches_health():
    from internal.council_ledger.snapshot import resolve_scoring_snapshot

    nested = {
        "version": "telegram-outcomes-v1",
        "enabled": False,
        "min_samples": 10,
        "min_hit_rate": 0.55,
        "max_age_days": 30,
        "current_window_hours": 72,
        "max_adjustment_points": 2.0,
        "tag": "from-market-ctx",
        "nested": {"x": 1},
    }
    top = {
        "version": "telegram-outcomes-v1",
        "enabled": True,
        "min_samples": 10,
        "min_hit_rate": 0.55,
        "max_age_days": 30,
        "current_window_hours": 72,
        "max_adjustment_points": 2.0,
        "tag": "from-meta",
        "nested": {"x": 1},
    }
    snap = resolve_scoring_snapshot(
        [],
        {
            "telegram_calibration_config": top,
            "market_context": {
                "weights": {"quant": 0.25, "hype": 0.25, "dark_horse": 0.25, "technical": 0.25},
                "skip_pump_overlay": True,
                "telegram_conviction_rows": [],
                "telegram_calibration_config": nested,
            },
            "snapshot_status": "ok",
            "snapshot_degraded": False,
        },
        as_of="2027-01-01T00:00:00Z",
    )
    assert snap.telegram_calibration_config["tag"] == "from-meta"
    assert snap.market_context["telegram_calibration_config"]["tag"] == "from-meta"
    health = snap.market_context["telegram_calibration_health"]
    assert health["enabled"] is True
    snap.market_context["telegram_calibration_config"]["nested"]["x"] = 99
    assert snap.telegram_calibration_config["nested"]["x"] == 1


def test_snapshot_keeps_market_context_only_frozen_cfg(monkeypatch):
    """P2-2: freeze passed only inside market_context must not reload live env."""
    from internal.council_ledger.snapshot import resolve_scoring_snapshot

    def boom():
        raise AssertionError("live telegram config must not load")

    monkeypatch.setattr("internal.message_intel.calibration._config", boom)
    nested = {
        "version": "telegram-outcomes-v1",
        "enabled": False,
        "min_samples": 10,
        "min_hit_rate": 0.55,
        "max_age_days": 30,
        "current_window_hours": 72,
        "max_adjustment_points": 2.0,
        "tag": "from-market-ctx-only",
    }
    snap = resolve_scoring_snapshot(
        [],
        {
            "market_context": {
                "weights": {"quant": 0.25, "hype": 0.25, "dark_horse": 0.25, "technical": 0.25},
                "skip_pump_overlay": True,
                "telegram_conviction_rows": [],
                "telegram_calibration_config": nested,
            },
            "snapshot_status": "ok",
            "snapshot_degraded": False,
        },
        as_of="2027-01-01T00:00:00Z",
    )
    assert snap.telegram_calibration_config["tag"] == "from-market-ctx-only"

