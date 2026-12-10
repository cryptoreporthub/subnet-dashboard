"""Worker stamper, linking, ownership, and feedback-path regression (#1652 PR 1)."""

from __future__ import annotations

import json
import logging
import os
import time

import pytest

import internal.council.scenario_memory as scenario_memory
import internal.learning.predictions_store as predictions_store
import internal.learning.scenario_outcomes as scenario_outcomes
from datastore.learning_engine import LearningEngine


def _setup_paths(monkeypatch, tmp_path):
    scen = tmp_path / "scenario_memory.json"
    pred = tmp_path / "predictions.json"
    monkeypatch.setattr(scenario_memory, "SCENARIO_MEMORY_PATH", str(scen))
    monkeypatch.setattr(predictions_store, "PREDICTIONS_PATH", str(pred))
    scen.write_text(json.dumps({"scenarios": [], "regimes": {}, "meta": {}}))
    pred.write_text(
        json.dumps(
            {
                "predictions": [],
                "resolved": [],
                "stats": {"total": 0, "correct": 0, "wrong": 0, "pending": 0},
            }
        )
    )
    return scen, pred


def _row(scen, scenario_id):
    for item in json.loads(scen.read_text())["scenarios"]:
        if item["id"] == scenario_id:
            return item
    raise AssertionError(scenario_id)


def test_two_open_predictions_get_distinct_rows(monkeypatch, tmp_path):
    scen, _ = _setup_paths(monkeypatch, tmp_path)
    a = scenario_memory.add_scenario(
        "Targon", {"netuid": 4}, outcome=None, regime="bull", prediction_id="pA"
    )
    b = scenario_memory.add_scenario(
        "Targon", {"netuid": 4}, outcome=None, regime="bull", prediction_id="pB"
    )
    assert a["id"] != b["id"]
    rows = json.loads(scen.read_text())["scenarios"]
    assert len(rows) == 2
    assert _row(scen, a["id"]).get("outcome") is None
    assert (_row(scen, a["id"]).get("metadata") or {}).get("prediction_id") == "pA"
    assert _row(scen, b["id"]).get("outcome") is None
    assert (_row(scen, b["id"]).get("metadata") or {}).get("prediction_id") == "pB"


def test_heuristic_does_not_steal_pid_bearing_pending(monkeypatch, tmp_path):
    """Name+netuid must not grade a row already bound to another prediction_id."""
    scen, _ = _setup_paths(monkeypatch, tmp_path)
    lone = scenario_memory.add_scenario(
        "Targon", {"netuid": 4}, outcome=None, regime="bull"
    )
    claimed = scenario_memory.add_scenario(
        "Targon", {"netuid": 4}, outcome=None, regime="bull", prediction_id="pB"
    )
    predictions_store.save_predictions(
        {
            "predictions": [],
            "resolved": [
                {
                    "id": "pA",
                    "name": "Targon",
                    "netuid": 4,
                    "correct": True,
                    "status": "resolved",
                }
            ],
            "stats": {"total": 1, "correct": 1, "wrong": 0, "pending": 0},
        }
    )
    pred = {"id": "pA", "name": "Targon", "netuid": 4, "correct": True}
    assert scenario_outcomes.stamp_kind(pred, claimed) is None
    assert scenario_outcomes.stamp_kind(pred, lone) == "heuristic"
    result = scenario_outcomes.backfill_scenario_outcomes_from_predictions()
    assert result["updated"] == 1
    assert _row(scen, lone["id"])["outcome"] == "correct"
    assert (_row(scen, lone["id"]).get("metadata") or {}).get("prediction_id") == "pA"
    assert _row(scen, claimed["id"]).get("outcome") is None
    assert (_row(scen, claimed["id"]).get("metadata") or {}).get("prediction_id") == "pB"


def test_heuristic_skips_newer_graded_name_twin(monkeypatch, tmp_path):
    """A newer graded same-name row must not starve an older pending twin."""
    scen, _ = _setup_paths(monkeypatch, tmp_path)
    older = scenario_memory.add_scenario(
        "X", {"netuid": 4}, outcome=None, regime="bull"
    )
    newer = scenario_memory.add_scenario(
        "X", {"netuid": 4}, outcome="wrong", regime="bull"
    )
    predictions_store.save_predictions(
        {
            "predictions": [],
            "resolved": [
                {
                    "id": "p-heur",
                    "name": "X",
                    "netuid": 4,
                    "correct": True,
                    "status": "resolved",
                }
            ],
            "stats": {"total": 1, "correct": 1, "wrong": 0, "pending": 0},
        }
    )
    result = scenario_outcomes.backfill_scenario_outcomes_from_predictions()
    assert result["updated"] == 1
    assert _row(scen, older["id"])["outcome"] == "correct"
    assert _row(scen, newer["id"])["outcome"] == "wrong"


