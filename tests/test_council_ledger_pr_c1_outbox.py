"""PR-C1 outbox drain tests (issue #1743: 23b-23m subset)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import internal.owner_guard as og
from internal.council_ledger.outbox import drain_outbox_events, reset_outbox_drain_state_for_tests
from internal.council_ledger.store import CouncilLedgerWriter
from tests.council_ledger_test_isolation import isolate_ledger_data_paths


@pytest.fixture
def ledger_env(tmp_path, monkeypatch):
    monkeypatch.setenv("OWNER_GUARD_SKIP", "1")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    paths = isolate_ledger_data_paths(tmp_path, monkeypatch)
    preds = paths["predictions"]
    og.reset_owner_guard_for_tests()
    ok, _ = og.try_acquire_write_owner_lock()
    assert ok
    db = str(tmp_path / "council.db")
    reset_outbox_drain_state_for_tests()
    yield db, str(preds)
    og.reset_owner_guard_for_tests()


def _writer(db: str) -> CouncilLedgerWriter:
    return CouncilLedgerWriter(db)


def _pending(w: CouncilLedgerWriter) -> list:
    return w.list_pending_outbox_events()


def test_model_hold_writes_no_ledger_prediction(ledger_env):
    db, _ = ledger_env
    w = _writer(db)
    res = w.commit_daily_build(
        attempt_id="mh1",
        pick_date_utc="2027-01-02",
        as_of="2027-01-02T00:15:00Z",
        kind="model_hold",
        netuid=None,
        prediction_id=None,
        scored_rows=[{"netuid": 1, "total_score": 1.0, "is_tradable": True}],
        outbox_shadow_prediction={"id": "shadow-mh1", "shadow": True, "horizon_type": "day"},
        outbox_decision_row={"date": "2027-01-02", "action": "HOLD"},
    )
    assert res.ok
    import sqlite3

    assert sqlite3.connect(db).execute("SELECT COUNT(*) FROM predictions").fetchone()[0] == 0
    w.close()


def test_outbox_skip_without_keys_stays_pending(ledger_env, monkeypatch):
    db, preds = ledger_env
    w = _writer(db)

    def refuse(_pred, **kwargs):
        from internal.learning.predictions_store import (
            PersistOutcome,
            PersistReason,
            PersistResult,
        )

        return PersistResult(PersistOutcome.REFUSED, PersistReason.UNREADABLE)

    monkeypatch.setattr(
        "internal.council_ledger.outbox.append_prediction_result",
        refuse,
    )
    w._insert_outbox_event(
        pick_date_utc="2027-01-03",
        kind="mirror_prediction_primary",
        payload={
            "prediction": {"id": "p-pend", "netuid": 1, "horizon_type": "day"},
            "prediction_id": "p-pend",
        },
    )
    summary = drain_outbox_events(w, today_utc="2027-01-03", predictions_path=preds)
    assert summary["pending"] >= 1
    w.close()


def test_duplicate_pending_other_id_blocks_decision_mirror(ledger_env, tmp_path, monkeypatch):
    from datetime import datetime, timezone

    from internal.council_ledger.outbox import drain_outbox_events

    db, preds_path = ledger_env
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    picks = tmp_path / "daily_picks.json"
    picks.write_text("[]")
    monkeypatch.setattr("internal.council.daily_pick_engine.DAILY_PICKS_PATH", str(picks))
    legacy = {
        "id": "legacy-id",
        "netuid": 7,
        "horizon_type": "day",
        "status": "pending",
        "action": "long",
        "predicted_pct": 1.0,
        "horizon_hours": 24,
        "reference_price": 1.0,
        "pick_date": day,
        "created_at": f"{day}T00:00:00Z",
    }
    Path(preds_path).write_text(
        json.dumps({"predictions": [legacy], "resolved": [], "stats": {}})
    )
    w = _writer(db)
    w.commit_daily_build(
        attempt_id="dup1",
        pick_date_utc=day,
        as_of=f"{day}T00:15:00Z",
        kind="published_long",
        netuid=7,
        prediction_id="ledger-id",
        scored_rows=[{"netuid": 7, "total_score": 1.0, "is_tradable": True}],
        outbox_decision_row={"date": day, "action": "LONG", "pick": {"netuid": 7}},
        outbox_prediction={**legacy, "id": "ledger-id"},
    )
    summary = drain_outbox_events(w, today_utc=day, predictions_path=preds_path)
    assert summary["drained"] == 0
    data = json.loads(Path(preds_path).read_text())
    assert [p.get("id") for p in data.get("predictions") or []] == ["legacy-id"]
    assert json.loads(picks.read_text()) == []
    pending = w.list_pending_outbox_events()
    assert all(not r.get("done_at") for r in pending)
    w.close()


def test_heal_succeeded_accepts_ledger_owned():
    from internal.learning.ledger_heal import heal_succeeded

    assert heal_succeeded({"healed": False, "reason": "ledger_owned"}) is True


def test_heal_skips_while_ledger_owns_day(ledger_env, monkeypatch):
    from datetime import datetime, timezone

    db, _ = ledger_env
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    w = _writer(db)
    w.commit_daily_build(
        attempt_id="own1",
        pick_date_utc=today,
        as_of=f"{today}T00:15:00Z",
        kind="model_hold",
        netuid=None,
        prediction_id=None,
        scored_rows=[],
    )
    w.close()
    monkeypatch.setenv("COUNCIL_LEDGER_ENABLED", "on")
    monkeypatch.setattr("internal.council_ledger.paths.council_db_path", lambda: db)
    from internal.learning import ledger_heal

    result = ledger_heal.heal_daily_pick_ledger(dry_run=False)
    assert result.get("reason") == "ledger_owned"
    assert result.get("healed") is False


def test_heal_dry_run_skips_while_ledger_owns_day(ledger_env, monkeypatch):
    """dry_run must still hit read-only ledger_owned guard (Ditto @ 550a6a8f)."""
    from datetime import datetime, timezone

    db, _ = ledger_env
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    w = _writer(db)
    w.commit_daily_build(
        attempt_id="own-dry",
        pick_date_utc=today,
        as_of=f"{today}T00:15:00Z",
        kind="model_hold",
        netuid=None,
        prediction_id=None,
        scored_rows=[],
    )
    w.close()
    monkeypatch.setenv("COUNCIL_LEDGER_ENABLED", "on")
    monkeypatch.setattr("internal.council_ledger.paths.council_db_path", lambda: db)
    from internal.learning import ledger_heal

    result = ledger_heal.heal_daily_pick_ledger(dry_run=True)
    assert result.get("reason") == "ledger_owned"
    assert result.get("healed") is False


def test_outbox_stuck_false_for_young_pending_row(ledger_env, monkeypatch):
    db, preds = ledger_env
    w = _writer(db)

    def refuse(_pred, **kwargs):
        from internal.learning.predictions_store import (
            PersistOutcome,
            PersistReason,
            PersistResult,
        )

        return PersistResult(PersistOutcome.REFUSED, PersistReason.UNREADABLE)

    monkeypatch.setattr(
        "internal.council_ledger.outbox.append_prediction_result",
        refuse,
    )
    w._insert_outbox_event(
        pick_date_utc="2027-01-05",
        kind="mirror_prediction_primary",
        payload={
            "prediction": {"id": "p-stuck-young", "netuid": 1, "horizon_type": "day"},
            "prediction_id": "p-stuck-young",
        },
    )
    reset_outbox_drain_state_for_tests()
    for _ in range(2):
        summary = drain_outbox_events(w, today_utc="2027-01-05", predictions_path=preds)
    assert summary["pending"] >= 1
    assert summary.get("max_pending_age_ticks", 0) < 2
    assert summary["stuck"] is False
    w.close()


def test_outbox_stuck_true_when_pending_row_ages(ledger_env, monkeypatch):
    db, preds = ledger_env
    w = _writer(db)

    def refuse(_pred, **kwargs):
        from internal.learning.predictions_store import (
            PersistOutcome,
            PersistReason,
            PersistResult,
        )

        return PersistResult(PersistOutcome.REFUSED, PersistReason.UNREADABLE)

    monkeypatch.setattr(
        "internal.council_ledger.outbox.append_prediction_result",
        refuse,
    )
    w._insert_outbox_event(
        pick_date_utc="2027-01-06",
        kind="mirror_prediction_primary",
        payload={
            "prediction": {"id": "p-stuck-old", "netuid": 1, "horizon_type": "day"},
            "prediction_id": "p-stuck-old",
        },
    )
    reset_outbox_drain_state_for_tests()
    summary = {}
    for _ in range(3):
        summary = drain_outbox_events(w, today_utc="2027-01-06", predictions_path=preds)
    assert summary["pending"] >= 1
    assert summary.get("max_pending_age_ticks", 0) >= 2
    assert summary["stuck"] is True
    w.close()


_REPO_DATA_FILES = (
    "data/daily_picks.json",
    "data/predictions.json",
    "data/judge_portfolios.json",
)


def _repo_data_snapshot() -> dict[str, bytes]:
    return {
        path: Path(path).read_bytes() if Path(path).is_file() else b"" for path in _REPO_DATA_FILES
    }


def test_retract_before_first_outbox_drain_does_not_wedge_successor(ledger_env):
    """Gemini P1-1: retract with seq=1 outbox still pending must not publish pred-old or stick."""
    from internal.council_ledger.outbox import _utc_today

    repo_before = _repo_data_snapshot()
    today = _utc_today()
    db, preds = ledger_env
    w = _writer(db)
    scored = [{"netuid": 7, "is_tradable": True, "total_score": 70.0}]
    audit = {
        "confidence_raw": 0.7,
        "confidence_pre_audit": 0.7,
        "confidence_post_audit": 0.7,
        "publish_gate": 0.5,
        "blockers": [],
        "red_team": {},
    }
    assert w.commit_daily_build(
        attempt_id="pre1",
        pick_date_utc=today,
        as_of=f"{today}T00:10:00Z",
        kind="published_long",
        netuid=7,
        prediction_id="pred-old",
        scored_rows=scored,
        build_provenance={"code_sha": "x", "scorer_digest": "y", "weights_applied": {}},
        decision_audit=audit,
        outbox_prediction={
            "id": "pred-old",
            "netuid": 7,
            "horizon_type": "day",
            "pick_date": today,
            "status": "pending",
        },
        outbox_decision_row={"date": today, "action": "LONG"},
    ).ok
    assert _pending(w)
    assert w.retract_gate_recheck(
        pick_date_utc=today,
        successor_kind="published_long",
        successor_netuid=7,
        successor_attempt_id="pre2",
        successor_prediction_id="pred-new",
        as_of=f"{today}T01:00:00Z",
        successor_scored_rows=scored,
        successor_outbox_prediction={
            "id": "pred-new",
            "netuid": 7,
            "horizon_type": "day",
            "pick_date": today,
            "status": "pending",
        },
        successor_outbox_decision_row={"date": today, "action": "LONG"},
    ).ok
    reset_outbox_drain_state_for_tests()
    summary = drain_outbox_events(w, today_utc=today, predictions_path=preds)
    assert summary["pending"] == 0
    assert summary["stuck"] is False
    assert summary["errors"] == []
    ledger_preds = json.loads(Path(preds).read_text(encoding="utf-8"))
    ids = {str(p.get("id")) for p in ledger_preds.get("predictions", [])}
    assert "pred-new" in ids
    assert "pred-old" not in ids
    w.close()
    assert _repo_data_snapshot() == repo_before


def test_retract_outbox_drains_published_long_successor_in_one_pass(ledger_env):
    from internal.council_ledger.outbox import _utc_today

    today = _utc_today()
    db, preds = ledger_env
    w = _writer(db)
    scored = [{"netuid": 7, "is_tradable": True, "total_score": 70.0}]
    audit = {
        "confidence_raw": 0.7,
        "confidence_pre_audit": 0.7,
        "confidence_post_audit": 0.7,
        "publish_gate": 0.5,
        "blockers": [],
        "red_team": {},
    }
    assert w.commit_daily_build(
        attempt_id="pl1",
        pick_date_utc=today,
        as_of=f"{today}T00:10:00Z",
        kind="published_long",
        netuid=7,
        prediction_id="pred-old",
        scored_rows=scored,
        build_provenance={"code_sha": "x", "scorer_digest": "y", "weights_applied": {}},
        decision_audit=audit,
        outbox_prediction={
            "id": "pred-old",
            "netuid": 7,
            "horizon_type": "day",
            "pick_date": today,
            "status": "pending",
        },
        outbox_decision_row={"date": today, "action": "LONG"},
    ).ok
    reset_outbox_drain_state_for_tests()
    drain_outbox_events(w, today_utc=today, predictions_path=preds)
    assert w.retract_gate_recheck(
        pick_date_utc=today,
        successor_kind="published_long",
        successor_netuid=7,
        successor_attempt_id="pl2",
        successor_prediction_id="pred-new",
        as_of=f"{today}T01:00:00Z",
        successor_scored_rows=scored,
        successor_outbox_prediction={
            "id": "pred-new",
            "netuid": 7,
            "horizon_type": "day",
            "pick_date": today,
            "status": "pending",
        },
        successor_outbox_decision_row={"date": today, "action": "LONG"},
    ).ok
    reset_outbox_drain_state_for_tests()
    summary = drain_outbox_events(w, today_utc=today, predictions_path=preds)
    assert summary["pending"] == 0
    assert summary["errors"] == []
    ledger_preds = json.loads(Path(preds).read_text(encoding="utf-8"))
    old_row = next(
        p for p in ledger_preds.get("predictions", []) if str(p.get("id")) == "pred-old"
    )
    assert old_row.get("shadow_reason") == "retracted"
    w.close()
