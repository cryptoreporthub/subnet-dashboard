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


def _outbox_rows(db: str) -> dict[str, tuple]:
    import sqlite3

    with sqlite3.connect(db) as conn:
        return {
            kind: (done_at, last_error)
            for kind, done_at, last_error in conn.execute(
                "SELECT kind, done_at, last_error FROM outbox_events"
            )
        }


def _commit_long_for_netuid_7(w: CouncilLedgerWriter, day: str, legacy: dict) -> None:
    assert w.commit_daily_build(
        attempt_id="dup1",
        pick_date_utc=day,
        as_of=f"{day}T00:15:00Z",
        kind="published_long",
        netuid=7,
        prediction_id="ledger-id",
        scored_rows=[{"netuid": 7, "total_score": 1.0, "is_tradable": True}],
        outbox_decision_row={"date": day, "action": "LONG", "pick": {"netuid": 7}},
        outbox_prediction={**legacy, "id": "ledger-id"},
    ).ok


def test_legacy_duplicate_primary_drains_and_decision_mirrors_long(ledger_env):
    from datetime import datetime, timezone

    db, preds_path = ledger_env
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    picks = Path(preds_path).parent / "daily_picks.json"
    assert json.loads(picks.read_text()) == []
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
    Path(preds_path).write_text(json.dumps({"predictions": [legacy], "resolved": [], "stats": {}}))
    w = _writer(db)
    _commit_long_for_netuid_7(w, day, legacy)
    summary = drain_outbox_events(w, today_utc=day, predictions_path=preds_path)
    assert [r["action"] for r in json.loads(picks.read_text())] == ["LONG"]
    assert [p.get("id") for p in json.loads(Path(preds_path).read_text())["predictions"]] == [
        "legacy-id"
    ]
    assert w.list_pending_outbox_events() == []
    assert summary["pending"] == 0
    rows = _outbox_rows(db)
    assert rows["mirror_prediction_primary"][0] is not None
    assert rows["mirror_prediction_primary"][1] == "done:legacy_duplicate"
    w.close()


def _refusal(reason, conflicts=()):
    from internal.learning.predictions_store import PersistOutcome, PersistResult

    return lambda _pred, **kw: PersistResult(PersistOutcome.REFUSED, reason, conflicts=conflicts)


@pytest.mark.parametrize(
    "case, expected",
    [
        ("foreign_conflict", "dead_letter:conflict_only"),
        ("empty_keys_no_netuid", "dead_letter:empty_committed_keys"),
    ],
)
def test_permanent_failure_primary_is_dead_lettered_with_its_decision(
    ledger_env, monkeypatch, case, expected
):
    from datetime import datetime, timezone

    from internal.learning.predictions_store import PersistReason

    db, preds_path = ledger_env
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    picks = Path(preds_path).parent / "daily_picks.json"
    assert json.loads(picks.read_text()) == []
    netuid = 7
    refusals = {
        "foreign_conflict": _refusal(PersistReason.CONFLICT_ONLY, (("id", "someone-else"),)),
    }
    if case in refusals:
        monkeypatch.setattr(
            "internal.council_ledger.outbox.append_prediction_result", refusals[case]
        )
    else:
        netuid = None
    w = _writer(db)
    _commit_long_for_netuid_7(
        w, day, {"id": "x", "netuid": netuid, "horizon_type": "day", "pick_date": day}
    )
    drain_outbox_events(w, today_utc=day, predictions_path=preds_path)
    assert w.list_pending_outbox_events() == []
    rows = _outbox_rows(db)
    assert rows["mirror_prediction_primary"][0] is not None
    assert rows["mirror_prediction_primary"][1] == expected
    assert rows["mirror_decision"][0] is not None
    assert rows["mirror_decision"][1] == "dead_letter:primary_dead_lettered"
    assert json.loads(picks.read_text()) == []
    from internal.council_ledger.store import CouncilLedgerReader

    assert w.ledger_health_snapshot()["outbox_dead_letters"] == 2
    assert CouncilLedgerReader(db).ledger_health_snapshot()["outbox_dead_letters"] == 2
    w.close()


