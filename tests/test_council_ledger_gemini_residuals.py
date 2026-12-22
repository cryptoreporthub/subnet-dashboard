"""Gemini P1 residual closure (audit columns, retract outbox, replay parity)."""

from __future__ import annotations

import json
import os
import sqlite3

import pytest

import internal.owner_guard as og
from internal.council_ledger.store import CouncilLedgerWriter


@pytest.fixture
def ledger_db(tmp_path, monkeypatch):
    monkeypatch.setenv("OWNER_GUARD_SKIP", "1")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    og.reset_owner_guard_for_tests()
    ok, _ = og.try_acquire_write_owner_lock()
    assert ok
    db = str(tmp_path / "council.db")
    yield db
    og.reset_owner_guard_for_tests()


def _sample_subnet(netuid: int, **overrides) -> dict:
    base = {
        "netuid": netuid,
        "name": f"SN{netuid}",
        "symbol": f"SN{netuid}",
        "emission": 2.0,
        "apy": 40.0,
        "volume": 600_000,
        "market_cap": 15_000_000,
        "price": 10.0 + netuid * 0.1,
        "price_change_24h": 8.0 - netuid,
        "price_change_7d": 15.0,
        "price_change_30d": 30.0,
        "status": "active",
    }
    base.update(overrides)
    return base


def test_commit_populates_build_and_decision_audit_columns(ledger_db):
    w = CouncilLedgerWriter(ledger_db)
    scored = [
        {
            "netuid": 1,
            "is_tradable": True,
            "expert_hype": 0.5,
            "expert_flow": 0.5,
            "expert_technical": 0.5,
            "expert_social": 0.5,
            "total_score": 55.0,
        }
    ]
    provenance = {
        "code_sha": "sha-test-abc",
        "scorer_digest": "digest-test",
        "weights_applied": {"quant": 0.25, "hype": 0.25, "dark_horse": 0.25, "technical": 0.25},
    }
    audit = {
        "confidence_raw": 0.62,
        "confidence_pre_audit": 0.62,
        "confidence_post_audit": 0.58,
        "confidence_components": {"prior": 0.5, "completeness": 0.9},
        "publish_gate": 0.5,
        "blockers": [],
        "red_team": {"adjusted_confidence": 0.58, "haircut": 0.05},
    }
    res = w.commit_daily_build(
        attempt_id="audit1",
        pick_date_utc="2027-03-01",
        as_of="2027-03-01T00:15:00Z",
        kind="published_long",
        netuid=1,
        prediction_id="pred-audit1",
        scored_rows=scored,
        build_provenance=provenance,
        decision_audit=audit,
        outbox_prediction={"id": "pred-audit1", "netuid": 1, "horizon_type": "day"},
        outbox_decision_row={"date": "2027-03-01", "action": "LONG"},
    )
    assert res.ok
    conn = sqlite3.connect(ledger_db)
    conn.row_factory = sqlite3.Row
    build = conn.execute("SELECT * FROM builds LIMIT 1").fetchone()
    dec = conn.execute(
        "SELECT * FROM daily_decisions WHERE kind = 'published_long' LIMIT 1"
    ).fetchone()
    w.close()
    assert build["code_sha"] == "sha-test-abc"
    assert build["scorer_digest"] == "digest-test"
    assert build["weights_applied_json"] is not None
    assert json.loads(build["weights_applied_json"])["quant"] == 0.25
    assert dec["confidence_raw"] is not None
    assert dec["confidence_pre_audit"] is not None
    assert dec["confidence_post_audit"] is not None
    assert dec["confidence_components_json"] is not None
    assert dec["publish_gate"] is not None
    assert dec["blockers_json"] is not None
    assert dec["red_team_json"] is not None


