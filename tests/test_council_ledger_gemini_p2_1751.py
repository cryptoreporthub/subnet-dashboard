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
    from internal.learning import predictions_store

    monkeypatch.setenv("OWNER_GUARD_SKIP", "1")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("COUNCIL_LEDGER_ENABLED", "1")
    (tmp_path / "data").mkdir()
    preds = tmp_path / "data" / "predictions.json"
    preds.write_text(json.dumps({"predictions": [], "resolved": [], "stats": {}}))
    monkeypatch.setattr(predictions_store, "PREDICTIONS_PATH", str(preds))
    pf = tmp_path / "portfolios.json"
    pf.write_text(
        json.dumps(
            {
                "oracle": {"open_positions": [], "closed_positions": [], "summary": {}},
                "echo": {"open_positions": [], "closed_positions": [], "summary": {}},
                "pulse": {"open_positions": [], "closed_positions": [], "summary": {}},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(portfolios, "PORTFOLIOS_PATH", str(pf))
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


def test_write_scheduler_hold_serves_ledger_long_over_disk_hold(tmp_path, monkeypatch):
    import internal.council.daily_pick_engine as dpe

    day = "2026-12-19"
    monkeypatch.setattr(dpe, "_today_str", lambda: day)
    picks = tmp_path / "daily_picks.json"
    picks.write_text(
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
    monkeypatch.setattr(dpe, "DAILY_PICKS_PATH", str(picks))
    monkeypatch.setenv("COUNCIL_LEDGER_ENABLED", "1")

    def fake_terminal(pick_date):
        return {
            "status": "ok",
            "date": pick_date,
            "action": "LONG",
            "netuid": 82,
            "pick": {"netuid": 82, "action": "LONG"},
        }

    monkeypatch.setattr(dpe, "_terminal_pick_from_ledger", fake_terminal)
    monkeypatch.setattr("internal.council_ledger.paths.council_ledger_enabled", lambda: False)
    monkeypatch.setenv("OWNER_GUARD_SKIP", "1")
    out = dpe.write_scheduler_hold("tick failed")
    assert out["action"] == "LONG"
    assert out.get("scheduler_hold") is not True
    assert out["pick"]["netuid"] == 82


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