def test_idless_outcomeless_name_regime_still_dedupes(monkeypatch, tmp_path):
    scen, _ = _setup_paths(monkeypatch, tmp_path)
    a = scenario_memory.add_scenario("Targon", {"price_change_24h": 5.0}, regime="bull")
    b = scenario_memory.add_scenario("Targon", {"price_change_24h": 5.0}, regime="bull")
    assert a["id"] == b["id"]
    assert len(json.loads(scen.read_text())["scenarios"]) == 1
    assert _row(scen, a["id"]).get("outcome") is None
    assert (_row(scen, a["id"]).get("metadata") or {}).get("prediction_id") is None


def test_feedback_graded_row_does_not_reuse_pending_same_name(monkeypatch, tmp_path):
    """Regression guard, not a live feedback bug. Drop only if another writer left pending feedback_subnet_N."""
    scen, _ = _setup_paths(monkeypatch, tmp_path)
    pending = scenario_memory.add_scenario(
        "feedback_subnet_7", {"subnet_id": 7}, outcome=None, regime="neutral"
    )
    engine = LearningEngine()
    engine.record_feedback(7, "quant", {"correct_prediction": True})
    rows = json.loads(scen.read_text())["scenarios"]
    assert len(rows) == 2
    left = _row(scen, pending["id"])
    assert left.get("outcome") is None
    assert (left.get("metadata") or {}).get("prediction_id") is None
    graded = [r for r in rows if r["id"] != pending["id"]][0]
    assert graded["outcome"] == "correct"
    assert (graded.get("metadata") or {}).get("prediction_id") is None


def test_heuristic_stamp_skips_already_graded_row(monkeypatch, tmp_path):
    scen, _ = _setup_paths(monkeypatch, tmp_path)
    row = scenario_memory.add_scenario("Shared", {"netuid": 7}, outcome=None, regime="bull")
    scenario_memory.update_outcome(
        row["id"], "wrong", {"prediction_id": "p2", "match": "exact"}
    )
    before = scen.read_bytes()
    mtime = os.stat(scen).st_mtime_ns
    updated = scenario_memory.apply_stamps(
        [(row["id"], "correct", {"prediction_id": "p1", "backfilled": True}, "heuristic")]
    )
    assert updated == 0
    assert scen.read_bytes() == before
    assert os.stat(scen).st_mtime_ns == mtime
    stored = _row(scen, row["id"])
    assert stored["outcome"] == "wrong"
    assert (stored.get("metadata") or {}).get("prediction_id") == "p2"
    assert (stored.get("metadata") or {}).get("backfilled") is not True


def test_mixed_batch_exact_and_heuristic_on_different_rows(monkeypatch, tmp_path):
    scen, _ = _setup_paths(monkeypatch, tmp_path)
    exact_row = scenario_memory.add_scenario(
        "A", {"netuid": 1}, outcome=None, regime="bull", prediction_id="pExact"
    )
    heur_row = scenario_memory.add_scenario(
        "B", {"netuid": 2}, outcome=None, regime="bear"
    )
    updated = scenario_memory.apply_stamps(
        [
            (heur_row["id"], "wrong", {"prediction_id": "pH", "backfilled": True}, "heuristic"),
            (exact_row["id"], "correct", {"prediction_id": "pExact"}, "exact"),
        ]
    )
    assert updated == 2
    assert _row(scen, exact_row["id"])["outcome"] == "correct"
    assert (_row(scen, exact_row["id"]).get("metadata") or {}).get("prediction_id") == "pExact"
    assert _row(scen, heur_row["id"])["outcome"] == "wrong"
    assert (_row(scen, heur_row["id"]).get("metadata") or {}).get("prediction_id") == "pH"


def test_exact_then_heuristic_keeps_p2(monkeypatch, tmp_path):
    scen, _ = _setup_paths(monkeypatch, tmp_path)
    row = scenario_memory.add_scenario("Shared", {"netuid": 7}, outcome=None, regime="bull")
    scenario_memory.apply_stamps(
        [(row["id"], "wrong", {"prediction_id": "P2"}, "exact")]
    )
    scenario_memory.apply_stamps(
        [(row["id"], "correct", {"prediction_id": "P1", "backfilled": True}, "heuristic")]
    )
    stored = _row(scen, row["id"])
    assert stored["outcome"] == "wrong"
    assert (stored.get("metadata") or {}).get("prediction_id") == "P2"


def test_heuristic_then_exact_first_grade_wins(monkeypatch, tmp_path):
    """First-grade-wins via apply_stamps (no lock contention): once P1 stamps, P2 is refused."""
    scen, _ = _setup_paths(monkeypatch, tmp_path)
    row = scenario_memory.add_scenario("Shared", {"netuid": 7}, outcome=None, regime="bull")
    scenario_memory.apply_stamps(
        [(row["id"], "correct", {"prediction_id": "P1", "backfilled": True}, "heuristic")]
    )
    scenario_memory.apply_stamps(
        [(row["id"], "wrong", {"prediction_id": "P2"}, "exact")]
    )
    stored = _row(scen, row["id"])
    assert stored["outcome"] == "correct"
    assert (stored.get("metadata") or {}).get("prediction_id") == "P1"


