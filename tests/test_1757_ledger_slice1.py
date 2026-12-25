"""#1757 ledger fix, slice 1: flag-on heal guard, epoch reset downgrade, retired retracted rows."""

from __future__ import annotations

import copy
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import internal.owner_guard as og
from internal.council import resolver
from internal.council.capture import build_capture_telemetry
from internal.council.deduplication import mark_duplicates_in_resolved
from internal.council_ledger.outbox import drain_outbox_events, reset_outbox_drain_state_for_tests
from internal.council_ledger.store import CouncilLedgerWriter
from internal.judges import portfolios
from internal.learning import mindmap_aggregator, predictions_store, routes
from internal.learning.ledger_heal import archive_predictions_epoch, heal_daily_pick_ledger
from internal.learning.prediction_loop import reconcile_judge_positions
from tests.council_ledger_test_isolation import isolate_ledger_data_paths

JUDGES = ("oracle", "echo", "pulse")
RESET_ID = "11111111-1111-4111-8111-111111111111"


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("OWNER_GUARD_SKIP", "1")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("COUNCIL_LEDGER_ENABLED", "on")
    paths = isolate_ledger_data_paths(tmp_path, monkeypatch)
    monkeypatch.setattr(resolver, "PREDICTIONS_PATH", paths["predictions"])
    paths["db"] = str(tmp_path / "council.db")
    paths["archive"] = str(tmp_path / "archive")
    og.reset_owner_guard_for_tests()
    ok, _ = og.try_acquire_write_owner_lock()
    assert ok
    reset_outbox_drain_state_for_tests()
    yield paths
    og.reset_owner_guard_for_tests()


def _read(path: str):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _write(path: str, payload) -> None:
    Path(path).write_text(json.dumps(payload), encoding="utf-8")


def _long_record() -> dict:
    pick = {
        "action": "long",
        "final_confidence": 0.485,
        "subnet": {"netuid": 15, "name": "SN15", "price": 1.23},
        "prediction": {"predicted_pct": 2.5, "horizon_hours": 4, "reference_price": 1.23},
    }
    return {"date": _today(), "action": "LONG", "pick": pick}


def _rows(paths) -> list:
    data = _read(paths["predictions"])
    return data["predictions"] + data["resolved"]


def _reset(paths) -> dict:
    out = archive_predictions_epoch(
        reset_request_id=RESET_ID,
        predictions_path=paths["predictions"],
        archive_dir=paths["archive"],
    )
    assert out["ok"], out
    return out


def _corrupt_db(paths) -> None:
    Path(paths["db"]).write_bytes(b"not a sqlite database " * 64)


def test_read_error_heal_writes_nothing(env):
    _corrupt_db(env)
    _write(env["picks"], [_long_record()])

    out = heal_daily_pick_ledger()

    assert _rows(env) == []
    assert (out["ok"], out["healed"], out["reason"]) == (False, False, "ledger_read_failed")


def test_read_error_epoch_reset_keeps_long(env):
    _corrupt_db(env)
    _write(env["picks"], [_long_record()])

    _reset(env)

    assert _read(env["picks"]) == [_long_record()]
    assert _rows(env) == []


@pytest.mark.parametrize("has_db", [True, False], ids=["no_terminal", "no_db"])
def test_long_without_terminal_or_row_writes_nothing_and_reset_holds(env, has_db):
    if has_db:
        CouncilLedgerWriter(env["db"]).close()
    _write(env["picks"], [_long_record()])

    for dry_run in (False, True):
        out = heal_daily_pick_ledger(dry_run=dry_run)
        assert _rows(env) == []
        assert (out["healed"], out["reason"]) == (False, "ledger_owned_no_terminal")
        assert "would_record" not in out
    assert all(not portfolios.observe_portfolios()["data"][j]["open_positions"] for j in JUDGES)

    _reset(env)

    assert _read(env["picks"])[0]["action"] == "HOLD"
    assert _rows(env) == []


def test_no_db_gradeable_row_epoch_reset_keeps_long(env):
    row = _council_row(id="p-d", netuid=15)
    _write(env["predictions"], {"predictions": [row], "resolved": [], "stats": {}})
    _write(env["picks"], [_long_record()])

    _reset(env)

    assert _read(env["picks"]) == [_long_record()]


@pytest.mark.parametrize("action", ["HOLD", "NONE", ""])
def test_epoch_reset_leaves_non_long_record_alone(env, action):
    record = {"date": _today(), "action": action, "pick": None, "reason": "keep me"}
    _write(env["picks"], [record])

    _reset(env)

    assert _read(env["picks"]) == [record]


