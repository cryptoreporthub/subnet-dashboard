"""Behavioral regressions from Ditto Review 62497619 (PR #1751 head a966d35a)."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

import pytest

import internal.owner_guard as og
from tests.council_ledger_test_isolation import isolate_ledger_data_paths


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _arm(tmp_path, monkeypatch):
    monkeypatch.setenv("COUNCIL_LEDGER_ENABLED", "on")
    monkeypatch.setenv("OWNER_GUARD_SKIP", "1")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    paths = isolate_ledger_data_paths(tmp_path, monkeypatch)
    db = str(tmp_path / "council.db")
    monkeypatch.setattr("internal.council_ledger.paths.council_db_path", lambda: db)
    og.reset_owner_guard_for_tests()
    assert og.try_acquire_write_owner_lock()[0]
    return paths, db


def _mini_snap(subnets):
    from internal.council_ledger.types import ScoringSnapshot

    weights = {"quant": 0.3, "hype": 0.25, "dark_horse": 0.2, "technical": 0.25}
    return ScoringSnapshot(
        subnets=tuple(subnets),
        as_of="2027-01-01T00:00:00Z",
        market_context={"weights": weights, "signal_weights": {}},
        feed_source_raw="taomarketcap",
        snapshot_status="ok",
        snapshot_degraded=False,
        snapshot_resolved_at="2027-01-01T00:00:00Z",
        publish_gate=0.5,
        resolver_hit_rate=0.5,
        weights_raw=weights,
        weights_applied=weights,
        signal_weights={},
        impact_strength=1.0,
        day_horizon_hours=24,
        red_team_max_haircut=0.12,
        code_sha="t",
        input_hash="h",
        scorer_digest="d",
        pump_overlay_alpha=0.25,
        pump_ladder_state={},
        telegram_calibration_config={"enabled": False},
        soul_map_dispositions_by_netuid={},
    )


def test_write_scheduler_hold_generic_error_returns_hold(tmp_path, monkeypatch):
    from internal.council import daily_pick_engine as dpe
    from internal.council_ledger.store import LedgerWriteRefused

    _arm(tmp_path, monkeypatch)
    monkeypatch.setattr(dpe, "_today_str", lambda: "2027-01-01")

    class BoomWriter:
        def __init__(self, *_a, **_k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def record_scheduler_hold(self, **_k):
            raise RuntimeError("disk full")

    monkeypatch.setattr(dpe, "CouncilLedgerWriter", BoomWriter)
    out = dpe.write_scheduler_hold("tick failed")
    assert out["action"] == "HOLD"
    assert out["reason"] == "ledger_write_failed"

    class RefuseWriter(BoomWriter):
        def record_scheduler_hold(self, **_k):
            raise LedgerWriteRefused("owner")

    monkeypatch.setattr(dpe, "CouncilLedgerWriter", RefuseWriter)
    refused = dpe.write_scheduler_hold("tick failed")
    assert refused["action"] == "HOLD"
    assert refused["reason"] == "ledger_write_refused"
    og.reset_owner_guard_for_tests()


def test_score_universe_pure_cancel_raises_and_is_not_ranked():
    from internal.council_ledger.scorer import ScoringCancelled, score_universe_pure

    snap = _mini_snap(
        [
            {"netuid": 1, "name": "A", "price": 1.0, "volume": 1},
            {"netuid": 2, "name": "B", "price": 1.0, "volume": 1},
        ]
    )
    n = {"i": 0}

    def cancel_after_first():
        n["i"] += 1
        return n["i"] > 1

    with pytest.raises(ScoringCancelled):
        score_universe_pure(snap, is_cancelled=cancel_after_first)


def test_tick_one_shot_cancel_commits_empty_data_hold(tmp_path, monkeypatch):
    from internal.council_ledger import tick as tick_mod
    from internal.council_ledger.scorer import ScoringCancelled
    from internal.council_ledger.tick import run_daily_ledger_tick

    _paths, db = _arm(tmp_path, monkeypatch)
    n = {"i": 0}

    def one_shot():
        n["i"] += 1
        return n["i"] == 2

    def score(_snapshot, is_cancelled=None):
        if callable(is_cancelled) and is_cancelled():
            raise ScoringCancelled()
        return [{"netuid": 1, "total_score": 70.0, "is_tradable": True}]

    monkeypatch.setattr(tick_mod, "score_universe_pure", score)
    day = "2027-01-01"
    try:
        run_daily_ledger_tick(
            [{"netuid": 1, "name": "A", "price": 1.0, "volume": 1}],
            {"tao_change_24h": 0.0},
            feed_source="taomarketcap",
            as_of=f"{day}T00:15:00Z",
            is_cancelled=one_shot,
        )
        conn = sqlite3.connect(db)
        scored = conn.execute("SELECT COUNT(*) FROM scored_rows").fetchone()[0]
        kinds = [r[0] for r in conn.execute("SELECT kind FROM daily_decisions").fetchall()]
        conn.close()
        assert scored == 0
        assert kinds == ["data_hold"]
    finally:
        og.reset_owner_guard_for_tests()


def test_select_daily_decision_pure_empty_scored_universe_holds():
    from internal.council.publish_gate import hold_kind_for
    from internal.council_ledger.scorer import select_daily_decision_pure

    snap = _mini_snap([{"netuid": 1, "name": "A", "price": 1.0, "volume": 1}])
    out = select_daily_decision_pure(snap, scored_universe=[])
    assert out["action"] == "HOLD"
    assert out["blockers"] == ["not_tradable"]
    assert hold_kind_for(out["blockers"]) == "data"

    none_score = select_daily_decision_pure(
        snap, scored_universe=[{"netuid": 1, "total_score": None, "confidence": 0.1}]
    )
    assert none_score["action"] == "HOLD"
    assert none_score["score"] == 0.0
    assert "direction_not_bullish" in (none_score.get("blockers") or [])
    assert "confidence_below_gate" in (none_score.get("blockers") or [])


def test_commit_daily_build_default_horizon_follows_day_horizon_hours(tmp_path, monkeypatch):
    from internal.council_ledger.store import CouncilLedgerWriter

    _arm(tmp_path, monkeypatch)
    monkeypatch.setenv("ACC2_DAY_HORIZON_HOURS", "4")
    db = str(tmp_path / "council.db")
    w = CouncilLedgerWriter(db)
    res = w.commit_daily_build(
        attempt_id="h1",
        pick_date_utc="2027-01-01",
        as_of="2027-01-01T00:00:00Z",
        kind="data_hold",
        netuid=None,
        prediction_id=None,
        scored_rows=[],
    )
    assert res.ok
    hours = sqlite3.connect(db).execute("SELECT horizon_hours FROM builds").fetchone()[0]
    assert hours == 4
    w.close()
    og.reset_owner_guard_for_tests()


def test_model_hold_without_netuid_skips_shadow_outbox(tmp_path, monkeypatch):
    from internal.council_ledger import tick as tick_mod
    from internal.council_ledger.tick import run_daily_ledger_tick
    from internal.learning.predictions_store import load_predictions

    paths, db = _arm(tmp_path, monkeypatch)
    day = _today()
    monkeypatch.setattr(tick_mod, "score_universe_pure", lambda *_a, **_k: [])
    monkeypatch.setattr(
        tick_mod,
        "select_daily_decision_pure",
        lambda *_a, **_k: {
            "action": "HOLD",
            "subnet": {"netuid": -1},
            "score": 1.0,
            "confidence": 0.2,
            "final_confidence": 0.2,
            "blockers": ["confidence_below_gate"],
            "prediction": {},
            "expert_contributions": {},
            "signal_impact": {},
        },
    )
    try:
        run_daily_ledger_tick(
            [{"netuid": 1, "name": "A", "price": 1.0, "volume": 1}],
            {"tao_change_24h": 0.0},
            feed_source="taomarketcap",
            as_of=f"{day}T00:15:00Z",
        )
        kinds = [
            r[0]
            for r in sqlite3.connect(db).execute("SELECT kind FROM outbox_events").fetchall()
        ]
        assert "mirror_prediction_shadow" not in kinds
        assert not (load_predictions().get("predictions") or [])
    finally:
        og.reset_owner_guard_for_tests()


def test_retraction_rewrites_already_closed_hit(tmp_path, monkeypatch):
    from internal.judges import portfolios

    isolate_ledger_data_paths(tmp_path, monkeypatch)
    win = {
        "id": "p-closed",
        "netuid": 1,
        "name": "X",
        "direction": "up",
        "predicted_pct": 2.0,
        "horizon_hours": 24,
        "reference_price": 10.0,
    }
    assert portfolios.open_position("oracle", win) is not None
    assert portfolios.close_position("oracle", win, actual_pct=5.0, outcome="hit") is not None
    portfolios.close_open_positions_for_retracted("p-closed", netuid=1)
    closed = portfolios.observe_portfolios()["data"]["oracle"]["closed_positions"]
    row = next(c for c in closed if c.get("id") == "p-closed")
    assert row["outcome"] == "retracted"
    assert row["pnl_pct"] == 0.0
    summary = portfolios.observe_portfolios()["data"]["oracle"]["summary"]
    assert summary.get("win_pct") in (None, 0, 0.0) or summary.get("total_closed") == 0
    portfolios.close_open_positions_for_retracted("p-closed", netuid=1)
    again = portfolios.observe_portfolios()["data"]["oracle"]["closed_positions"]
    assert sum(1 for c in again if c.get("id") == "p-closed") == 1


def test_cfg_from_snapshot_partial_freeze_has_required_keys():
    from internal.message_intel.calibration import (
        DEFAULT_MIN_SAMPLES,
        calibration_health,
        _cfg_from_snapshot,
    )

    cfg = _cfg_from_snapshot({"enabled": True})
    assert cfg["enabled"] is True
    assert cfg["max_age_days"] >= 1
    assert cfg["min_samples"] == DEFAULT_MIN_SAMPLES
    health = calibration_health(conviction_rows=[], config_snapshot={"enabled": True})
    assert "withheld_reasons" in health
    none_merge = _cfg_from_snapshot({"enabled": True, "min_samples": None})
    assert none_merge["min_samples"] == DEFAULT_MIN_SAMPLES
    clamped = _cfg_from_snapshot({"min_hit_rate": 9.0, "max_adjustment_points": 99.0})
    assert clamped["min_hit_rate"] <= 1.0
    assert clamped["max_adjustment_points"] <= 5.0


def test_mark_outbox_done_false_when_no_pending_row(tmp_path, monkeypatch):
    from internal.council_ledger.outbox import drain_outbox_events, reset_outbox_drain_state_for_tests
    from internal.council_ledger.store import CouncilLedgerWriter

    _arm(tmp_path, monkeypatch)
    db = str(tmp_path / "council.db")
    w = CouncilLedgerWriter(db)
    assert w.mark_outbox_done("missing", "ok") == "not_pending"
    w.commit_daily_build(
        attempt_id="d1",
        pick_date_utc="2027-01-01",
        as_of="2027-01-01T00:00:00Z",
        kind="data_hold",
        netuid=None,
        prediction_id=None,
        scored_rows=[],
        outbox_decision_row={"date": "2027-01-01", "action": "HOLD"},
    )
    pending = w.list_pending_outbox_events()
    assert pending
    eid = pending[0]["event_id"]
    assert w.mark_outbox_done(eid, "first") == "marked"
    assert w.mark_outbox_done(eid, "again") == "not_pending"
    reset_outbox_drain_state_for_tests()
    summary = drain_outbox_events(w, today_utc="2027-01-01")
    assert not any(e.get("error") == "owner_guard_lost" for e in summary.get("errors") or [])
    w.close()
    og.reset_owner_guard_for_tests()


def test_write_scheduler_hold_ledger_off_does_not_query_ledger_terminal(tmp_path, monkeypatch):
    from internal.council import daily_pick_engine as dpe

    isolate_ledger_data_paths(tmp_path, monkeypatch)
    monkeypatch.setenv("COUNCIL_LEDGER_ENABLED", "0")
    monkeypatch.setattr(dpe, "_today_str", lambda: "2027-01-01")
    called = {"n": 0}

    def boom(*_a, **_k):
        called["n"] += 1
        raise AssertionError("ledger terminal must not be queried when ledger is off")

    monkeypatch.setattr(dpe, "_terminal_pick_from_ledger", boom)
    out = dpe.write_scheduler_hold("tick failed")
    assert out["action"] == "HOLD"
    assert called["n"] == 0


def test_ops_ledger_health_unreadable_uses_reason(tmp_path):
    from internal.health import routes as health_routes

    db = tmp_path / "corrupt.db"
    db.write_bytes(b"not a sqlite database")
    body = health_routes._ledger_health_snapshot_sync(str(db))
    assert body["ok"] is False
    assert body["reason"] == "ledger_unreadable"
    assert "error" not in body