def test_same_prediction_id_regrade_still_overwrites(monkeypatch, tmp_path):
    scen, _ = _setup_paths(monkeypatch, tmp_path)
    pending = scenario_memory.add_scenario(
        "Rec", {"netuid": 3}, outcome=None, regime="bull", prediction_id="same"
    )
    first = scenario_memory.record_outcome(
        "Rec", "wrong", features={"netuid": 3}, regime="bull",
        metadata={"prediction_id": "same"},
    )
    second = scenario_memory.record_outcome(
        "Rec", "correct", features={"netuid": 3}, regime="bull",
        metadata={"prediction_id": "same"},
    )
    assert first["id"] == pending["id"] == second["id"]
    stored = _row(scen, pending["id"])
    assert stored["outcome"] == "correct"
    assert (stored.get("metadata") or {}).get("prediction_id") == "same"


def test_record_outcome_fill_only_interleave_keeps_b_and_mints_a(monkeypatch, tmp_path):
    import threading

    scen, _ = _setup_paths(monkeypatch, tmp_path)
    row = scenario_memory.add_scenario("Shared", {"netuid": 7}, outcome=None, regime="bull")
    real_load = scenario_memory._load
    b_in_lock = threading.Event()
    a_started = threading.Event()
    loads = {"n": 0}
    result_a = {}
    errors = []

    def hooked(path=None):
        data = real_load(path)
        loads["n"] += 1
        if loads["n"] == 1:
            b_in_lock.set()
            a_started.wait(timeout=2.0)
            time.sleep(0.05)
        return data

    def run_a():
        try:
            assert b_in_lock.wait(timeout=2.0)
            a_started.set()
            result_a["row"] = scenario_memory.record_outcome(
                "Shared",
                "correct",
                features={"netuid": 7},
                regime="bull",
                metadata={"prediction_id": "A"},
            )
        except BaseException as exc:
            errors.append(exc)

    monkeypatch.setattr(scenario_memory, "_load", hooked)
    thread_a = threading.Thread(target=run_a, daemon=True)
    thread_a.start()
    scenario_memory.update_outcome(
        row["id"], "wrong", {"prediction_id": "B", "match": "exact"}
    )
    thread_a.join(timeout=3.0)
    monkeypatch.setattr(scenario_memory, "_load", real_load)
    assert errors == []
    assert not thread_a.is_alive()
    created = result_a["row"]
    b = _row(scen, row["id"])
    assert b["outcome"] == "wrong"
    assert (b.get("metadata") or {}).get("prediction_id") == "B"
    assert created["id"] != row["id"]
    a = _row(scen, created["id"])
    assert a["outcome"] == "correct"
    assert (a.get("metadata") or {}).get("prediction_id") == "A"


def test_record_outcome_interleave_with_older_pending_same_name(monkeypatch, tmp_path):
    import threading

    scen, _ = _setup_paths(monkeypatch, tmp_path)
    older = scenario_memory.add_scenario("Shared", {"netuid": 1}, outcome=None, regime="bull")
    latest = scenario_memory.add_scenario(
        "Shared", {"netuid": 7}, outcome=None, regime="bull", prediction_id="B"
    )
    real_load = scenario_memory._load
    loads = {"n": 0}
    errors = []

    def run_b():
        try:
            scenario_memory.update_outcome(
                latest["id"], "wrong", {"prediction_id": "B", "match": "exact"}
            )
        except BaseException as exc:
            errors.append(exc)

    writer = threading.Thread(target=run_b, daemon=True)

    def hooked(path=None):
        data = real_load(path)
        loads["n"] += 1
        if loads["n"] == 1:
            writer.start()
            writer.join(timeout=0.05)
        return data

    monkeypatch.setattr(scenario_memory, "_load", hooked)
    created = scenario_memory.record_outcome(
        "Shared",
        "correct",
        features={"netuid": 7},
        regime="bull",
        metadata={"prediction_id": "A"},
    )
    writer.join(timeout=3.0)
    monkeypatch.setattr(scenario_memory, "_load", real_load)
    assert errors == []
    assert not writer.is_alive()
    assert _row(scen, older["id"]).get("outcome") is None
    assert (_row(scen, older["id"]).get("metadata") or {}).get("prediction_id") is None
    assert _row(scen, latest["id"])["outcome"] == "wrong"
    assert (_row(scen, latest["id"]).get("metadata") or {}).get("prediction_id") == "B"
    assert created["id"] not in {older["id"], latest["id"]}
    assert _row(scen, created["id"])["outcome"] == "correct"
    assert (_row(scen, created["id"]).get("metadata") or {}).get("prediction_id") == "A"


