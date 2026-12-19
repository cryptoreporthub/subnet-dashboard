"""Gemini BLOCK @ 020449ed — P2 + nits for PR #1751."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

import internal.owner_guard as og
from internal.council_ledger.outbox import drain_outbox_events, reset_outbox_drain_state_for_tests
from internal.council_ledger.snapshot import resolve_scoring_snapshot
from internal.council_ledger.store import CouncilLedgerWriter
from internal.judges import portfolios


def _published_scored(netuid: int, **extra) -> dict:
    row = {"netuid": netuid, "is_tradable": True, "total_score": 70.0, "direction": "up"}
    row.update(extra)
    return row


@pytest.fixture
def ledger_env(tmp_path, monkeypatch):
    from tests.council_ledger_test_isolation import isolate_ledger_data_paths

    monkeypatch.setenv("OWNER_GUARD_SKIP", "1")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("COUNCIL_LEDGER_ENABLED", "1")
    paths = isolate_ledger_data_paths(tmp_path, monkeypatch)
    preds = paths["predictions"]
    db = str(tmp_path / "council.db")
    monkeypatch.setattr("internal.council_ledger.paths.council_db_path", lambda: db)
    reset_outbox_drain_state_for_tests()
    yield db, str(preds)
    og.reset_owner_guard_for_tests()


def _writer(db: str) -> CouncilLedgerWriter:
    og.try_acquire_write_owner_lock()
    return CouncilLedgerWriter(db)


def _audit() -> dict:
    return {
        "confidence_raw": 0.71,
        "confidence_pre_audit": 0.71,
        "confidence_post_audit": 0.71,
        "publish_gate": 0.5,
        "blockers": [],
        "red_team": {},
        "confidence_components": {"x": 1},
    }


def test_retract_stamp_closes_judge_positions_leaves_successor_open(ledger_env):
    from internal.council_ledger.outbox import _utc_today

    today = _utc_today()
    db, preds = ledger_env
    w = _writer(db)
    scored = [_published_scored(7)]
    w.commit_daily_build(
        attempt_id="p2a1",
        pick_date_utc=today,
        as_of=f"{today}T00:10:00Z",
        kind="published_long",
        netuid=7,
        prediction_id="pred-old",
        scored_rows=scored,
        build_provenance={"code_sha": "sha", "scorer_digest": "dig", "weights_applied": {}},
        decision_audit=_audit(),
        outbox_prediction={
            "id": "pred-old",
            "netuid": 7,
            "horizon_type": "day",
            "pick_date": today,
            "status": "pending",
        },
        outbox_decision_row={"date": today, "action": "LONG"},
    )
    reset_outbox_drain_state_for_tests()
    drain_outbox_events(w, today_utc=today, predictions_path=preds)
    w.retract_gate_recheck(
        pick_date_utc=today,
        successor_kind="published_long",
        successor_netuid=8,
        successor_attempt_id="p2a2",
        successor_prediction_id="pred-new",
        as_of=f"{today}T01:00:00Z",
        successor_scored_rows=[_published_scored(8)],
        successor_build_provenance={"code_sha": "sha2", "scorer_digest": "dig2", "weights_applied": {"q": 1}},
        successor_decision_audit=_audit(),
    )
    reset_outbox_drain_state_for_tests()
    drain_outbox_events(w, today_utc=today, predictions_path=preds)
    data = json.loads(Path(preds).read_text(encoding="utf-8"))
    open_ids = set()
    for bucket in ("predictions", "resolved"):
        for row in data.get(bucket, []):
            if row.get("shadow"):
                assert str(row.get("id")) == "pred-old"
            else:
                open_ids.add(str(row.get("id")))
    assert "pred-new" in open_ids
    obs = portfolios.observe_portfolios()
    assert obs["kind"] == "readable"
    pf = obs["data"]
    for name in ("oracle", "echo", "pulse"):
        opens = pf[name].get("open_positions", [])
        assert len(opens) == 1
        assert str(opens[0].get("id")) == "pred-new"
    w.close()


def test_successor_retract_persists_build_provenance_without_outbox_prediction(ledger_env):
    from internal.council_ledger.outbox import _utc_today

    today = _utc_today()
    db, preds = ledger_env
    w = _writer(db)
    scored = [_published_scored(3, signals=[{"signal": "hype", "impact": 0.2}])]
    w.commit_published_long(
        attempt_id="prov1",
        pick_date_utc=today,
        as_of=f"{today}T00:10:00Z",
        netuid=3,
        prediction_id="pred-p1",
        scored_rows=scored,
    )
    w.retract_gate_recheck(
        pick_date_utc=today,
        successor_kind="published_long",
        successor_netuid=4,
        successor_attempt_id="prov2",
        successor_prediction_id="pred-p2",
        as_of=f"{today}T01:00:00Z",
        successor_scored_rows=[
            _published_scored(4, signals=[{"signal": "hype", "impact": 0.2}])
        ],
        successor_build_provenance={"code_sha": "commit-sha", "scorer_digest": "sc-dig", "weights_applied": {"a": 0.1}},
        successor_decision_audit=_audit(),
    )
    conn = sqlite3.connect(db)
    build = conn.execute(
        "SELECT code_sha, scorer_digest FROM builds WHERE code_sha = ?", ("commit-sha",)
    ).fetchone()
    assert build == ("commit-sha", "sc-dig")
    sig = conn.execute("SELECT COUNT(*) FROM scored_row_signals WHERE signal = ?", ("hype",)).fetchone()
    assert sig and sig[0] >= 1
    dec = conn.execute(
        "SELECT confidence_raw, publish_gate FROM daily_decisions WHERE kind = 'published_long' ORDER BY seq DESC LIMIT 1"
    ).fetchone()
    assert dec and dec[0] == pytest.approx(0.71)
    w.close()


def test_snapshot_freezes_telegram_config_before_enrich(monkeypatch):
    calls = []

    def fake_config():
        calls.append("config")
        return {"min_rows": 3, "tag": "v1"}

    def fake_enrich(ctx):
        calls.append("enrich")
        if "telegram_calibration_config" in ctx:
            ctx["telegram_calibration_config"]["tag"] = "mutated-in-enrich"
        return dict(ctx)

    monkeypatch.setattr(
        "internal.message_intel.calibration._config",
        fake_config,
        raising=False,
    )
    with patch(
        "internal.council.scoring_context.enrich_scoring_market_context",
        side_effect=fake_enrich,
    ):
        snap = resolve_scoring_snapshot([], feed_meta={}, as_of="2026-12-19T00:00:00Z")
    assert calls.index("config") < calls.index("enrich")
    assert snap.telegram_calibration_config.get("tag") == "v1"
    assert snap.market_context["telegram_calibration_config"].get("tag") == "v1"


def test_snapshot_deepcopies_caller_dispositions():
    shared = {"82": {"disposition": "bullish"}}
    snap = resolve_scoring_snapshot(
        [],
        feed_meta={"soul_map_dispositions_by_netuid": shared},
        as_of="2026-12-19T00:00:00Z",
    )
    shared["82"]["disposition"] = "bearish"
    assert snap.soul_map_dispositions_by_netuid["82"]["disposition"] == "bullish"


def test_snapshot_dispositions_honor_patched_soul_map_path(tmp_path, monkeypatch):
    """Call-time SOUL_MAP_PATH, not _load_raw's import-time default (Ditto r4989921558)."""
    soul = tmp_path / "soul_map.json"
    soul.write_text(
        json.dumps(
            {
                "soul_map_state": {
                    "message_intel_dispositions": {
                        "4242": {"recommended_action": "long", "conviction": 99}
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr("internal.council.weights.SOUL_MAP_PATH", str(soul))
    snap = resolve_scoring_snapshot(
        [],
        {
            "market_context": {
                "weights": {"quant": 0.25, "hype": 0.25, "dark_horse": 0.25, "technical": 0.25},
                "skip_pump_overlay": True,
                "telegram_conviction_rows": [],
            },
            "snapshot_status": "ok",
            "snapshot_degraded": False,
            "signal_weights": {},
            "impact_strength": 1.0,
            "telegram_calibration_config": {},
        },
        as_of="2026-12-19T00:00:00Z",
    )
    assert snap.soul_map_dispositions_by_netuid["4242"]["recommended_action"] == "long"


def test_write_scheduler_hold_serves_ledger_long_over_disk_hold(tmp_path, monkeypatch):
    import internal.council.daily_pick_engine as dpe
    import internal.owner_guard as og
    from internal.council_ledger.store import CouncilLedgerWriter
    from tests.council_ledger_test_isolation import isolate_ledger_data_paths

    day = "2026-12-19"
    monkeypatch.setattr(dpe, "_today_str", lambda: day)
    monkeypatch.setenv("OWNER_GUARD_SKIP", "1")
    monkeypatch.setenv("COUNCIL_LEDGER_ENABLED", "1")
    og.reset_owner_guard_for_tests()
    og.try_acquire_write_owner_lock()
    try:
        paths = isolate_ledger_data_paths(tmp_path, monkeypatch)
        db = str(tmp_path / "council.db")
        monkeypatch.setattr("internal.council_ledger.paths.council_db_path", lambda: db)
        Path(paths["picks"]).write_text(
            json.dumps(
                [
                    {
                        "date": day,
                        "action": "HOLD",
                        "scheduler_hold": True,
                        "pick": None,
                    }
                ]
            ),
            encoding="utf-8",
        )
        w = CouncilLedgerWriter(db)
        w.commit_published_long(
            attempt_id="sh1",
            pick_date_utc=day,
            as_of=f"{day}T00:10:00Z",
            netuid=82,
            prediction_id="pred-sh1",
            scored_rows=[{"netuid": 82, "is_tradable": True, "total_score": 1.0}],
        )
        w.close()
        out = dpe.write_scheduler_hold("tick failed")
        assert out["action"] == "LONG"
        assert out.get("scheduler_hold") is not True
        assert out["netuid"] == 82
        assert out["pick"]["netuid"] == 82
    finally:
        og.reset_owner_guard_for_tests()


def test_outbox_legacy_dedupe_done_when_in_resolved_only(tmp_path):
    from internal.council_ledger import outbox as ob
    from internal.learning.predictions_store import PersistOutcome, PersistResult

    result = PersistResult(
        outcome=PersistOutcome.APPLIED,
        reason=None,
        conflicts=(),
        committed_keys=(),
        ledger={"predictions": [], "resolved": [{"id": "rid-1"}]},
    )
    out = ob._persist_to_drain(result, pred_id="rid-1", opens_positions=False)
    assert out["reason"] == "legacy_dedupe_skip"


def test_retraction_does_not_poison_judge_win_pct(tmp_path, monkeypatch):
    from tests.council_ledger_test_isolation import isolate_ledger_data_paths

    isolate_ledger_data_paths(tmp_path, monkeypatch)
    win = {
        "id": "pred-win",
        "netuid": 1,
        "name": "Win",
        "direction": "up",
        "predicted_pct": 2.0,
        "horizon_hours": 24,
        "reference_price": 10.0,
    }
    retract = {
        "id": "pred-r1",
        "netuid": 2,
        "name": "Retract",
        "direction": "up",
        "predicted_pct": 1.0,
        "horizon_hours": 24,
        "reference_price": 10.0,
    }
    assert portfolios.open_position("oracle", win) is not None
    assert portfolios.close_position("oracle", win, actual_pct=5.0, outcome="hit") is not None
    before = portfolios.observe_portfolios()["data"]["oracle"]["summary"]
    assert before["win_pct"] == 1.0
    assert before["loss_count"] == 0
    assert before["total_closed"] == 1
    assert portfolios.open_position("oracle", retract) is not None
    portfolios.close_open_positions_for_retracted("pred-r1", netuid=2)
    after = portfolios.observe_portfolios()["data"]["oracle"]["summary"]
    assert after["win_pct"] == 1.0
    assert after["loss_count"] == 0
    assert after["total_closed"] == 1
    assert after["daily"]["total"] == 1
    assert after["daily"]["win_pct"] == 1.0
    closed = portfolios.observe_portfolios()["data"]["oracle"]["closed_positions"]
    assert any(c.get("outcome") == "retracted" for c in closed)


def test_write_scheduler_hold_preserves_rich_disk_pick_over_ledger_stub(
    tmp_path, monkeypatch
):
    import internal.council.daily_pick_engine as dpe
    from tests.council_ledger_test_isolation import isolate_ledger_data_paths

    day = "2026-12-19"
    monkeypatch.setattr(dpe, "_today_str", lambda: day)
    monkeypatch.setenv("OWNER_GUARD_SKIP", "1")
    monkeypatch.setenv("COUNCIL_LEDGER_ENABLED", "1")
    og.reset_owner_guard_for_tests()
    og.try_acquire_write_owner_lock()
    try:
        paths = isolate_ledger_data_paths(tmp_path, monkeypatch)
        db = str(tmp_path / "council.db")
        monkeypatch.setattr("internal.council_ledger.paths.council_db_path", lambda: db)
        rich = {
            "date": day,
            "action": "LONG",
            "brief": {"move": "LONG", "why": "rich"},
            "confidence": 0.81,
            "reasons": ["alpha"],
            "subnet": {"netuid": 82, "name": "SN82"},
            "pick": {"netuid": 82, "action": "LONG"},
        }
        Path(paths["picks"]).write_text(json.dumps([rich]), encoding="utf-8")
        w = CouncilLedgerWriter(db)
        w.commit_published_long(
            attempt_id="sh-rich",
            pick_date_utc=day,
            as_of=f"{day}T00:10:00Z",
            netuid=82,
            prediction_id="pred-sh-rich",
            scored_rows=[{"netuid": 82, "is_tradable": True, "total_score": 1.0}],
        )
        w.close()
        out = dpe.write_scheduler_hold("tick failed")
        assert out["brief"] == rich["brief"]
        assert out["confidence"] == 0.81
        assert out["reasons"] == ["alpha"]
        assert out["subnet"]["netuid"] == 82
        assert set(out["pick"].keys()) >= {"netuid", "action"}
    finally:
        og.reset_owner_guard_for_tests()


def test_snapshot_deepcopies_pump_ladder_and_signal_weights():
    ladder = {"subnets": {"1": {"phase": "STIRRING"}}}
    weights = {"day": {"hype": 0.4}}
    snap = resolve_scoring_snapshot(
        [],
        feed_meta={
            "pump_ladder_state": ladder,
            "signal_weights": weights,
            "market_context": {
                "weights": {"quant": 0.25, "hype": 0.25, "dark_horse": 0.25, "technical": 0.25},
                "skip_pump_overlay": True,
                "telegram_conviction_rows": [],
            },
        },
        as_of="2026-12-19T00:00:00Z",
    )
    ladder["subnets"]["1"]["phase"] = "DORMANT"
    weights["day"]["hype"] = 0.0
    assert snap.pump_ladder_state["subnets"]["1"]["phase"] == "STIRRING"
    assert snap.market_context["pump_ladder_state"]["subnets"]["1"]["phase"] == "STIRRING"
    assert snap.signal_weights["day"]["hype"] == 0.4
    assert snap.market_context["signal_weights"]["day"]["hype"] == 0.4


def test_legacy_dedupe_skip_opens_positions_when_pred_unresolved(monkeypatch):
    from internal.council_ledger import outbox as ob
    from internal.learning.predictions_store import PersistOutcome, PersistResult

    reset_outbox_drain_state_for_tests()
    opened: list = []

    def fake_open(row, scores):
        opened.append(row.get("id"))

    monkeypatch.setattr(
        "internal.judges.portfolios.open_positions_for_prediction", fake_open
    )
    result = PersistResult(
        outcome=PersistOutcome.APPLIED,
        reason=None,
        conflicts=(),
        committed_keys=(),
        ledger={
            "predictions": [{"id": "pred-retry", "netuid": 3, "name": "R"}],
            "resolved": [],
        },
    )
    out = ob._persist_to_drain(result, pred_id="pred-retry", opens_positions=True)
    assert out["reason"] == "legacy_dedupe_skip"
    assert opened == ["pred-retry"]


def test_write_scheduler_hold_does_not_serve_retracted_disk_long(tmp_path, monkeypatch):
    import internal.council.daily_pick_engine as dpe
    from tests.council_ledger_test_isolation import isolate_ledger_data_paths

    day = "2026-12-19"
    monkeypatch.setattr(dpe, "_today_str", lambda: day)
    monkeypatch.setenv("OWNER_GUARD_SKIP", "1")
    monkeypatch.setenv("COUNCIL_LEDGER_ENABLED", "1")
    og.reset_owner_guard_for_tests()
    og.try_acquire_write_owner_lock()
    try:
        paths = isolate_ledger_data_paths(tmp_path, monkeypatch)
        db = str(tmp_path / "council.db")
        monkeypatch.setattr("internal.council_ledger.paths.council_db_path", lambda: db)
        rich = {
            "date": day,
            "action": "LONG",
            "brief": {"move": "LONG"},
            "pick": {"netuid": 82, "action": "LONG"},
            "subnet": {"netuid": 82},
        }
        Path(paths["picks"]).write_text(json.dumps([rich]), encoding="utf-8")
        w = CouncilLedgerWriter(db)
        w.commit_published_long(
            attempt_id="sh-ret",
            pick_date_utc=day,
            as_of=f"{day}T00:10:00Z",
            netuid=82,
            prediction_id="pred-sh-ret",
            scored_rows=[{"netuid": 82, "is_tradable": True, "total_score": 1.0}],
        )
        assert w.retract_gate_recheck(
            pick_date_utc=day,
            successor_kind="model_hold",
            successor_netuid=None,
            successor_attempt_id="sh-ret-h",
            successor_prediction_id=None,
            as_of=f"{day}T01:00:00Z",
            successor_scored_rows=[],
        ).ok
        w.close()
        out = dpe.write_scheduler_hold("tick crashed")
        assert out.get("action") != "LONG"
        assert not out.get("pick")
        assert out.get("netuid") != 82
    finally:
        og.reset_owner_guard_for_tests()


def test_write_scheduler_hold_skips_stale_data_hold_disk(tmp_path, monkeypatch):
    import internal.council.daily_pick_engine as dpe
    from tests.council_ledger_test_isolation import isolate_ledger_data_paths

    day = "2026-12-19"
    monkeypatch.setattr(dpe, "_today_str", lambda: day)
    monkeypatch.setenv("OWNER_GUARD_SKIP", "1")
    monkeypatch.setenv("COUNCIL_LEDGER_ENABLED", "1")
    og.reset_owner_guard_for_tests()
    og.try_acquire_write_owner_lock()
    try:
        paths = isolate_ledger_data_paths(tmp_path, monkeypatch)
        db = str(tmp_path / "council.db")
        monkeypatch.setattr("internal.council_ledger.paths.council_db_path", lambda: db)
        Path(paths["picks"]).write_text(
            json.dumps(
                [{"date": day, "action": "HOLD", "hold_kind": "data", "pick": None}]
            ),
            encoding="utf-8",
        )
        w = CouncilLedgerWriter(db)
        w.commit_published_long(
            attempt_id="sh-dh",
            pick_date_utc=day,
            as_of=f"{day}T00:10:00Z",
            netuid=82,
            prediction_id="pred-sh-dh",
            scored_rows=[{"netuid": 82, "is_tradable": True, "total_score": 1.0}],
        )
        w.close()
        out = dpe.write_scheduler_hold("tick failed")
        assert out.get("hold_kind") != "data"
        assert out.get("action") == "LONG"
        assert out.get("netuid") == 82
    finally:
        og.reset_owner_guard_for_tests()


def test_drain_retraction_pending_when_close_raises(tmp_path, monkeypatch):
    from internal.council_ledger import outbox as ob
    from tests.council_ledger_test_isolation import isolate_ledger_data_paths

    paths = isolate_ledger_data_paths(tmp_path, monkeypatch)
    Path(paths["predictions"]).write_text(
        json.dumps(
            {
                "predictions": [{"id": "pred-c", "netuid": 1}],
                "resolved": [],
                "stats": {},
            }
        ),
        encoding="utf-8",
    )

    def boom(*_a, **_k):
        raise RuntimeError("PortfolioLockTimeout")

    monkeypatch.setattr(
        "internal.judges.portfolios.close_open_positions_for_retracted", boom
    )
    out = ob._drain_retraction(
        {"prediction_id": "pred-c", "netuid": 1},
        predictions_path=paths["predictions"],
    )
    assert str(out.get("pending_reason") or "").startswith("retract_close_failed:")
    assert out.get("done") is not True


def test_legacy_dedupe_skip_does_not_open_retracted(monkeypatch):
    from internal.council_ledger import outbox as ob
    from internal.learning.predictions_store import PersistOutcome, PersistResult

    reset_outbox_drain_state_for_tests()
    opened: list = []
    monkeypatch.setattr(
        "internal.judges.portfolios.open_positions_for_prediction",
        lambda row, scores: opened.append(row.get("id")),
    )
    result = PersistResult(
        outcome=PersistOutcome.APPLIED,
        reason=None,
        conflicts=(),
        committed_keys=(),
        ledger={
            "predictions": [
                {
                    "id": "pred-r-real",
                    "netuid": 3,
                    "shadow": True,
                    "shadow_reason": "retracted",
                }
            ],
            "resolved": [],
        },
    )
    out = ob._persist_to_drain(result, pred_id="pred-r-real", opens_positions=True)
    assert out["reason"] == "legacy_dedupe_skip"
    assert opened == []


def test_finalize_tick_payload_finds_row_date_not_utc_today(tmp_path, monkeypatch):
    from types import SimpleNamespace

    import internal.council.daily_pick_engine as dpe
    from internal.council_ledger.tick import _finalize_tick_payload
    from tests.council_ledger_test_isolation import isolate_ledger_data_paths

    paths = isolate_ledger_data_paths(tmp_path, monkeypatch)
    monkeypatch.setattr(dpe, "_today_str", lambda: "2026-12-20")
    Path(paths["picks"]).write_text(
        json.dumps([{"date": "2026-12-19", "action": "LONG", "pick": {"netuid": 1}}]),
        encoding="utf-8",
    )
    commit = SimpleNamespace(ok=False, outcome="refused_terminal")
    payload = _finalize_tick_payload(
        commit, row={"date": "2026-12-19", "action": "HOLD"}
    )
    assert payload["action"] == "LONG"
    assert payload["pick"]["netuid"] == 1


def test_write_scheduler_hold_recorded_skips_disk(tmp_path, monkeypatch):
    """P1 hold fallthrough: recorded=True must not write daily_picks.json HOLD."""
    import internal.council.daily_pick_engine as dpe
    from tests.council_ledger_test_isolation import isolate_ledger_data_paths

    day = "2026-12-19"
    monkeypatch.setattr(dpe, "_today_str", lambda: day)
    monkeypatch.setenv("OWNER_GUARD_SKIP", "1")
    monkeypatch.setenv("COUNCIL_LEDGER_ENABLED", "1")
    og.reset_owner_guard_for_tests()
    og.try_acquire_write_owner_lock()
    try:
        paths = isolate_ledger_data_paths(tmp_path, monkeypatch)
        db = str(tmp_path / "council.db")
        monkeypatch.setattr("internal.council_ledger.paths.council_db_path", lambda: db)
        before = Path(paths["picks"]).read_text(encoding="utf-8")
        out = dpe.write_scheduler_hold("tick failed")
        assert out["action"] == "HOLD"
        assert out.get("persisted") is True
        assert Path(paths["picks"]).read_text(encoding="utf-8") == before
        kinds = sqlite3.connect(db).execute(
            "SELECT kind FROM daily_decisions WHERE pick_date_utc = ?",
            (day,),
        ).fetchall()
        assert [("scheduler_hold",)] == kinds
        served = dpe.get_today_pick_readonly()
        assert served.get("action") == "HOLD"
        assert served.get("scheduler_hold") is True
        assert served.get("persisted") is True
        assert served.get("pending") is not True
        assert Path(paths["picks"]).read_text(encoding="utf-8") == before
    finally:
        og.reset_owner_guard_for_tests()