def _retract(env, pred_id: str) -> dict:
    writer = CouncilLedgerWriter(env["db"])
    try:
        writer._insert_outbox_event(
            pick_date_utc=_today(),
            kind="mirror_retraction_stamp",
            payload={"prediction_id": pred_id, "pick_date_utc": _today(), "netuid": 7},
        )
        return drain_outbox_events(writer, today_utc=_today(), predictions_path=env["predictions"])
    finally:
        writer.close()


def _council_row(**extra) -> dict:
    now = datetime.now(timezone.utc)
    return {
        "id": "p-r",
        "netuid": 7,
        "name": "SN7",
        "pick_source": "council",
        "horizon_type": "day",
        "horizon_hours": 24,
        "direction": "up",
        "predicted_pct": 2.0,
        "reference_price": 1.0,
        "pick_date": _today(),
        "created_at": now.isoformat(),
        "resolve_at": (now + timedelta(hours=24)).isoformat(),
        "status": "pending",
        "judge_scores_at_creation": {j: {"score": 0.9} for j in JUDGES},
        **extra,
    }


def test_retraction_before_reconcile_opens_leaves_no_positions(env, monkeypatch):
    _write(env["predictions"], {"predictions": [_council_row()], "resolved": [], "stats": {}})
    real_open = portfolios.open_positions_for_prediction
    drains = []

    def retract_then_open(prediction, scores):
        # Record only: reconcile swallows exceptions from this call.
        drains.append(_retract(env, "p-r"))
        real_open(prediction, scores)

    monkeypatch.setattr(portfolios, "open_positions_for_prediction", retract_then_open)

    reconcile_judge_positions(predictions_path=env["predictions"])

    assert [d["pending"] for d in drains] == [0]
    book = portfolios.observe_portfolios()["data"]
    assert [book.get(j, {}).get("open_positions", []) for j in JUDGES] == [[], [], []]


def test_retraction_then_epoch_reset_before_locked_open_leaves_no_positions(env, monkeypatch):
    graded = _council_row(id="p-g", netuid=8, status="resolved", outcome="hit", correct=True, actual_pct=3.0)
    _write(env["predictions"], {"predictions": [_council_row()], "resolved": [graded], "stats": {}})
    real_open_locked = portfolios._open_positions_for_prediction_locked
    drains, resets = [], []

    def retract_reset_then_open(prediction, scores):
        # Record only: reconcile swallows exceptions from this call.
        drains.append(_retract(env, "p-r"))
        resets.append(archive_predictions_epoch(
            reset_request_id=RESET_ID,
            predictions_path=env["predictions"],
            archive_dir=env["archive"],
            re_heal_daily=False,
        ))
        real_open_locked(prediction, scores)

    monkeypatch.setattr(portfolios, "_open_positions_for_prediction_locked", retract_reset_then_open)

    reconciled = reconcile_judge_positions(predictions_path=env["predictions"])

    assert [d["pending"] for d in drains] == [0]
    assert [r["ok"] for r in resets] == [True]
    assert "p-g" not in [r["id"] for r in _rows(env)]
    assert reconciled == 1
    book = portfolios.observe_portfolios()["data"]
    assert [book.get(j, {}).get("open_positions", []) for j in JUDGES] == [[], [], []]


def test_retracted_hit_is_not_closed_or_graded_after_failed_close(env, monkeypatch):
    row = _council_row(
        status="resolved", outcome="hit", correct=True, actual_pct=3.0, resolved_price=1.03
    )
    for judge in JUDGES:
        assert portfolios.open_position(judge, row) is not None
    _write(env["predictions"], {"predictions": [], "resolved": [row], "stats": {}})

    def fail_close(*_args, **_kwargs):
        raise RuntimeError("forced close failure")

    with monkeypatch.context() as patch:
        patch.setattr(portfolios, "close_position", fail_close)
        assert _retract(env, "p-r")["pending"] == 1

    reconcile_judge_positions(predictions_path=env["predictions"])

    book = portfolios.observe_portfolios()["data"]
    closes = [p.get("outcome") for j in JUDGES for p in book[j]["closed_positions"]]
    assert "hit" not in closes and "miss" not in closes
    assert resolver.resolve_due_predictions(subnets=[])["stats"]["shadow_graded"] == 0