def test_idless_record_outcome_fill_only_then_new_row_on_skip(monkeypatch, tmp_path):
    scen, _ = _setup_paths(monkeypatch, tmp_path)
    pending = scenario_memory.add_scenario("Solo", {"netuid": 2}, outcome=None, regime="bull")
    filled = scenario_memory.record_outcome(
        "Solo", "correct", features={"netuid": 2}, regime="bull"
    )
    assert filled["id"] == pending["id"]
    assert _row(scen, pending["id"])["outcome"] == "correct"
    assert (_row(scen, pending["id"]).get("metadata") or {}).get("prediction_id") is None
    second = scenario_memory.record_outcome(
        "Solo", "wrong", features={"netuid": 2}, regime="bull"
    )
    assert second["id"] != pending["id"]
    assert _row(scen, pending["id"])["outcome"] == "correct"
    assert _row(scen, second["id"])["outcome"] == "wrong"


def test_empty_stamps_do_not_take_the_flock(monkeypatch, tmp_path):
    scen, pred = _setup_paths(monkeypatch, tmp_path)
    pending = scenario_memory.add_scenario("C", {"netuid": 3}, outcome=None, regime="neutral")
    predictions_store.save_predictions(
        {
            "predictions": [],
            "resolved": [
                {
                    "id": "p3",
                    "name": "C",
                    "netuid": 99,
                    "correct": True,
                    "status": "resolved",
                }
            ],
            "stats": {"total": 1, "correct": 1, "wrong": 0, "pending": 0},
        }
    )
    before = scen.read_bytes()
    mtime = os.stat(scen).st_mtime_ns
    last_updated = json.loads(before)["meta"].get("last_updated")
    flocks = []
    real_apply = scenario_memory.apply_stamps

    def wrapped(stamps):
        flocks.append(list(stamps))
        return real_apply(stamps)

    monkeypatch.setattr(scenario_memory, "apply_stamps", wrapped)
    result = scenario_outcomes.backfill_scenario_outcomes_from_predictions()
    assert result["updated"] == 0
    assert flocks == []
    assert scen.read_bytes() == before
    assert os.stat(scen).st_mtime_ns == mtime
    assert not os.path.exists(str(scen) + ".tmp")
    assert json.loads(scen.read_text())["meta"].get("last_updated") == last_updated
    assert _row(scen, pending["id"]).get("outcome") is None
    assert pred.exists()


def test_foreign_scenario_id_does_not_hide_name_twin(monkeypatch, tmp_path):
    """A prediction aimed at another row must not heuristic-link a name twin."""
    scen, _ = _setup_paths(monkeypatch, tmp_path)
    aimed = scenario_memory.add_scenario(
        "A", {"netuid": 1}, outcome=None, regime="bull", prediction_id="p-aimed"
    )
    twin = scenario_memory.add_scenario(
        "A", {"netuid": 1}, outcome=None, regime="bull", prediction_id="p-twin"
    )
    predictions_store.save_predictions(
        {
            "predictions": [],
            "resolved": [
                {
                    "id": "p-aimed",
                    "name": "A",
                    "netuid": 1,
                    "scenario_id": aimed["id"],
                    "correct": True,
                    "status": "resolved",
                }
            ],
            "stats": {"total": 1, "correct": 1, "wrong": 0, "pending": 0},
        }
    )
    pred = {
        "id": "p-aimed",
        "name": "A",
        "netuid": 1,
        "scenario_id": aimed["id"],
        "correct": True,
    }
    assert scenario_outcomes.stamp_kind(pred, aimed) == "exact"
    assert scenario_outcomes.stamp_kind(pred, twin) is None
    result = scenario_outcomes.backfill_scenario_outcomes_from_predictions()
    assert _row(scen, aimed["id"])["outcome"] == "correct"
    assert _row(scen, twin["id"]).get("outcome") is None
    unresolvable = scenario_outcomes.list_unresolvable_scenarios()
    twin_ids = {row.get("scenario_id") for row in unresolvable}
    assert twin["id"] in twin_ids
    assert result["pending_after"] == 1


def test_tick_two_noop_skips_flock_even_when_held(monkeypatch, tmp_path):
    """Verify a no-op tick never invokes apply_stamps or contends on scenario_memory.lock."""
    import fcntl

    scen, _ = _setup_paths(monkeypatch, tmp_path)
    scenario_memory.add_scenario("Unrelated", {"netuid": 9}, outcome=None, regime="bear")
    row = scenario_memory.add_scenario("A", {"netuid": 1}, outcome=None, regime="bull")
    predictions_store.save_predictions(
        {
            "predictions": [],
            "resolved": [
                {
                    "id": "p1",
                    "name": "A",
                    "netuid": 1,
                    "scenario_id": row["id"],
                    "correct": True,
                    "status": "resolved",
                }
            ],
            "stats": {"total": 1, "correct": 1, "wrong": 0, "pending": 0},
        }
    )
    scenario_outcomes._backfill_tick()
    assert _row(scen, row["id"])["outcome"] == "correct"
    assert (_row(scen, row["id"]).get("metadata") or {}).get("prediction_id") == "p1"
    before = scen.read_bytes()
    mtime = os.stat(scen).st_mtime_ns
    flocks = []
    real_apply = scenario_memory.apply_stamps

    def wrapped(stamps):
        flocks.append(list(stamps))
        return real_apply(stamps)

    monkeypatch.setattr(scenario_memory, "apply_stamps", wrapped)
    lock_path = scenario_memory.SCENARIO_MEMORY_PATH + ".lock"
    with open(lock_path, "a+") as holder:
        fcntl.flock(holder.fileno(), fcntl.LOCK_EX)
        started = time.monotonic()
        scenario_outcomes._backfill_tick()
        elapsed = time.monotonic() - started
    assert flocks == []
    assert elapsed < 1.0
    assert scen.read_bytes() == before
    assert os.stat(scen).st_mtime_ns == mtime
    marker = scenario_outcomes.read_tick_marker()
    assert marker and marker.get("at")
    stats = scenario_outcomes.scenario_outcome_stats()
    assert stats.get("backfill_last_tick")
    assert stats.get("backfill_stale") is False


