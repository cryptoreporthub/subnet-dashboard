"""#1603 Gemini fixes: pick history integrity, server hour-path repair, positions_incomplete (items 7-8)."""

from __future__ import annotations

import json

import pytest

from internal.council import pick_history, pick_scheduler
from internal.learning import predictions_store, prediction_loop
from internal.learning.prediction_loop import PickRecord, PickRecordKind


@pytest.fixture
def history(tmp_path, monkeypatch):
    path = tmp_path / "pick_history.json"
    monkeypatch.setattr(pick_history, "PICK_HISTORY_PATH", str(path))
    return path


def _record(prediction_id, netuid=1):
    return pick_history.record_hour_pick(
        {"action": "long", "confidence": 0.6}, {"netuid": netuid, "name": f"SN{netuid}", "price": 2.0},
        prediction_id=prediction_id,
    )


def _finalize(prediction_id, netuid=1):
    return pick_history.finalize_from_prediction({
        "id": prediction_id, "horizon_type": "hour", "netuid": netuid, "correct": True,
        "outcome": "hit", "actual_pct": 1.0, "resolved_price": 2.1,
    })


def _store(path):
    return json.loads(path.read_text())


def test_stale_record_for_finalized_pick_does_not_resurrect_it(history):
    _record("c-1", netuid=1)
    assert _finalize("c-1", netuid=1)
    _record("c-2", netuid=2)

    stale = _record("c-1", netuid=1)

    store = _store(history)
    assert store["active"]["prediction_id"] == "c-2"
    assert [row["prediction_id"] for row in store["history"]] == ["c-1"]
    assert store["history"][0]["finalized"] is True
    assert stale is not None and stale["prediction_id"] == "c-1"
    assert pick_history.has_prediction("c-1")


def test_prediction_id_zero_does_not_finalize_other_active_pick(history):
    _record("999", netuid=5)

    stolen = pick_history.finalize_from_prediction({
        "id": 0, "horizon_type": "hour", "netuid": 5, "correct": True, "outcome": "hit",
    })

    assert stolen is None
    store = _store(history)
    assert store["active"]["prediction_id"] == "999"
    assert store["active"]["finalized"] is False
    assert store["history"] == []


def _hour_pick():
    subnet = {"netuid": 7, "name": "Seven", "price": 12.0}
    return {"netuid": 7, "name": "Seven", "action": "LONG", "direction": "up", "confidence": 0.6,
            "subnet": subnet}, subnet


def test_server_hour_path_repairs_history_once_after_failed_write(tmp_path, monkeypatch, history):
    import server

    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    ledger = tmp_path / "predictions.json"
    monkeypatch.setattr(predictions_store, "PREDICTIONS_PATH", str(ledger))
    pick, subnet = _hour_pick()
    real_write = pick_history.record_hour_pick
    calls = []

    def flaky(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise TimeoutError("lock busy")
        return real_write(*args, **kwargs)

    monkeypatch.setattr(pick_history, "record_hour_pick", flaky)

    server._record_pick_in_learning_loop(pick, [subnet], {}, "hour")
    assert not history.exists() or _store(history)["active"] is None

    server._record_pick_in_learning_loop(pick, [subnet], {}, "hour")
    server._record_pick_in_learning_loop(pick, [subnet], {}, "hour")

    pred = next(r for r in json.loads(ledger.read_text())["predictions"] if r.get("netuid") == 7)
    store = _store(history)
    assert store["active"]["prediction_id"] == pred["id"]
    assert store["history"] == []
    assert len(calls) == 2


def _positions_incomplete(monkeypatch, history):
    history.write_text(json.dumps({"active": None, "history": []}))
    monkeypatch.setattr(
        prediction_loop, "record_pick",
        lambda *a, **k: PickRecord(PickRecordKind.INDETERMINATE, {"id": "hour-9"}, "positions_incomplete"),
    )


def test_positions_incomplete_with_history_is_a_warning_outcome(monkeypatch, history):
    _positions_incomplete(monkeypatch, history)

    outcome = pick_scheduler._record_hour_pick(
        {"action": "long", "subnet": {"netuid": 7, "price": 12}}, [{"netuid": 7, "price": 12}], {}
    )

    assert outcome == "committed_positions_pending"
    assert pick_history.has_prediction("hour-9")


def test_positions_incomplete_tick_stays_ok_without_liveness_failure(
    monkeypatch, history, liveness_real_soul_map
):
    _positions_incomplete(monkeypatch, history)
    pick_scheduler.stop_pick_schedulers()
    pick_scheduler._STOPPING.clear()  # tests reset with stop, then run as a restart would
    pick = {"action": "long", "subnet": {"netuid": 7, "price": 12}, "final_confidence": 0.5}
    monkeypatch.setattr("internal.council.hourly_pick.select_hourly_pick", lambda subnets, ctx, **_kw: pick)
    monkeypatch.setattr(pick_scheduler, "_load_subnets_with_source", lambda: ([{"netuid": 7, "price": 12}], "taomarketcap"))
    monkeypatch.setattr(pick_scheduler, "_market_context", lambda _s: {})
    monkeypatch.setattr(pick_scheduler, "_record_ab_benchmark", lambda *_a, **_k: None)
    monkeypatch.setattr(pick_scheduler, "_reconcile_judge_positions_for_tick", lambda _r: None)
    monkeypatch.setattr(pick_scheduler, "schedule_in_seconds", lambda *_a, **_k: None)

    sched = pick_scheduler.HourPickScheduler(refresh_minutes=180)
    result = sched.run_once()

    assert result["ok"] is True, result
    assert result["error"] is None
    snap = sched.liveness.snapshot()
    assert snap["status"] == "ok"
    assert snap.get("last_error") in (None, "")


def test_missing_history_for_positions_incomplete_stays_indeterminate(monkeypatch, history):
    _positions_incomplete(monkeypatch, history)
    monkeypatch.setattr(pick_history, "record_hour_pick", lambda *a, **k: None)

    outcome = pick_scheduler._record_hour_pick(
        {"action": "long", "subnet": {"netuid": 7, "price": 12}}, [{"netuid": 7, "price": 12}], {}
    )

    assert outcome == "indeterminate"