def test_retired_pending_row_survives_resolver_pass(env):
    past = datetime.now(timezone.utc) - timedelta(days=5)
    row = _council_row(
        created_at=past.isoformat(),
        resolve_at=(past + timedelta(hours=24)).isoformat(),
        learning_effects={"pending": ["finalize"]},
    )
    _write(env["predictions"], {"predictions": [row], "resolved": [], "stats": {}})

    assert _retract(env, "p-r")["pending"] == 0
    before = _rows(env)
    resolver.resolve_due_predictions(subnets=[])

    assert _rows(env) == before
    data = _read(env["predictions"])
    assert data["predictions"] == []
    (retired,) = data["resolved"]
    assert retired["shadow"] is True
    assert retired["shadow_reason"] == "retracted"
    assert (retired["status"], retired["outcome"]) == ("retracted", "retracted")
    assert (retired["correct"], retired["actual_pct"], retired["resolved_price"]) == (None, None, None)
    assert "learning_effects" not in retired

    assert _retract(env, "p-r")["pending"] == 0
    assert _rows(env) == before


def test_calibration_dedupe_ignores_retracted_row():
    base = {"netuid": 7, "horizon_type": "day", "pick_date": "2026-12-19", "shadow": True}
    retracted = {**base, "id": "a", "shadow_reason": "retracted", "status": "retracted", "outcome": "retracted"}
    hold = {**base, "id": "b", "shadow_reason": "hold_near_call", "status": "resolved", "outcome": "hit", "correct": True}

    assert mark_duplicates_in_resolved([retracted, hold]) == [retracted, hold]


def test_capture_telemetry_ignores_retracted_rows():
    hit = {"id": "ok", "netuid": 7, "band": "hit", "correct": True}
    retired = {"netuid": 7, "shadow": True, "shadow_reason": "retracted", "correct": None}
    rows = [hit, {**retired, "id": "old-band", "band": "hit"}, {**retired, "id": "no-band"}]

    out = build_capture_telemetry(rows, limit=2)

    assert (out["outcomes"]["hit"], out["outcomes"]["miss"]) == (1, 0)
    assert [r["id"] for r in out["rows"]] == ["ok"]


def test_stale_merge_does_not_restore_retired_row(env):
    _write(env["predictions"], {"predictions": [_council_row()], "resolved": [], "stats": {}})
    before = predictions_store.load_predictions(path=env["predictions"])
    after = copy.deepcopy(before)
    graded = after["predictions"].pop()
    graded.update(status="resolved", outcome="hit", correct=True, actual_pct=3.0, resolved_price=1.03)
    after["resolved"].append(graded)
    assert _retract(env, "p-r")["pending"] == 0

    result = predictions_store.merge_ledger_changes(
        before, after, path=env["predictions"], caller="resolver", trigger="test"
    )

    assert result.outcome is predictions_store.PersistOutcome.REFUSED
    (row,) = _rows(env)
    assert (row["shadow_reason"], row["outcome"]) == ("retracted", "retracted")


def _graded_then_retracted(count: int) -> list:
    graded = _council_row(id="p-g", netuid=8, status="resolved", outcome="hit", correct=True, actual_pct=3.0)
    retracted = [
        _council_row(id=f"p-x{i}", netuid=100 + i, status="retracted", outcome="retracted", shadow_reason="retracted")
        for i in range(count)
    ]
    return [graded, *retracted]


def test_recent_resolutions_skip_retracted_rows(env, monkeypatch):
    monkeypatch.setitem(routes._learning_snapshot_cache, "data", None)
    _write(env["predictions"], {"predictions": [], "resolved": _graded_then_retracted(10), "stats": {}})

    recent = routes._compute_learning_metrics()["recent_resolutions"]

    assert [r["actual_pct"] for r in recent] == [3.0]


def test_mindmap_trail_and_status_skip_retracted_rows(env):
    _write(env["predictions"], {"predictions": [], "resolved": _graded_then_retracted(30), "stats": {}})
    trail = mindmap_aggregator.collect_trail_events(limit=1000)
    ids = [e["evidence"]["prediction_id"] for e in trail if e.get("event_type") == "prediction_resolved"
           and str(e["evidence"].get("prediction_id", "")).startswith("p-")]
    assert ids == ["p-g"]

    statuses = []
    for rows in (_graded_then_retracted(1)[1:], _graded_then_retracted(1)):
        _write(env["predictions"], {"predictions": [], "resolved": rows, "stats": {}})
        mindmap_aggregator.reset_mindmap_state_cache()
        statuses.append(mindmap_aggregator.build_mindmap_state()["runtime_status"]["council_trail"])
    mindmap_aggregator.reset_mindmap_state_cache()
    assert statuses == ["blocked", "evidence_building"]