def test_tick_two_with_pending_stamp_contends_on_held_lock(monkeypatch, tmp_path):
    """When tick 2 has a stamp to apply and flock is held, apply_stamps contends until timeout and leaves disk unchanged; once released, the next tick stamps it."""
    import fcntl

    scen, _ = _setup_paths(monkeypatch, tmp_path)
    unrelated = scenario_memory.add_scenario("Unrelated", {"netuid": 9}, outcome=None, regime="bear")
    row = scenario_memory.add_scenario("A", {"netuid": 1}, outcome=None, regime="bull")
    predictions_store.save_predictions(
        {
            "predictions": [],
            "resolved": [
                {
                    "id": "p1",
                    "name": "A",
                    "netuid": 1,
                    "scenario_id": row["id"],
                    "correct": True,
                    "status": "resolved",
                }
            ],
            "stats": {"total": 1, "correct": 1, "wrong": 0, "pending": 0},
        }
    )
    scenario_outcomes._backfill_tick()
    assert _row(scen, row["id"])["outcome"] == "correct"

    predictions_store.save_predictions(
        {
            "predictions": [],
            "resolved": [
                {
                    "id": "p1",
                    "name": "A",
                    "netuid": 1,
                    "scenario_id": row["id"],
                    "correct": True,
                    "status": "resolved",
                },
                {
                    "id": "p2",
                    "name": "Unrelated",
                    "netuid": 9,
                    "scenario_id": unrelated["id"],
                    "correct": False,
                    "status": "resolved",
                },
            ],
            "stats": {"total": 2, "correct": 1, "wrong": 1, "pending": 0},
        }
    )

    before = scen.read_bytes()
    mtime = os.stat(scen).st_mtime_ns
    flocks = []
    real_apply = scenario_memory.apply_stamps

    def wrapped(stamps):
        flocks.append(list(stamps))
        return real_apply(stamps)

    monkeypatch.setattr(scenario_memory, "apply_stamps", wrapped)
    monkeypatch.setattr(scenario_memory, "_LOCK_TIMEOUT_SECONDS", 0.1)
    lock_path = scenario_memory.SCENARIO_MEMORY_PATH + ".lock"
    with open(lock_path, "a+") as holder:
        fcntl.flock(holder.fileno(), fcntl.LOCK_EX)
        started = time.monotonic()
        scenario_outcomes._backfill_tick()
        elapsed = time.monotonic() - started
    assert len(flocks) == 1
    assert elapsed >= 0.08
    assert _row(scen, unrelated["id"]).get("outcome") is None
    assert scen.read_bytes() == before
    assert os.stat(scen).st_mtime_ns == mtime

    scenario_outcomes._backfill_tick()
    assert _row(scen, unrelated["id"])["outcome"] == "wrong"
    assert (_row(scen, unrelated["id"]).get("metadata") or {}).get("prediction_id") == "p2"


def test_next_tick_stamps_new_idless_row_after_sid_already_graded(monkeypatch, tmp_path):
    """Consumed p1 must not restamp a later id-less twin."""
    scen, _ = _setup_paths(monkeypatch, tmp_path)
    r1 = scenario_memory.add_scenario(
        "A", {"netuid": 1}, outcome=None, regime="bull", prediction_id="p1"
    )
    predictions_store.save_predictions(
        {
            "predictions": [],
            "resolved": [
                {
                    "id": "p1",
                    "name": "A",
                    "netuid": 1,
                    "scenario_id": r1["id"],
                    "correct": True,
                    "status": "resolved",
                }
            ],
            "stats": {"total": 1, "correct": 1, "wrong": 0, "pending": 0},
        }
    )
    assert scenario_outcomes.backfill_scenario_outcomes_from_predictions()["updated"] == 1
    assert _row(scen, r1["id"])["outcome"] == "correct"
    r3 = scenario_memory.add_scenario("A", {"netuid": 1}, outcome=None, regime="bull")
    result = scenario_outcomes.backfill_scenario_outcomes_from_predictions()
    assert result["updated"] == 0
    assert _row(scen, r1["id"])["outcome"] == "correct"
    assert _row(scen, r3["id"]).get("outcome") is None
    lookup = scenario_memory._find_scenario_by_prediction_id(
        scenario_memory.list_scenarios(), "p1"
    )
    assert lookup and lookup["id"] == r1["id"]