def test_guard_loss_between_dead_letter_writes_leaves_primary_pending(ledger_env, monkeypatch):
    from datetime import datetime, timezone

    from internal.learning.predictions_store import PersistReason

    db, preds_path = ledger_env
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    picks = Path(preds_path).parent / "daily_picks.json"
    monkeypatch.setattr(
        "internal.council_ledger.outbox.append_prediction_result",
        _refusal(PersistReason.CONFLICT_ONLY, (("id", "someone-else"),)),
    )
    w = _writer(db)
    _commit_long_for_netuid_7(
        w, day, {"id": "x", "netuid": 7, "horizon_type": "day", "pick_date": day}
    )
    real = w.mark_outbox_dead_letter
    calls = {"n": 0}

    def lose_after_first(event_id, reason):
        calls["n"] += 1
        return real(event_id, reason) if calls["n"] == 1 else False

    monkeypatch.setattr(w, "mark_outbox_dead_letter", lose_after_first)
    summary = drain_outbox_events(w, today_utc=day, predictions_path=preds_path)
    assert any(e.get("error") == "owner_guard_lost" for e in summary["errors"])
    rows = _outbox_rows(db)
    assert rows["mirror_decision"][1] == "dead_letter:primary_dead_lettered"
    assert rows["mirror_prediction_primary"][0] is None
    assert [r["kind"] for r in w.list_pending_outbox_events()] == ["mirror_prediction_primary"]
    assert json.loads(picks.read_text()) == []
    w.close()


def test_malformed_decision_payload_is_dead_lettered(ledger_env):
    db, preds_path = ledger_env
    w = _writer(db)
    w._insert_outbox_event(pick_date_utc="2099-01-01", kind="mirror_decision", payload={})
    w._conn.commit()
    drain_outbox_events(w, today_utc="2099-01-01", predictions_path=preds_path)
    assert w.list_pending_outbox_events() == []
    assert _outbox_rows(db)["mirror_decision"][1] == "dead_letter:missing_daily_pick_row"
    w.close()


_DAY_LEGACY = {"id": "ledger-id", "netuid": 7, "horizon_type": "day", "status": "pending",
               "action": "long", "predicted_pct": 1.0, "horizon_hours": 24,
               "reference_price": 1.0}


def _day_row(day: str) -> dict:
    return {**_DAY_LEGACY, "pick_date": day, "created_at": f"{day}T00:00:00Z"}


@pytest.mark.parametrize("corrupt", ['{"predictions": "not-a-list"}', '{"predictions": [], "resolved": 5}'])
def test_disk_schema_refusal_keeps_primary_and_decision_pending_until_repaired(ledger_env, corrupt):
    from datetime import datetime, timezone

    db, preds_path = ledger_env
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    picks = Path(preds_path).parent / "daily_picks.json"
    good = Path(preds_path).read_text() if Path(preds_path).exists() else ""
    Path(preds_path).write_text(corrupt)
    w = _writer(db)
    _commit_long_for_netuid_7(w, day, _day_row(day))
    for _ in range(3):
        summary = drain_outbox_events(w, today_utc=day, predictions_path=preds_path)
    assert summary["stuck"] is True
    assert {r["kind"] for r in w.list_pending_outbox_events()} == {
        "mirror_prediction_primary",
        "mirror_decision",
    }
    assert w.ledger_health_snapshot()["outbox_dead_letters"] == 0
    assert json.loads(picks.read_text()) == []
    Path(preds_path).write_text(good or json.dumps({"predictions": [], "resolved": [], "stats": {}}))
    drain_outbox_events(w, today_utc=day, predictions_path=preds_path)
    drain_outbox_events(w, today_utc=day, predictions_path=preds_path)
    assert w.list_pending_outbox_events() == []
    assert [r["action"] for r in json.loads(picks.read_text())] == ["LONG"]
    assert [p["id"] for p in json.loads(Path(preds_path).read_text())["predictions"]] == ["ledger-id"]
    w.close()