def test_retract_gate_enqueues_successor_outbox_mirrors(ledger_db):
    w = CouncilLedgerWriter(ledger_db)
    scored = [
        {
            "netuid": 1,
            "is_tradable": True,
            "total_score": 60.0,
        }
    ]
    first = w.commit_daily_build(
        attempt_id="r1",
        pick_date_utc="2027-03-02",
        as_of="2027-03-02T00:15:00Z",
        kind="published_long",
        netuid=1,
        prediction_id="pred-r1",
        scored_rows=scored,
        build_provenance={"code_sha": "x", "scorer_digest": "y", "weights_applied": {}},
        decision_audit={
            "confidence_raw": 0.6,
            "confidence_pre_audit": 0.6,
            "confidence_post_audit": 0.6,
            "publish_gate": 0.5,
            "blockers": [],
            "red_team": {},
        },
    )
    assert first.ok
    succ = w.retract_gate_recheck(
        pick_date_utc="2027-03-02",
        successor_kind="model_hold",
        successor_netuid=None,
        successor_attempt_id="r2",
        successor_prediction_id=None,
        as_of="2027-03-02T01:00:00Z",
        successor_scored_rows=[],
        successor_outbox_decision_row={"date": "2027-03-02", "action": "HOLD"},
    )
    assert succ.ok
    kinds = [
        r[0]
        for r in sqlite3.connect(ledger_db).execute(
            "SELECT kind FROM outbox_events ORDER BY created_at"
        ).fetchall()
    ]
    w.close()
    assert "mirror_retraction_stamp" in kinds
    assert "mirror_decision" in kinds


def test_pump_pure_matches_for_day_total_and_confidence(monkeypatch):
    from internal.council.state_vector import score_subnet_for_day
    from internal.council_ledger.scorer import score_subnet_pure
    from internal.council_ledger.types import ScoringSnapshot

    ladder = {"subnets": {"1": {"phase": "STIRRING", "composite_score": 0.95}}}
    weights = {"quant": 0.25, "hype": 0.25, "dark_horse": 0.25, "technical": 0.25}
    mc = {
        "weights": weights,
        "impact_strength": 1.0,
        "signal_weights": {"day": {}, "hour": {}},
        "resolver_hit_rate": 0.55,
        "pump_overlay_alpha": 0.25,
        "pump_ladder_state": ladder,
        "telegram_calibration_config": {"enabled": False, "min_samples": 99},
        "soul_map_dispositions_by_netuid": {},
        "skip_pump_overlay": False,
        "_price_cache_override": {},
        "scenario_memory_scenarios": [],
        "telegram_conviction_rows": [],
    }
    sn = _sample_subnet(1)
    snap = ScoringSnapshot(
        subnets=(sn,),
        as_of="2027-01-01T00:00:00Z",
        market_context=dict(mc),
        feed_source_raw="taomarketcap",
        snapshot_status="ok",
        snapshot_degraded=False,
        snapshot_resolved_at="2027-01-01T00:00:00Z",
        publish_gate=0.5,
        resolver_hit_rate=0.55,
        weights_raw=weights,
        weights_applied=weights,
        signal_weights=mc["signal_weights"],
        impact_strength=1.0,
        day_horizon_hours=24,
        red_team_max_haircut=0.12,
        code_sha="parity",
        input_hash="h",
        scorer_digest="d",
        pump_overlay_alpha=0.25,
        pump_ladder_state=ladder,
        telegram_calibration_config=mc["telegram_calibration_config"],
        soul_map_dispositions_by_netuid={},
    )

    def _compare(haircut_applied: bool):
        if haircut_applied:

            def _risk(_ctx):
                return {"applied": True, "haircut": 0.2, "score_before": None, "score_after": None}

            monkeypatch.setattr(
                "internal.council.recovery_context.recovery_risk_adjustment",
                _risk,
            )
        else:
            monkeypatch.setattr(
                "internal.council.recovery_context.recovery_risk_adjustment",
                lambda _ctx: {"applied": False},
            )
        legacy = score_subnet_for_day(dict(sn), dict(mc))
        pure = score_subnet_pure(snap, sn)
        assert abs(float(legacy["total_score"]) - float(pure["total_score"])) < 0.02
        assert abs(float(legacy["confidence"]) - float(pure["confidence"])) < 0.001

    _compare(False)
    _compare(True)