def test_pid_bearing_twin_unresolvable_is_no_matching_prediction(monkeypatch, tmp_path):
    """C1: leftover pid-bearing name twin reports no_matching_prediction (neither prediction_already_graded nor name_only_refused)."""
    scen, _ = _setup_paths(monkeypatch, tmp_path)
    r1 = scenario_memory.add_scenario(
        "A", {"netuid": 1}, outcome=None, regime="bull", prediction_id="p1"
    )
    twin = scenario_memory.add_scenario(
        "A", {"netuid": 1}, outcome=None, regime="bull", prediction_id="p-twin"
    )
    predictions_store.save_predictions(
        {
            "predictions": [],
            "resolved": [
                {
                    "id": "p1",
                    "name": "A",
                    "netuid": 1,
                    "scenario_id": r1["id"],
                    "correct": True,
                    "status": "resolved",
                }
            ],
            "stats": {"total": 1, "correct": 1, "wrong": 0, "pending": 0},
        }
    )
    scenario_outcomes.backfill_scenario_outcomes_from_predictions()
    assert _row(scen, r1["id"])["outcome"] == "correct"
    assert _row(scen, twin["id"]).get("outcome") is None
    leftover = next(
        row
        for row in scenario_outcomes.list_unresolvable_scenarios()
        if row.get("scenario_id") == twin["id"]
    )
    assert leftover["reason"] == "no_matching_prediction"


def test_held_lock_timeout_leaves_unrelated_pending(monkeypatch, tmp_path):
    """D: flock wait raises TimeoutError; unrelated pending is unchanged."""
    import fcntl

    scen, _ = _setup_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(scenario_memory, "_LOCK_TIMEOUT_SECONDS", 0.05)
    unrelated = scenario_memory.add_scenario(
        "Unrelated", {"netuid": 9}, outcome=None, regime="bear"
    )
    target = scenario_memory.add_scenario("A", {"netuid": 1}, outcome=None, regime="bull")
    lock_path = scenario_memory.SCENARIO_MEMORY_PATH + ".lock"
    with open(lock_path, "a+") as holder:
        fcntl.flock(holder.fileno(), fcntl.LOCK_EX)
        with pytest.raises(TimeoutError):
            scenario_memory.apply_stamps(
                [(target["id"], "correct", {"prediction_id": "p1"}, "exact")]
            )
    assert _row(scen, unrelated["id"]).get("outcome") is None
    assert _row(scen, target["id"]).get("outcome") is None


def test_record_outcome_heuristic_skips_pid_bearing_pending(monkeypatch, tmp_path):
    """E: name+regime must not steal a row bound to another prediction_id."""
    scen, _ = _setup_paths(monkeypatch, tmp_path)
    claimed = scenario_memory.add_scenario(
        "A", {"netuid": 1}, outcome=None, regime="bull", prediction_id="pB"
    )
    created = scenario_memory.record_outcome(
        name="A",
        outcome="correct",
        features={"netuid": 1},
        regime="bull",
        metadata={"prediction_id": "pA"},
    )
    assert created["id"] != claimed["id"]
    assert _row(scen, claimed["id"]).get("outcome") is None
    assert (_row(scen, claimed["id"]).get("metadata") or {}).get("prediction_id") == "pB"
    assert created["outcome"] == "correct"
    assert (created.get("metadata") or {}).get("prediction_id") == "pA"


def test_add_scenario_does_not_collapse_onto_pid_bearing_pending(monkeypatch, tmp_path):
    """F: id-less add_scenario must not return a pid-bearing pending twin."""
    _setup_paths(monkeypatch, tmp_path)
    claimed = scenario_memory.add_scenario(
        "A", {"netuid": 1}, outcome=None, regime="bull", prediction_id="pB"
    )
    minted = scenario_memory.add_scenario(
        "A", {"netuid": 1}, outcome=None, regime="bull"
    )
    assert minted["id"] != claimed["id"]
    assert (minted.get("metadata") or {}).get("prediction_id") is None
    assert len(scenario_memory.get_memory_snapshot()["scenarios"]) == 2