def test_unidentified_row_conflict_stays_pending_and_drains_after_repair(ledger_env, monkeypatch):
    from datetime import datetime, timezone

    from internal.council_ledger import outbox
    from internal.learning.predictions_store import PersistReason

    db, preds_path = ledger_env
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    picks = Path(preds_path).parent / "daily_picks.json"
    real = outbox.append_prediction_result
    monkeypatch.setattr(
        outbox,
        "append_prediction_result",
        _refusal(PersistReason.CONFLICT_ONLY, (("unidentified", "predictions"),)),
    )
    w = _writer(db)
    _commit_long_for_netuid_7(w, day, _day_row(day))
    for _ in range(3):
        summary = drain_outbox_events(w, today_utc=day, predictions_path=preds_path)
    assert summary["stuck"] is True
    assert {r["kind"] for r in w.list_pending_outbox_events()} == {
        "mirror_prediction_primary",
        "mirror_decision",
    }
    assert w.ledger_health_snapshot()["outbox_dead_letters"] == 0
    monkeypatch.setattr(outbox, "append_prediction_result", real)
    drain_outbox_events(w, today_utc=day, predictions_path=preds_path)
    drain_outbox_events(w, today_utc=day, predictions_path=preds_path)
    assert w.list_pending_outbox_events() == []
    assert [r["action"] for r in json.loads(picks.read_text())] == ["LONG"]
    w.close()


def test_persistent_open_positions_failure_does_not_park_decision(ledger_env, monkeypatch):
    from datetime import datetime, timezone

    db, preds_path = ledger_env
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    picks = Path(preds_path).parent / "daily_picks.json"

    def boom(*_a, **_k):
        raise RuntimeError("portfolio down")

    monkeypatch.setattr("internal.judges.portfolios.open_positions_for_prediction", boom)
    w = _writer(db)
    _commit_long_for_netuid_7(w, day, _day_row(day))
    for _ in range(2):
        drain_outbox_events(w, today_utc=day, predictions_path=preds_path)
    assert [r["action"] for r in json.loads(picks.read_text())] == ["LONG"]
    pending = {r["kind"]: r["last_error"] for r in w.list_pending_outbox_events()}
    assert list(pending) == ["mirror_prediction_primary"]
    assert pending["mirror_prediction_primary"].startswith("open_positions_failed:")
    w.close()


def test_later_refusal_in_same_pass_blocks_decision(ledger_env, monkeypatch):
    from datetime import datetime, timezone

    from internal.council import daily_pick_engine as dpe

    db, preds_path = ledger_env
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    picks = Path(preds_path).parent / "daily_picks.json"

    def boom(*_a, **_k):
        raise RuntimeError("portfolio down")

    monkeypatch.setattr("internal.judges.portfolios.open_positions_for_prediction", boom)
    w = _writer(db)
    _commit_long_for_netuid_7(w, day, _day_row(day))
    with monkeypatch.context() as m:
        m.setattr(dpe, "_save", lambda *a, **k: False)
        drain_outbox_events(w, today_utc=day, predictions_path=preds_path)
    pending = {r["kind"]: r["last_error"] for r in w.list_pending_outbox_events()}
    assert pending["mirror_prediction_primary"].startswith("open_positions_failed:")
    assert "mirror_decision" in pending
    Path(preds_path).write_text('{"predictions": "corrupt"}')
    drain_outbox_events(w, today_utc=day, predictions_path=preds_path)
    assert json.loads(picks.read_text()) == []
    assert {r["kind"] for r in w.list_pending_outbox_events()} == {
        "mirror_prediction_primary",
        "mirror_decision",
    }
    w.close()


def test_past_date_primary_is_mirrored_without_opening_positions(ledger_env, monkeypatch):
    from datetime import datetime, timedelta, timezone

    db, preds_path = ledger_env
    now = datetime.now(timezone.utc)
    today = now.strftime("%Y-%m-%d")
    yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    opened: list = []
    monkeypatch.setattr(
        "internal.judges.portfolios.open_positions_for_prediction",
        lambda *a, **k: opened.append(a),
    )
    w = _writer(db)
    _commit_long_for_netuid_7(w, yesterday, _day_row(yesterday))
    drain_outbox_events(w, today_utc=today, predictions_path=preds_path)
    assert opened == []
    assert [p["id"] for p in json.loads(Path(preds_path).read_text())["predictions"]] == ["ledger-id"]
    done_at, reason = _outbox_rows(db)["mirror_prediction_primary"]
    assert done_at is not None
    assert reason == "done:past_date_positions_skipped"
    w.close()
