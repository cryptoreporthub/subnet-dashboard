"""PR #1751 R4: NEON P1 + Helium P2 caller-observable regressions.

No synthetic uppercase daily-pick stubs. Tick-mirrored rows use action='long'
and pick['subnet']['netuid'].
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import internal.owner_guard as og
from tests.council_ledger_test_isolation import isolate_ledger_data_paths

_SN = {
    "netuid": 19,
    "name": "SN19",
    "price": 10.0,
    "apy": 0.2,
    "emission": 1.0,
    "volume": 600_000,
    "price_change_24h": 1.0,
    "price_change_7d": 5.0,
    "price_change_30d": 8.0,
    "social_mentions": 10,
    "status": "active",
    "market_cap": 15_000_000,
}

_SIGNAL = {
    "impacts": [{"direction": "bullish", "magnitude_pct": 3.0}],
    "net_predicted_pct": 3.0,
    "dominant": "HOT",
}

_CANONICAL = (
    "judge_scores_at_creation",
    "weights_at_creation",
    "experts_involved",
    "signal_impact",
    "pick_score",
    "pick_confidence",
    "subnet_snapshot",
    "magnitude_source",
    "learning_state_at_creation",
    "market_impact",
    "impact_tier",
    "impact_strength",
    "impact_strength_at_creation",
)


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _arm_ledger(tmp_path, monkeypatch):
    monkeypatch.setenv("COUNCIL_LEDGER_ENABLED", "on")
    monkeypatch.setenv("OWNER_GUARD_SKIP", "1")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    paths = isolate_ledger_data_paths(tmp_path, monkeypatch)
    db = str(tmp_path / "council.db")
    monkeypatch.setattr("internal.council_ledger.paths.council_db_path", lambda: db)
    og.reset_owner_guard_for_tests()
    assert og.try_acquire_write_owner_lock()[0]
    return paths, db


def _prediction(day: str) -> dict:
    return {
        "id": "pre-tick",
        "netuid": 19,
        "name": "SN19",
        "direction": "up",
        "predicted_pct": 3.0,
        "horizon_hours": 24,
        "reference_price": 10.0,
        "created_at": f"{day}T00:15:00Z",
        "resolve_at": f"{day}T12:15:00Z",
        "status": "pending",
        "signal_source": "HOT",
        "expert": "quant",
        "horizon_type": "day",
    }


def _long_decision(day: str) -> dict:
    return {
        "action": "long",
        "subnet": {"netuid": 19, "name": "SN19", "symbol": "SN19"},
        "score": 70.0,
        "confidence": 0.8,
        "final_confidence": 0.75,
        "blockers": [],
        "reasons": ["volume surge"],
        "expert_contributions": {
            "quant": 0.8,
            "hype": 0.4,
            "dark_horse": 0.1,
            "technical": 0.2,
        },
        "signal_impact": dict(_SIGNAL),
        "prediction": _prediction(day),
    }


def _fake_score(_snapshot, is_cancelled=None):
    return [
        {
            "netuid": 19,
            "total_score": 70.0,
            "confidence": 0.8,
            "is_tradable": True,
            "expert_contributions": {
                "quant": 0.8,
                "hype": 0.4,
                "dark_horse": 0.1,
                "technical": 0.2,
            },
            "signal_impact": dict(_SIGNAL),
        }
    ]


def _patch_long_tick(monkeypatch, day: str, *, hold: bool = False):
    from internal.council_ledger import tick as tick_mod

    decision = _long_decision(day)
    if hold:
        decision = {
            **decision,
            "action": "HOLD",
            "blockers": ["confidence_below_gate"],
        }
    monkeypatch.setattr(tick_mod, "score_universe_pure", _fake_score)
    monkeypatch.setattr(
        tick_mod, "select_daily_decision_pure", lambda *_a, **_k: decision
    )
    return decision


def test_ledger_mirrored_published_long_feeds_last5_and_sizing(tmp_path, monkeypatch):
    """P1-A: 2-hop — ledger drain must feed last5 / hit-rate / daily scores / size."""
    from internal.council.conviction_bands import judge_calibration_hit_rate
    from internal.council_ledger.tick import run_daily_ledger_tick
    from internal.judges.portfolios import observe_portfolios
    from internal.learning.predictions_store import load_predictions, mutate_predictions
    from internal.learning.routes import _build_last5_from_resolved
    from internal.preview.tribunal_hero import judge_scores_for_daily_pick

    paths, _db = _arm_ledger(tmp_path, monkeypatch)
    day = _today()
    _patch_long_tick(monkeypatch, day)
    try:
        run_daily_ledger_tick(
            [dict(_SN)],
            {"tao_change_24h": 0.0},
            feed_source="taomarketcap",
            as_of=f"{day}T00:15:00Z",
        )
        pending = load_predictions()
        rows = [r for r in (pending.get("predictions") or []) if isinstance(r, dict)]
        assert rows, "drain must mirror a pending prediction"
        row = rows[0]
        for key in _CANONICAL:
            assert row.get(key) not in (None, {}, []), key
        assert isinstance(row["judge_scores_at_creation"], dict)
        assert "oracle" in row["judge_scores_at_creation"]
        stored_conf = float(row["judge_scores_at_creation"]["oracle"]["confidence"])

        def _resolve(data, _raw):
            pred = (data.get("predictions") or []).pop(0)
            pred["status"] = "resolved"
            pred["outcome"] = "hit"
            pred["correct"] = True
            pred["actual_pct"] = 3.0
            data.setdefault("resolved", []).append(pred)
            return data, [pred["id"]], []

        mutate_predictions(
            _resolve,
            path=paths["predictions"],
            caller="r4_test",
            trigger="r4_resolve",
        )
        last5 = _build_last5_from_resolved(load_predictions())
        assert any(t is not None for t in last5["judge_last5"]["oracle"])
        cal = judge_calibration_hit_rate()
        assert cal["n"] >= 1
        daily = json.loads(Path(paths["picks"]).read_text(encoding="utf-8"))[0]
        scores = judge_scores_for_daily_pick(daily)
        assert scores and "oracle" in scores
        obs = observe_portfolios()
        assert obs["kind"] == "readable"
        opened = obs["data"]["oracle"]["open_positions"]
        assert opened, "full-fidelity scores must size a judge position"
        expected = 0.5 + 0.5 * stored_conf
        assert abs(float(opened[0]["size"]) - expected) < 1e-6
    finally:
        og.reset_owner_guard_for_tests()


def test_model_hold_outbox_shadow_is_hold_near_call(tmp_path, monkeypatch):
    from internal.council_ledger.tick import run_daily_ledger_tick
    from internal.learning.predictions_store import load_predictions

    paths, _db = _arm_ledger(tmp_path, monkeypatch)
    day = _today()
    as_of = f"{day}T00:15:00Z"
    _patch_long_tick(monkeypatch, day, hold=True)
    try:
        run_daily_ledger_tick(
            [dict(_SN)],
            {"tao_change_24h": 0.0},
            feed_source="taomarketcap",
            as_of=as_of,
        )
        rows = load_predictions().get("predictions") or []
        assert rows, "model_hold must drain a shadow prediction"
        shadow = rows[0]
        assert shadow.get("pick_source") == "council_shadow"
        assert shadow.get("shadow_reason") == "hold_near_call"
        assert str(shadow.get("created_at") or "").startswith(day)
        for key in _CANONICAL:
            assert shadow.get(key) not in (None, {}, []), key
    finally:
        og.reset_owner_guard_for_tests()


def test_write_scheduler_hold_keeps_real_tick_mirrored_row(tmp_path, monkeypatch):
    """P1-B: agreement against a real tick row (action=long, nested netuid)."""
    from internal.council import daily_pick_engine as dpe
    from internal.council_ledger.tick import run_daily_ledger_tick

    paths, _db = _arm_ledger(tmp_path, monkeypatch)
    day = _today()
    _patch_long_tick(monkeypatch, day)
    monkeypatch.setattr(dpe, "_today_str", lambda: day)
    try:
        run_daily_ledger_tick(
            [dict(_SN)],
            {"tao_change_24h": 0.0},
            feed_source="taomarketcap",
            as_of=f"{day}T00:15:00Z",
        )
        disk = json.loads(Path(paths["picks"]).read_text(encoding="utf-8"))[0]
        assert disk["action"] == "long"
        assert disk["pick"]["subnet"]["netuid"] == 19
        assert "netuid" not in disk["pick"]
        out = dpe.write_scheduler_hold("tick failed")
        assert out["action"] == "long"
        assert out["pick"]["subnet"]["netuid"] == 19
        assert out.get("scheduler_hold") is not True
        after = json.loads(Path(paths["picks"]).read_text(encoding="utf-8"))
        assert after[0]["action"] == "long"
        assert after[0].get("scheduler_hold") is not True
    finally:
        og.reset_owner_guard_for_tests()


def test_write_scheduler_hold_uses_held_decision_not_second_reader(tmp_path, monkeypatch):
    """P2-1: busy Reader must not fall through to the JSON HOLD writer."""
    from internal.council import daily_pick_engine as dpe
    from internal.council_ledger.tick import run_daily_ledger_tick

    paths, _db = _arm_ledger(tmp_path, monkeypatch)
    day = _today()
    _patch_long_tick(monkeypatch, day)
    monkeypatch.setattr(dpe, "_today_str", lambda: day)
    monkeypatch.setattr(dpe, "_disk_agrees_with_held_decision", lambda *_a, **_k: False)

    def boom(self, *_a, **_k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(
        "internal.council_ledger.store.CouncilLedgerReader.__init__", boom
    )
    try:
        run_daily_ledger_tick(
            [dict(_SN)],
            {"tao_change_24h": 0.0},
            feed_source="taomarketcap",
            as_of=f"{day}T00:15:00Z",
        )
        out = dpe.write_scheduler_hold("tick failed")
        assert out.get("scheduler_hold") is not True
        disk = json.loads(Path(paths["picks"]).read_text(encoding="utf-8"))
        assert disk[0]["action"] == "long"
        assert disk[0].get("scheduler_hold") is not True
        assert str(out.get("action") or "").upper() == "LONG"
        assert int(out.get("netuid") or 0) == 19
    finally:
        og.reset_owner_guard_for_tests()


def test_calibration_empty_dict_snapshot_not_live_env(monkeypatch):
    monkeypatch.setenv("TELEGRAM_EVIDENCE_CALIBRATION", "on")
    monkeypatch.setenv("TELEGRAM_EVIDENCE_CALIBRATION_MIN_SAMPLES", "99")
    from internal.message_intel.calibration import (
        DEFAULT_MIN_SAMPLES,
        calibration_for_subnet,
        calibration_health,
    )

    health = calibration_health(config_snapshot={}, conviction_rows=[])
    assert health["thresholds"]["min_samples"] == DEFAULT_MIN_SAMPLES
    assert health["thresholds"]["min_samples"] != 99
    sub = calibration_for_subnet(19, config_snapshot={}, conviction_rows=[])
    assert sub["thresholds"]["min_samples"] == DEFAULT_MIN_SAMPLES


def test_open_positions_failure_keeps_outbox_pending(tmp_path, monkeypatch):
    from internal.council_ledger.tick import run_daily_ledger_tick

    _paths, db = _arm_ledger(tmp_path, monkeypatch)
    day = _today()
    _patch_long_tick(monkeypatch, day)

    def boom(*_a, **_k):
        raise RuntimeError("open failed")

    monkeypatch.setattr(
        "internal.judges.portfolios.open_positions_for_prediction", boom
    )
    try:
        run_daily_ledger_tick(
            [dict(_SN)],
            {"tao_change_24h": 0.0},
            feed_source="taomarketcap",
            as_of=f"{day}T00:15:00Z",
        )
        rows = sqlite3.connect(db).execute(
            "SELECT kind, done_at, last_error FROM outbox_events "
            "WHERE kind = 'mirror_prediction_primary'"
        ).fetchall()
        assert rows, "primary prediction outbox event must exist"
        assert rows[0][1] is None, "open failure must not mark the event done"
        assert "open_positions_failed" in str(rows[0][2] or "")
    finally:
        og.reset_owner_guard_for_tests()


def test_finalize_tick_skips_scheduler_hold_disk(monkeypatch):
    from internal.council_ledger.tick import _finalize_tick_payload
    from internal.council_ledger.types import CommitBuildResult

    stale = {
        "date": "2027-03-01",
        "action": "HOLD",
        "scheduler_hold": True,
        "reason": "stale",
        "pick": None,
    }
    monkeypatch.setattr(
        "internal.council.daily_pick_engine._load_checked",
        lambda: ("ok", [stale], None),
    )
    monkeypatch.setattr(
        "internal.council.daily_pick_engine._find_today",
        lambda *_a, **_k: stale,
    )
    row = {
        "date": "2027-03-01",
        "action": "long",
        "pick": {"subnet": {"netuid": 19}},
    }
    out = _finalize_tick_payload(
        CommitBuildResult(ok=False, outcome="refused_terminal"), row=row
    )
    assert out.get("scheduler_hold") is not True
    assert out.get("action") == "long"


def test_cancelled_tick_does_not_score(tmp_path, monkeypatch):
    from internal.council_ledger import tick as tick_mod
    from internal.council_ledger.tick import run_daily_ledger_tick

    _arm_ledger(tmp_path, monkeypatch)
    calls: list[int] = []

    def spy(_snapshot, is_cancelled=None):
        calls.append(1)
        return []

    monkeypatch.setattr(tick_mod, "score_universe_pure", spy)
    try:
        run_daily_ledger_tick(
            [dict(_SN)],
            {"tao_change_24h": 0.0},
            feed_source="taomarketcap",
            is_cancelled=lambda: True,
            as_of=f"{_today()}T00:15:00Z",
        )
        assert calls == []
    finally:
        og.reset_owner_guard_for_tests()


def test_cancel_latches_when_signal_clears_mid_tick(tmp_path, monkeypatch):
    from internal.council_ledger import tick as tick_mod
    from internal.council_ledger.tick import run_daily_ledger_tick

    _, db = _arm_ledger(tmp_path, monkeypatch)
    answers = iter([False, True])

    def flapping():
        return next(answers, False)

    scoring_calls = []

    def cancelled_mid_scoring(_snapshot, is_cancelled=None):
        scoring_calls.append(1)
        assert is_cancelled()
        return []

    monkeypatch.setattr(tick_mod, "score_universe_pure", cancelled_mid_scoring)
    try:
        run_daily_ledger_tick(
            [dict(_SN)],
            {"tao_change_24h": 0.0},
            feed_source="taomarketcap",
            is_cancelled=flapping,
            as_of=f"{_today()}T00:15:00Z",
        )
        assert len(scoring_calls) == 1
        con = sqlite3.connect(db)
        assert con.execute("SELECT COUNT(*) FROM daily_decisions").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM builds").fetchone()[0] == 0
    finally:
        og.reset_owner_guard_for_tests()


def test_select_daily_decision_pure_uses_snapshot_as_of(monkeypatch):
    from internal.council_ledger.scorer import select_daily_decision_pure
    from internal.council_ledger.snapshot import resolve_scoring_snapshot

    as_of = "2020-01-15T12:00:00Z"
    snap = resolve_scoring_snapshot(
        [dict(_SN)],
        {
            "market_context": {
                "weights": {
                    "quant": 0.25,
                    "hype": 0.25,
                    "dark_horse": 0.25,
                    "technical": 0.25,
                },
                "skip_pump_overlay": True,
                "telegram_conviction_rows": [],
            },
            "snapshot_status": "ok",
            "snapshot_degraded": False,
        },
        as_of=as_of,
    )
    scored = [
        {
            "netuid": 19,
            "total_score": 80.0,
            "confidence": 0.9,
            "signal_impact": dict(_SIGNAL),
            "expert_contributions": {"quant": 0.8, "hype": 0.2, "dark_horse": 0.1, "technical": 0.2},
        }
    ]
    decision = select_daily_decision_pure(snap, scored_universe=scored)
    created = (decision.get("prediction") or {}).get("created_at") or ""
    assert created.startswith("2020-01-15T12:00:00")


def test_large_cap_enriched_outbox_nudge_lowers_impact_strength(tmp_path, monkeypatch):
    """P1 impact_tier: drained large-cap HIT must take the negative nudge branch."""
    from internal.council.resolver import EffectResult, _impact_tier, _nudge_impact_strength
    from internal.council.weights import load_impact_strength
    from internal.council_ledger.tick import run_daily_ledger_tick
    from internal.learning.predictions_store import load_predictions

    soul = tmp_path / "soul_map.json"
    soul.write_text(json.dumps({"adversarial_state": {"impact_strength": 1.0}}), encoding="utf-8")
    monkeypatch.setattr("internal.council.weights.SOUL_MAP_PATH", str(soul))
    monkeypatch.delenv("IMPACT_STRENGTH", raising=False)
    monkeypatch.setenv("LEARNING_FREEZE", "off")
    paths, _db = _arm_ledger(tmp_path, monkeypatch)
    day = _today()
    _patch_long_tick(monkeypatch, day)
    large = dict(_SN, market_cap=150_000_000)
    try:
        run_daily_ledger_tick(
            [large],
            {"tao_change_24h": 0.0},
            feed_source="taomarketcap",
            as_of=f"{day}T00:15:00Z",
        )
        rows = [r for r in (load_predictions().get("predictions") or []) if isinstance(r, dict)]
        assert rows, "drain must mirror a pending prediction"
        row = rows[0]
        assert _impact_tier(row) == "large"
        assert row.get("impact_tier") == "large"
        assert (row.get("learning_state_at_creation") or {}).get("impact_tier") == "large"
        assert float(row.get("impact_strength_at_creation")) == 1.0
        result = _nudge_impact_strength(row, True)
        assert result is EffectResult.APPLIED
        assert load_impact_strength(str(soul)) == 0.98
    finally:
        og.reset_owner_guard_for_tests()


def test_outbox_row_weights_at_creation_are_raw_weights(tmp_path, monkeypatch):
    """Parity with prediction_loop: weights_at_creation is the raw expert weights."""
    from internal.council_ledger.snapshot import resolve_scoring_snapshot
    from internal.council_ledger.tick import run_daily_ledger_tick
    from internal.learning.predictions_store import load_predictions

    paths, _db = _arm_ledger(tmp_path, monkeypatch)
    day = _today()
    as_of = f"{day}T00:15:00Z"
    _patch_long_tick(monkeypatch, day)
    # Bearish breadth reaches risk_off on its own (weights.detect_regime breadth branch);
    # "weak" fell through to chop and left the regime-adjusted weights untested.
    market = {"tao_change_24h": -4.0, "breadth": "bearish"}
    try:
        run_daily_ledger_tick([dict(_SN)], market, feed_source="taomarketcap", as_of=as_of)
        snap = resolve_scoring_snapshot(
            [dict(_SN)],
            {
                "feed_source_raw": "taomarketcap",
                "market_context": {**market, "_subnets": [dict(_SN)]},
                "snapshot_status": "ok",
                "_universe_snapshot_read": True,
            },
            as_of=as_of,
        )
        import pytest

        from internal.council.weights import detect_regime, effective_weights

        bearish = {"avg_change_24h": -4.0, "breadth": "bearish", "volatility": 0, "gainers": 0, "losers": 0}
        chop = {**bearish, "breadth": "weak"}
        assert detect_regime(bearish) == "risk_off"
        assert detect_regime(chop) == "chop"
        # snap.weights_raw is the regime-adjusted weight set; it must reach risk_off, not chop.
        assert snap.weights_raw == pytest.approx(effective_weights(bearish))
        assert snap.weights_raw != pytest.approx(effective_weights(chop))
        assert snap.weights_applied != snap.weights_raw
        rows = [r for r in (load_predictions().get("predictions") or []) if isinstance(r, dict)]
        assert rows, "drain must mirror a pending prediction"
        row = rows[0]
        assert row["weights_at_creation"] == dict(snap.weights_raw)
        assert row["weights_at_creation"] != dict(snap.weights_applied)
    finally:
        og.reset_owner_guard_for_tests()


def test_outbox_daily_pick_magnitude_source_is_preattached(tmp_path, monkeypatch):
    from internal.council_ledger.tick import run_daily_ledger_tick
    from internal.learning.predictions_store import load_predictions

    _arm_ledger(tmp_path, monkeypatch)
    day = _today()
    _patch_long_tick(monkeypatch, day)
    try:
        run_daily_ledger_tick(
            [dict(_SN)], {"tao_change_24h": 0.0},
            feed_source="taomarketcap", as_of=f"{day}T00:15:00Z",
        )
        rows = [r for r in (load_predictions().get("predictions") or []) if isinstance(r, dict)]
        assert rows, "drain must mirror a pending prediction"
        assert rows[0]["predicted_pct"] == 3.0
        assert rows[0]["magnitude_source"] == "preattached"
    finally:
        og.reset_owner_guard_for_tests()


def test_disk_scheduler_hold_does_not_block_older_ledger_outbox_long(tmp_path, monkeypatch):
    """P1 hold-stamp: on-disk scheduler_hold must not refuse an older published LONG."""
    from internal.council_ledger.tick import run_daily_ledger_tick

    paths, db = _arm_ledger(tmp_path, monkeypatch)
    day = _today()
    _patch_long_tick(monkeypatch, day)
    Path(paths["picks"]).write_text(
        json.dumps(
            [
                {
                    "date": day,
                    "action": "HOLD",
                    "scheduler_hold": True,
                    "pick": None,
                    "build_started_at": f"{day}T00:15:10.456789Z",
                    "timestamp_utc": f"{day}T00:15:10.456789Z",
                }
            ]
        ),
        encoding="utf-8",
    )
    try:
        run_daily_ledger_tick(
            [dict(_SN)],
            {"tao_change_24h": 0.0},
            feed_source="taomarketcap",
            as_of=f"{day}T00:15:10Z",
        )
        disk = json.loads(Path(paths["picks"]).read_text(encoding="utf-8"))[0]
        assert str(disk.get("action") or "").lower() == "long"
        assert disk.get("scheduler_hold") is not True
        assert disk.get("pick", {}).get("subnet", {}).get("netuid") == 19
        pending = sqlite3.connect(db).execute(
            "SELECT COUNT(*) FROM outbox_events WHERE done_at IS NULL"
        ).fetchone()[0]
        assert pending == 0
    finally:
        og.reset_owner_guard_for_tests()


def test_snapshot_loads_signal_weights_when_absent(tmp_path, monkeypatch):
    """P1 empty signal_weights: missing freeze must load soul_map, not write {}."""
    from internal.council_ledger.snapshot import resolve_scoring_snapshot

    soul = tmp_path / "soul_map.json"
    soul.write_text(
        json.dumps({"adversarial_state": {"signal_weights": {"day": {"rsi_crossover": 1.5}}}}),
        encoding="utf-8",
    )
    monkeypatch.setattr("internal.council.weights.SOUL_MAP_PATH", str(soul))
    snap = resolve_scoring_snapshot(
        [],
        {
            "market_context": {
                "weights": {
                    "quant": 0.25,
                    "hype": 0.25,
                    "dark_horse": 0.25,
                    "technical": 0.25,
                },
                "skip_pump_overlay": True,
                "telegram_conviction_rows": [],
            }
        },
        as_of="2026-12-19T00:00:00Z",
    )
    assert snap.signal_weights["day"]["rsi_crossover"] == 1.5
    assert snap.market_context["signal_weights"]["day"]["rsi_crossover"] == 1.5


def test_retraction_stamp_after_primary_marks_shadow(tmp_path, monkeypatch):
    """P1 retraction order: same-pass stamp must not leave a live shadow=False row."""
    from internal.council_ledger.outbox import drain_outbox_events, reset_outbox_drain_state_for_tests
    from internal.council_ledger.store import CouncilLedgerWriter
    from internal.learning.predictions_store import load_predictions

    paths, db = _arm_ledger(tmp_path, monkeypatch)
    reset_outbox_drain_state_for_tests()
    day = "2026-12-19"
    pred = {
        "id": "pred-same",
        "netuid": 64,
        "name": "SN64",
        "horizon_type": "day",
        "status": "pending",
        "direction": "up",
        "predicted_pct": 1.0,
        "created_at": f"{day}T00:15:00Z",
        "resolve_at": f"{day}T12:15:00Z",
        "reference_price": 10.0,
        "pick_date": day,
    }
    w = CouncilLedgerWriter(db)
    try:
        w.commit_daily_build(
            attempt_id="ret-1",
            pick_date_utc=day,
            as_of=f"{day}T00:15:00Z",
            kind="published_long",
            netuid=64,
            prediction_id="pred-same",
            scored_rows=[{"netuid": 64, "is_tradable": True, "total_score": 1.0}],
            outbox_prediction=pred,
        )
        w._insert_outbox_event(
            pick_date_utc=day,
            kind="mirror_retraction_stamp",
            payload={"prediction_id": "pred-same", "pick_date_utc": day, "netuid": 64},
        )
        drain_outbox_events(w, today_utc=day, predictions_path=paths["predictions"])
        rows = [
            r
            for r in (load_predictions().get("predictions") or [])
            if isinstance(r, dict) and r.get("id") == "pred-same"
        ]
        assert rows, "primary must land on the JSON ledger"
        assert rows[0].get("shadow") is True
        assert rows[0].get("shadow_reason") == "retracted"
        pending = sqlite3.connect(db).execute(
            "SELECT kind FROM outbox_events WHERE done_at IS NULL"
        ).fetchall()
        assert pending == []
    finally:
        w.close()
        og.reset_owner_guard_for_tests()


def test_retraction_stamp_pending_when_prediction_missing(tmp_path, monkeypatch):
    """Unmatched stamp stays pending; already-retracted stamp is a committed key."""
    from internal.council_ledger.outbox import _drain_retraction

    paths, _db = _arm_ledger(tmp_path, monkeypatch)
    try:
        waiting = _drain_retraction(
            {"prediction_id": "pred-ghost", "netuid": 1},
            predictions_path=paths["predictions"],
            primary_still_pending=True,
        )
        assert waiting.get("pending_reason") == "prediction_not_on_disk"
        assert waiting.get("done") is not True
        missing = _drain_retraction(
            {"prediction_id": "pred-ghost", "netuid": 1},
            predictions_path=paths["predictions"],
        )
        assert missing.get("done") is True
        assert missing.get("reason") == "retraction_stamped"
        Path(paths["predictions"]).write_text(
            json.dumps(
                {
                    "predictions": [
                        {
                            "id": "pred-ghost",
                            "netuid": 1,
                            "shadow": True,
                            "shadow_reason": "retracted",
                        }
                    ],
                    "resolved": [],
                    "stats": {},
                }
            ),
            encoding="utf-8",
        )
        again = _drain_retraction(
            {"prediction_id": "pred-ghost", "netuid": 1},
            predictions_path=paths["predictions"],
        )
        assert again.get("done") is True
        assert again.get("reason") == "retraction_stamped"
    finally:
        og.reset_owner_guard_for_tests()


def test_retraction_missing_row_closes_open_position(tmp_path, monkeypatch):
    """Replit P2-2: missing prediction row must still close an open judge position."""
    from internal.council_ledger.outbox import _drain_retraction
    from internal.judges import portfolios

    paths, _db = _arm_ledger(tmp_path, monkeypatch)
    try:
        opened = portfolios.open_position(
            "oracle",
            {
                "id": "pred-missing",
                "netuid": 7,
                "name": "ghost",
                "direction": "up",
                "predicted_pct": 1.0,
                "horizon_hours": 24,
                "reference_price": 10.0,
            },
        )
        assert opened is not None
        before = portfolios.observe_portfolios()["data"]["oracle"]["open_positions"]
        assert len(before) == 1
        out = _drain_retraction(
            {"prediction_id": "pred-missing", "netuid": 7},
            predictions_path=paths["predictions"],
        )
        after = portfolios.observe_portfolios()["data"]["oracle"]["open_positions"]
        assert out.get("done") is True
        assert out.get("reason") == "retraction_stamped"
        assert after == []
    finally:
        og.reset_owner_guard_for_tests()


def test_snapshot_preserves_explicit_empty_signal_weights(tmp_path, monkeypatch):
    """Gemini P2: frozen signal_weights={} must not leak soul_map."""
    from internal.council_ledger.snapshot import resolve_scoring_snapshot

    soul = tmp_path / "soul_map.json"
    soul.write_text(
        json.dumps({"adversarial_state": {"signal_weights": {"day": {"rsi_crossover": 1.75}}}}),
        encoding="utf-8",
    )
    monkeypatch.setattr("internal.council.weights.SOUL_MAP_PATH", str(soul))
    snap = resolve_scoring_snapshot(
        [],
        {
            "market_context": {
                "signal_weights": {},
                "weights": {
                    "quant": 0.25,
                    "hype": 0.25,
                    "dark_horse": 0.25,
                    "technical": 0.25,
                },
                "skip_pump_overlay": True,
                "telegram_conviction_rows": [],
            }
        },
        as_of="2026-12-19T00:00:00Z",
    )
    assert snap.signal_weights == {}
    assert snap.market_context["signal_weights"] == {}