def test_shared_scenario_id_does_not_overwrite_first_grade(monkeypatch, tmp_path):
    """I: second prediction sharing scenario_id must not replace the first outcome."""
    scen, _ = _setup_paths(monkeypatch, tmp_path)
    row = scenario_memory.add_scenario("A", {"netuid": 1}, outcome=None, regime="bull")
    predictions_store.save_predictions(
        {
            "predictions": [],
            "resolved": [
                {
                    "id": "p1",
                    "name": "A",
                    "netuid": 1,
                    "scenario_id": row["id"],
                    "correct": True,
                    "status": "resolved",
                },
                {
                    "id": "p2",
                    "name": "A",
                    "netuid": 1,
                    "scenario_id": row["id"],
                    "correct": False,
                    "status": "resolved",
                },
            ],
            "stats": {"total": 2, "correct": 1, "wrong": 1, "pending": 0},
        }
    )
    scenario_outcomes.backfill_scenario_outcomes_from_predictions()
    assert _row(scen, row["id"])["outcome"] == "correct"
    second = scenario_memory.record_outcome(
        name="A",
        outcome="wrong",
        features={"netuid": 1},
        regime="bull",
        scenario_id=row["id"],
        metadata={"prediction_id": "p2"},
    )
    assert _row(scen, row["id"])["outcome"] == "correct"
    assert second["id"] != row["id"] or second["outcome"] == "correct"


@pytest.mark.parametrize(
    "case",
    [
        "own_pid_pending",
        "own_pid_graded",
        "claimed_other",
        "graded_no_pid",
        "pending_pid_mismatch",
        "idless_pending",
        "missing_pid_on_stored",
    ],
)
def test_can_grade_table(case):
    a = {"id": "r1", "outcome": None, "metadata": {"prediction_id": "pA"}}
    b = {"id": "r2", "outcome": "correct", "metadata": {"prediction_id": "pA"}}
    c = {"id": "r3", "outcome": "correct", "metadata": {}}
    d = {"id": "r4", "outcome": None, "metadata": {}}
    e = {"id": "r5", "outcome": None, "metadata": {"prediction_id": "pB"}}
    if case == "own_pid_pending":
        assert scenario_memory.can_grade([a], a, "pA", record=False) is True
    elif case == "own_pid_graded":
        assert scenario_memory.can_grade([b], b, "pA", record=False) is True
    elif case == "claimed_other":
        assert scenario_memory.can_grade([b, d], d, "pA", record=False) is False
    elif case == "graded_no_pid":
        assert scenario_memory.can_grade([c], c, "p2", record=False) is False
    elif case == "pending_pid_mismatch":
        assert scenario_memory.can_grade([e], e, "pA", record=False) is False
    elif case == "idless_pending":
        assert scenario_memory.can_grade([d], d, "pA", record=False) is True
    elif case == "missing_pid_on_stored":
        assert scenario_memory.can_grade([a], a, None, record=False) is False


def test_record_outcome_foreign_sid_leaves_pending(monkeypatch, tmp_path, caplog):
    _setup_paths(monkeypatch, tmp_path)
    scenario_memory.reset_refused_grades()
    caplog.set_level(logging.WARNING)
    b = scenario_memory.add_scenario(
        "B", {"netuid": 1}, outcome=None, regime="bull", prediction_id="pB"
    )
    scenario_memory.record_outcome(
        name="B",
        outcome="correct",
        features={"netuid": 1},
        regime="bull",
        scenario_id=b["id"],
        metadata={"prediction_id": "pA"},
    )
    stored = next(s for s in scenario_memory.list_scenarios() if s["id"] == b["id"])
    assert stored.get("outcome") is None
    assert (stored.get("metadata") or {}).get("prediction_id") == "pB"
    assert scenario_memory.refused_grades() >= 1
    assert "pA" in caplog.text
    assert scenario_outcomes.scenario_outcome_stats()["refused_grades"] >= 1


def test_record_outcome_explicit_sid_does_not_steal_unrelated(monkeypatch, tmp_path):
    _setup_paths(monkeypatch, tmp_path)
    a = scenario_memory.add_scenario(
        "A", {"netuid": 1}, outcome=None, regime="bull", prediction_id="pA"
    )
    scenario_memory.update_outcome(a["id"], "correct", {"prediction_id": "pA", "match": "exact"})
    c = scenario_memory.add_scenario("A", {"netuid": 2}, outcome=None, regime="bull")
    ret = scenario_memory.record_outcome(
        name="A",
        outcome="wrong",
        features={"netuid": 1},
        regime="bull",
        scenario_id=a["id"],
        metadata={"prediction_id": "pB"},
    )
    c_after = next(s for s in scenario_memory.list_scenarios() if s["id"] == c["id"])
    assert c_after.get("outcome") is None
    assert ret["id"] != c["id"]
    assert (ret.get("metadata") or {}).get("prediction_id") == "pB"


def test_legacy_graded_pidless_keeps_grade(monkeypatch, tmp_path):
    _setup_paths(monkeypatch, tmp_path)
    row = scenario_memory.add_scenario("Shared", {"netuid": 7}, outcome="correct", regime="bull")
    n = scenario_memory.apply_stamps(
        [(row["id"], "wrong", {"prediction_id": "p2"}, "exact")]
    )
    assert n == 0
    stored = next(s for s in scenario_memory.list_scenarios() if s["id"] == row["id"])
    assert stored["outcome"] == "correct"