def test_telegram_env_mutation_does_not_drift_pure_score(monkeypatch):
    from datetime import datetime, timedelta, timezone

    from internal.council_ledger.scorer import score_subnet_pure
    from internal.council_ledger.types import ScoringSnapshot
    from internal.message_intel import calibration as cal_mod

    now = datetime.now(timezone.utc)
    conviction_rows = [
        {
            "id": i,
            "source": "telegram",
            "author_id": f"a{i}",
            "timestamp": (now - timedelta(hours=i)).isoformat(),
            "created_at": now.isoformat(),
            "verdict": "bullish",
            "predicted_direction": "up",
            "conviction": 70,
            "tao_usd_price": 1.0,
            "snap_netuid": 2,
            "netuid": 2,
            "outcome": "pump",
            "pump_pct_max": 6.0,
            "price_24h": 1.06,
            "price_24h_recorded_at": (now - timedelta(days=1)).isoformat(),
        }
        for i in range(1, 7)
    ]
    frozen_cfg = {
        "version": 1,
        "enabled": True,
        "min_samples": 4,
        "min_hit_rate": 0.55,
        "max_age_days": 30,
        "current_window_hours": 72,
        "max_adjustment_points": 2.0,
    }
    cal_health = {
        "version": frozen_cfg["version"],
        "enabled": True,
        "active": True,
        "withheld_reasons": [],
        "source": "verified_telegram_24h_outcomes",
        "source_sample_size": 6,
        "verified_resolved_count": 6,
        "hits": 6,
        "hit_rate": 0.85,
        "freshness": {"max_age_days": 30, "latest_resolved_at": now.isoformat(), "fresh_sample_size": 6},
        "thresholds": {
            "min_samples": 4,
            "min_hit_rate": 0.55,
            "max_age_days": 30,
        },
        "factor": 1.05,
    }
    weights = {"quant": 0.25, "hype": 0.25, "dark_horse": 0.25, "technical": 0.25}
    mc = {
        "weights": weights,
        "impact_strength": 1.0,
        "signal_weights": {"day": {}, "hour": {}},
        "resolver_hit_rate": None,
        "pump_overlay_alpha": 0.0,
        "pump_ladder_state": {},
        "telegram_calibration_config": dict(frozen_cfg),
        "telegram_calibration_health": dict(cal_health),
        "telegram_conviction_index": cal_mod.index_conviction_calls(conviction_rows),
        "soul_map_dispositions_by_netuid": {},
        "skip_pump_overlay": True,
        "_price_cache_override": {},
        "scenario_memory_scenarios": [],
        "telegram_conviction_rows": conviction_rows,
    }
    sn = _sample_subnet(2)
    snap = ScoringSnapshot(
        subnets=(sn,),
        as_of="2027-01-01T00:00:00Z",
        market_context=dict(mc),
        feed_source_raw="taomarketcap",
        snapshot_status="ok",
        snapshot_degraded=False,
        snapshot_resolved_at="2027-01-01T00:00:00Z",
        publish_gate=0.5,
        resolver_hit_rate=None,
        weights_raw=weights,
        weights_applied=weights,
        signal_weights=mc["signal_weights"],
        impact_strength=1.0,
        day_horizon_hours=24,
        red_team_max_haircut=0.12,
        code_sha="parity",
        input_hash="h",
        scorer_digest="d",
        pump_overlay_alpha=0.0,
        pump_ladder_state={},
        telegram_calibration_config=dict(frozen_cfg),
        soul_map_dispositions_by_netuid={},
    )
    tele = cal_mod.calibration_for_subnet(
        2,
        conviction_rows=conviction_rows,
        config_snapshot=frozen_cfg,
        calibration_health_snapshot=cal_health,
        conviction_index=mc["telegram_conviction_index"],
    )
    assert tele["adjustment_points"] != 0.0
    before = score_subnet_pure(snap, sn)
    monkeypatch.setenv("TELEGRAM_EVIDENCE_CALIBRATION", "off")
    monkeypatch.setenv("TELEGRAM_EVIDENCE_CALIBRATION_MIN_SAMPLES", "99")
    monkeypatch.setenv("TELEGRAM_EVIDENCE_CALIBRATION_MAX_ADJUSTMENT_POINTS", "0.0")
    after = score_subnet_pure(snap, sn)
    assert before["total_score"] == after["total_score"]
    assert before["confidence"] == after["confidence"]