def test_same_pid_regrades_own_row_legacy_mints(monkeypatch, tmp_path):
    _setup_paths(monkeypatch, tmp_path)
    own = scenario_memory.add_scenario(
        "Own", {"netuid": 1}, outcome=None, regime="bull", prediction_id="same"
    )
    first = scenario_memory.record_outcome(
        "Own", "wrong", features={"netuid": 1}, regime="bull", metadata={"prediction_id": "same"}
    )
    second = scenario_memory.record_outcome(
        "Own", "correct", features={"netuid": 1}, regime="bull", metadata={"prediction_id": "same"}
    )
    assert first["id"] == own["id"] == second["id"]
    assert second["outcome"] == "correct"
    legacy = scenario_memory.add_scenario("Leg", {"netuid": 2}, outcome="correct", regime="bull")
    minted = scenario_memory.record_outcome(
        "Leg",
        "wrong",
        features={"netuid": 2},
        regime="bull",
        scenario_id=legacy["id"],
        metadata={"prediction_id": "p-new"},
    )
    assert minted["id"] != legacy["id"]
    assert minted["outcome"] == "wrong"
    assert next(s for s in scenario_memory.list_scenarios() if s["id"] == legacy["id"])["outcome"] == "correct"


def test_two_idless_twins_one_pred_unresolvable_not_zero(monkeypatch, tmp_path):
    _setup_paths(monkeypatch, tmp_path)
    scenario_memory.add_scenario("A", {"netuid": 1}, outcome=None, regime="bull")
    scenario_memory.add_scenario("A", {"netuid": 1}, outcome=None, regime="bear")
    predictions_store.save_predictions(
        {
            "predictions": [],
            "resolved": [
                {"id": "p1", "name": "A", "netuid": 1, "correct": True, "status": "resolved"}
            ],
            "stats": {"total": 1, "correct": 1, "wrong": 0, "pending": 0},
        }
    )
    bf = scenario_outcomes.backfill_scenario_outcomes_from_predictions()
    assert bf["pending_after"] == 1
    assert bf["unresolvable_count"] != 0


def test_add_scenario_metadata_pid_collapses(monkeypatch, tmp_path):
    _setup_paths(monkeypatch, tmp_path)
    first = scenario_memory.add_scenario(
        "A", {"netuid": 1}, outcome=None, regime="bull",
        metadata={"prediction_id": "p1"},
    )
    second = scenario_memory.add_scenario(
        "A", {"netuid": 1}, outcome=None, regime="bull",
        metadata={"prediction_id": "p1"},
    )
    assert first["id"] == second["id"]
    assert len(scenario_memory.list_scenarios()) == 1


def test_apply_stamps_batch_keeps_first_pid(monkeypatch, tmp_path):
    scen, _ = _setup_paths(monkeypatch, tmp_path)
    row = scenario_memory.add_scenario("Shared", {"netuid": 7}, outcome=None, regime="bull")
    n = scenario_memory.apply_stamps(
        [
            (row["id"], "correct", {"prediction_id": "P1"}, "heuristic"),
            (row["id"], "wrong", {"prediction_id": "P2"}, "exact"),
        ]
    )
    stored = _row(scen, row["id"])
    assert n == 1
    assert stored["outcome"] == "correct"
    assert (stored.get("metadata") or {}).get("prediction_id") == "P1"


def test_empty_scenario_id_does_not_heuristic_steal(monkeypatch, tmp_path):
    _setup_paths(monkeypatch, tmp_path)
    c = scenario_memory.add_scenario("A", {"netuid": 1}, outcome=None, regime="bull")
    ret = scenario_memory.record_outcome(
        "A",
        "wrong",
        features={"netuid": 1},
        regime="bull",
        scenario_id="",
        metadata={"prediction_id": "pA"},
    )
    c_after = next(s for s in scenario_memory.list_scenarios() if s["id"] == c["id"])
    assert c_after.get("outcome") is None
    assert ret["id"] != c["id"]


def test_worker_backfill_empty_scenario_id_does_not_heuristic_steal(monkeypatch, tmp_path):
    scen, _ = _setup_paths(monkeypatch, tmp_path)
    c = scenario_memory.add_scenario("A", {"netuid": 1}, outcome=None, regime="bull")
    predictions_store.save_predictions(
        {
            "predictions": [],
            "resolved": [
                {
                    "id": "pA",
                    "name": "A",
                    "netuid": 1,
                    "scenario_id": "",
                    "correct": True,
                    "status": "resolved",
                }
            ],
            "stats": {"total": 1, "correct": 1, "wrong": 0, "pending": 0},
        }
    )
    pred = {"id": "pA", "name": "A", "netuid": 1, "scenario_id": "", "correct": True}
    assert scenario_outcomes.stamp_kind(pred, c) is None
    res = scenario_outcomes.backfill_scenario_outcomes_from_predictions()
    assert res["updated"] == 0
    assert _row(scen, c["id"]).get("outcome") is None
    assert (_row(scen, c["id"]).get("metadata") or {}).get("prediction_id") is None
