"""Deterministic ownership, redirect, CAS, and O(1) invariant regressions (#1652 PR 1)."""

from __future__ import annotations

import json
import os
import threading
from unittest.mock import patch

import internal.council.resolver as resolver
import internal.council.scenario_memory as scenario_memory
import internal.learning.predictions_store as predictions_store
import internal.learning.scenario_outcomes as scenario_outcomes
import internal.learning.trail_bus as trail_bus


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
    scenario_memory.reset_refused_grades()
    return scen, pred


def _write_rows(scen, scenarios):
    regimes = {"bull": [], "bear": [], "volatile": [], "neutral": []}
    for row in scenarios:
        regimes.setdefault(row.get("regime", "bull"), []).append(row.get("id"))
    scen.write_text(json.dumps({"scenarios": scenarios, "regimes": regimes, "meta": {}}))


def _row(scen, scenario_id):
    for item in json.loads(scen.read_text())["scenarios"]:
        if item["id"] == scenario_id:
            return item
    raise AssertionError(scenario_id)


def test_l2_duplicate_pending_pid_sid_points_at_second_row_tick_and_live(monkeypatch, tmp_path):
    # Subcase A: worker tick redirects refused sid r2 to canonical owner r1.
    tick_dir = tmp_path / "tick"
    tick_dir.mkdir(exist_ok=True)
    scen_a, _ = _setup_paths(monkeypatch, tick_dir)
    _write_rows(
        scen_a,
        [
            {"id": "r1", "name": "A", "regime": "bull", "features": {"netuid": 1}, "outcome": None, "metadata": {"prediction_id": "p1"}},
            {"id": "r2", "name": "A", "regime": "bull", "features": {"netuid": 1}, "outcome": None, "metadata": {"prediction_id": "p1"}},
        ],
    )
    predictions_store.save_predictions(
        {
            "predictions": [],
            "resolved": [{"id": "p1", "name": "A", "netuid": 1, "scenario_id": "r2", "correct": True, "status": "resolved"}],
            "stats": {},
        }
    )
    t1 = scenario_outcomes.backfill_scenario_outcomes_from_predictions()
    assert t1["updated"] == 1
    assert _row(scen_a, "r1")["outcome"] == "correct"
    assert _row(scen_a, "r2")["outcome"] is None
    t2 = scenario_outcomes.backfill_scenario_outcomes_from_predictions()
    assert t2["updated"] == 0
    assert _row(scen_a, "r2")["outcome"] is None

    # Subcase B: live record_outcome redirects refused sid r2 to canonical owner r1.
    (tmp_path / "live").mkdir(exist_ok=True)
    scen_b, _ = _setup_paths(monkeypatch, tmp_path / "live")
    _write_rows(
        scen_b,
        [
            {"id": "r1", "name": "A", "regime": "bull", "features": {"netuid": 1}, "outcome": None, "metadata": {"prediction_id": "p1"}},
            {"id": "r2", "name": "A", "regime": "bull", "features": {"netuid": 1}, "outcome": None, "metadata": {"prediction_id": "p1"}},
        ],
    )
    ret = scenario_memory.record_outcome(
        "A", "correct", features={"netuid": 1}, regime="bull", scenario_id="r2", metadata={"prediction_id": "p1"}
    )
    assert ret is not None
    assert ret["id"] == "r1"
    assert _row(scen_b, "r1")["outcome"] == "correct"
    assert _row(scen_b, "r2")["outcome"] is None


def test_l1b_refused_sid_redirects_to_pid_owner_and_retry_same_label_is_noop(monkeypatch, tmp_path):
    scen, _ = _setup_paths(monkeypatch, tmp_path)
    r1 = scenario_memory.add_scenario("A", {"netuid": 1}, outcome="correct", regime="bull", prediction_id="p1")
    r2 = scenario_memory.add_scenario("A", {"netuid": 1}, outcome="wrong", regime="bull", prediction_id="p2")

    ret1 = scenario_memory.record_outcome(
        "A", "wrong", features={"netuid": 1}, regime="bull", scenario_id=r2["id"], metadata={"prediction_id": "p1"}
    )
    assert ret1 is not None
    assert ret1["id"] == r1["id"]
    assert _row(scen, r1["id"])["outcome"] == "wrong"
    assert _row(scen, r2["id"])["outcome"] == "wrong"

    before_bytes = scen.read_bytes()
    before_mtime = os.stat(scen).st_mtime_ns
    ret2 = scenario_memory.record_outcome(
        "A", "wrong", features={"netuid": 1}, regime="bull", scenario_id=r2["id"], metadata={"prediction_id": "p1"}
    )
    assert ret2 is None
    assert scen.read_bytes() == before_bytes
    assert os.stat(scen).st_mtime_ns == before_mtime


def test_i2_refused_sid_unowned_pid_mints_then_retry_noop_then_regrade_updates(monkeypatch, tmp_path):
    scen, _ = _setup_paths(monkeypatch, tmp_path)
    r1 = scenario_memory.add_scenario("A", {"netuid": 1}, outcome="correct", regime="bull", prediction_id="p1")

    minted = scenario_memory.record_outcome(
        "A", "wrong", features={"netuid": 1}, regime="bull", scenario_id=r1["id"], metadata={"prediction_id": "p2"}
    )
    assert minted is not None
    assert minted["id"] != r1["id"]
    assert minted["outcome"] == "wrong"
    assert _row(scen, r1["id"])["outcome"] == "correct"
    assert len(scenario_memory.list_scenarios()) == 2

    before_bytes = scen.read_bytes()
    before_mtime = os.stat(scen).st_mtime_ns
    retry = scenario_memory.record_outcome(
        "A", "wrong", features={"netuid": 1}, regime="bull", scenario_id=r1["id"], metadata={"prediction_id": "p2"}
    )
    assert retry is None
    assert len(scenario_memory.list_scenarios()) == 2
    assert scen.read_bytes() == before_bytes
    assert os.stat(scen).st_mtime_ns == before_mtime

    regrade = scenario_memory.record_outcome(
        "A", "correct", features={"netuid": 1}, regime="bull", scenario_id=r1["id"], metadata={"prediction_id": "p2"}
    )
    assert regrade is not None
    assert regrade["id"] == minted["id"]
    assert _row(scen, minted["id"])["outcome"] == "correct"
    assert _row(scen, r1["id"])["outcome"] == "correct"
    assert len(scenario_memory.list_scenarios()) == 2


def test_i1_empty_pid_refused_sid_returns_none_and_mints_nothing(monkeypatch, tmp_path):
    scen, _ = _setup_paths(monkeypatch, tmp_path)
    r1 = scenario_memory.add_scenario("A", {"netuid": 1}, outcome="correct", regime="bull", prediction_id="p1")

    first = scenario_memory.record_outcome(
        "A", "wrong", features={"netuid": 1}, regime="bull", scenario_id=r1["id"], metadata=None
    )
    second = scenario_memory.record_outcome(
        "A", "wrong", features={"netuid": 1}, regime="bull", scenario_id=r1["id"], metadata=None
    )
    assert first is None
    assert second is None
    assert len(scenario_memory.list_scenarios()) == 1
    assert _row(scen, r1["id"])["outcome"] == "correct"


def test_d1_three_duplicate_persisted_pid_rows_only_canonical_graded(monkeypatch, tmp_path):
    scen, _ = _setup_paths(monkeypatch, tmp_path)
    _write_rows(
        scen,
        [
            {"id": "a", "name": "A", "regime": "bull", "features": {"netuid": 1}, "outcome": None, "metadata": {"prediction_id": "P"}},
            {"id": "b", "name": "A", "regime": "bull", "features": {"netuid": 1}, "outcome": None, "metadata": {"prediction_id": "P"}},
            {"id": "c", "name": "A", "regime": "bull", "features": {"netuid": 1}, "outcome": None, "metadata": {"prediction_id": "P"}},
        ],
    )
    predictions_store.save_predictions(
        {
            "predictions": [],
            "resolved": [{"id": "P", "name": "A", "netuid": 1, "correct": True, "status": "resolved"}],
            "stats": {},
        }
    )
    t1 = scenario_outcomes.backfill_scenario_outcomes_from_predictions()
    t2 = scenario_outcomes.backfill_scenario_outcomes_from_predictions()
    t3 = scenario_outcomes.backfill_scenario_outcomes_from_predictions()
    t4 = scenario_outcomes.backfill_scenario_outcomes_from_predictions()
    assert t1["updated"] == 1
    assert t2["updated"] == 0
    assert t3["updated"] == 0
    assert t4["updated"] == 0
    assert _row(scen, "a")["outcome"] == "correct"
    assert _row(scen, "b")["outcome"] is None
    assert _row(scen, "c")["outcome"] is None


def test_d3_open_prediction_reserves_idless_row_against_heuristic_theft(monkeypatch, tmp_path):
    scen, _ = _setup_paths(monkeypatch, tmp_path)
    s1 = scenario_memory.add_scenario("Targon", {"netuid": 4}, outcome=None, regime="bull")
    predictions_store.save_predictions(
        {
            "predictions": [{"id": "p_open", "name": "Targon", "netuid": 4, "scenario_id": s1["id"], "status": "pending"}],
            "resolved": [{"id": "p_old", "name": "Targon", "netuid": 4, "correct": True, "status": "resolved"}],
            "stats": {},
        }
    )
    t1 = scenario_outcomes.backfill_scenario_outcomes_from_predictions()
    assert t1["updated"] == 0
    assert _row(scen, s1["id"])["outcome"] is None

    predictions_store.save_predictions(
        {
            "predictions": [],
            "resolved": [
                {"id": "p_old", "name": "Targon", "netuid": 4, "correct": True, "status": "resolved"},
                {"id": "p_open", "name": "Targon", "netuid": 4, "scenario_id": s1["id"], "correct": False, "status": "resolved"},
            ],
            "stats": {},
        }
    )
    t2 = scenario_outcomes.backfill_scenario_outcomes_from_predictions()
    assert t2["updated"] == 1
    assert _row(scen, s1["id"])["outcome"] == "wrong"
    assert (_row(scen, s1["id"]).get("metadata") or {}).get("prediction_id") == "p_open"


def test_n1_tick_refused_sid_redirects_to_pending_pid_owner(monkeypatch, tmp_path):
    scen, _ = _setup_paths(monkeypatch, tmp_path)
    r1 = scenario_memory.add_scenario("A", {"netuid": 1}, outcome=None, regime="bull", prediction_id="p1")
    r2 = scenario_memory.add_scenario("A", {"netuid": 1}, outcome="wrong", regime="bull", prediction_id="p2")
    predictions_store.save_predictions(
        {
            "predictions": [],
            "resolved": [{"id": "p1", "name": "A", "netuid": 1, "scenario_id": r2["id"], "correct": True, "status": "resolved"}],
            "stats": {},
        }
    )
    t1 = scenario_outcomes.backfill_scenario_outcomes_from_predictions()
    assert t1["updated"] == 1
    assert _row(scen, r1["id"])["outcome"] == "correct"
    assert _row(scen, r2["id"])["outcome"] == "wrong"
    assert scenario_outcomes.backfill_scenario_outcomes_from_predictions()["updated"] == 0


def test_d4_diagnostics_and_backfill_do_not_reread_per_pair(monkeypatch, tmp_path):
    _setup_paths(monkeypatch, tmp_path)
    for i in range(5):
        scenario_memory.add_scenario(f"S{i}", {"netuid": i}, outcome=None, regime="bull", prediction_id=f"p{i}")
    predictions_store.save_predictions(
        {
            "predictions": [],
            "resolved": [
                {"id": f"rp{i}", "name": f"R{i}", "netuid": 100 + i, "correct": True, "status": "resolved"}
                for i in range(5)
            ],
            "stats": {},
        }
    )
    real_load = scenario_memory._load
    loads = [0]

    def counting_load(path=None):
        loads[0] += 1
        return real_load(path)

    monkeypatch.setattr(scenario_memory, "_load", counting_load)
    scenario_outcomes.scenario_outcome_stats()
    assert loads[0] <= 5

    loads[0] = 0
    scenario_outcomes.backfill_scenario_outcomes_from_predictions()
    assert loads[0] <= 5


def test_d5_refused_grades_constant_across_repeated_ticks(monkeypatch, tmp_path):
    _setup_paths(monkeypatch, tmp_path)
    r2 = scenario_memory.add_scenario("A", {"netuid": 1}, outcome=None, regime="bull", prediction_id="pB")
    predictions_store.save_predictions(
        {
            "predictions": [],
            "resolved": [
                {"id": "pA", "name": "A", "netuid": 1, "scenario_id": r2["id"], "correct": True, "status": "resolved"}
            ],
            "stats": {},
        }
    )
    counts = []
    for _ in range(3):
        scenario_outcomes._backfill_tick()
        counts.append(scenario_memory.refused_grades())
    assert counts == [1, 1, 1]


def test_n2_same_row_handles_id_none_and_duplicate_ids_in_can_grade():
    none_graded = {"id": None, "outcome": "correct", "metadata": {"prediction_id": "p1"}}
    none_pending = {"id": None, "outcome": None, "metadata": {"prediction_id": "p1"}}
    assert scenario_memory.can_grade([none_graded, none_pending], none_graded, "p1") is True
    assert scenario_memory.can_grade([none_graded, none_pending], none_pending, "p1") is False

    dup_graded = {"id": "dup", "outcome": "correct", "metadata": {"prediction_id": "p2"}}
    dup_pending = {"id": "dup", "outcome": None, "metadata": {"prediction_id": "p2"}}
    assert scenario_memory.can_grade([dup_graded, dup_pending], dup_graded, "p2") is True
    assert scenario_memory.can_grade([dup_graded, dup_pending], dup_pending, "p2") is False


def test_n5_tick_marker_writes_use_unique_tmp_without_races(monkeypatch, tmp_path):
    _setup_paths(monkeypatch, tmp_path)
    replaced_srcs = []
    real_replace = os.replace

    def spy_replace(src, dst):
        replaced_srcs.append(src)
        return real_replace(src, dst)

    with patch.object(scenario_outcomes.os, "replace", side_effect=spy_replace):
        scenario_outcomes._write_tick_marker()

    marker_path = scenario_outcomes.tick_marker_path()
    assert replaced_srcs and replaced_srcs[0] != marker_path + ".tmp"

    errors = []
    bad_reads = []
    stop = threading.Event()
    barrier = threading.Barrier(4)

    def writer():
        barrier.wait()
        try:
            for _ in range(50):
                scenario_outcomes._write_tick_marker()
        except BaseException as exc:
            errors.append(exc)

    def reader():
        while not stop.is_set():
            try:
                val = scenario_outcomes.read_tick_marker()
                if val is not None and not isinstance(val, dict):
                    bad_reads.append(val)
            except BaseException as exc:
                errors.append(exc)

    r_thread = threading.Thread(target=reader, daemon=True)
    w_threads = [threading.Thread(target=writer, daemon=True) for _ in range(4)]
    r_thread.start()
    for t in w_threads:
        t.start()
    for t in w_threads:
        t.join(timeout=10)
    stop.set()
    r_thread.join(timeout=2)
    assert errors == []
    assert bad_reads == []


def test_n6_apply_stamps_cas_skips_stale_fill(monkeypatch, tmp_path):
    scen, _ = _setup_paths(monkeypatch, tmp_path)
    r1 = scenario_memory.add_scenario("A", {"netuid": 1}, outcome=None, regime="bull", prediction_id="p1")
    pred_wrong = {"id": "p1", "name": "A", "netuid": 1, "scenario_id": r1["id"], "correct": False}
    planned = scenario_outcomes._PendingIndex(scenario_memory.list_scenarios()).stamp(pred_wrong, "wrong")
    assert planned is not None

    scenario_memory.record_outcome(
        "A", "correct", features={"netuid": 1}, regime="bull", scenario_id=r1["id"], metadata={"prediction_id": "p1"}
    )
    updated = scenario_memory.apply_stamps([planned])
    assert updated == 0
    assert _row(scen, r1["id"])["outcome"] == "correct"


def test_d7_apply_stamps_batch_dedupe_blocks_idless_overwrite(monkeypatch, tmp_path):
    scen, _ = _setup_paths(monkeypatch, tmp_path)
    row = scenario_memory.add_scenario("Shared", {"netuid": 7}, outcome=None, regime="bull")
    batch_updated = scenario_memory.apply_stamps(
        [
            (row["id"], "correct", {"prediction_id": "P1"}, "heuristic"),
            (row["id"], "wrong", {}, "exact"),
        ]
    )
    assert batch_updated == 1
    stored = _row(scen, row["id"])
    assert stored["outcome"] == "correct"
    assert (stored.get("metadata") or {}).get("prediction_id") == "P1"


def test_resolver_skips_trail_emit_when_record_outcome_returns_none(monkeypatch):
    emitted = []
    monkeypatch.setattr(scenario_memory, "record_outcome", lambda *_a, **_kw: None)
    monkeypatch.setattr(trail_bus, "emit_scenario_tagged", lambda sc, **kw: emitted.append((sc, kw)))
    monkeypatch.setattr(resolver, "_cycle_writes_revoked_safe", lambda: False)

    pred = {"id": "p1", "name": "A", "netuid": 1, "direction": "up", "predicted_pct": 2.0, "scenario_id": "r1"}
    res = resolver._record_scenario_outcome(pred, 2.5, "hit", True, "quant")
    assert res == resolver.EffectResult.APPLIED
    assert emitted == []


def test_record_outcome_same_label_noop_direct_pid_and_own_sid(monkeypatch, tmp_path):
    scen, _ = _setup_paths(monkeypatch, tmp_path)
    r1 = scenario_memory.add_scenario("A", {"netuid": 1}, outcome="correct", regime="bull", prediction_id="p1")
    r2 = scenario_memory.add_scenario("B", {"netuid": 2}, outcome="correct", regime="bull", prediction_id="p2")

    before_bytes = scen.read_bytes()
    before_mtime = os.stat(scen).st_mtime_ns
    own_same = scenario_memory.record_outcome(
        "A", "correct", features={"netuid": 1}, regime="bull", scenario_id=r1["id"], metadata={"prediction_id": "p1"}
    )
    assert own_same is None
    assert scen.read_bytes() == before_bytes
    assert os.stat(scen).st_mtime_ns == before_mtime

    direct_same = scenario_memory.record_outcome(
        "B", "correct", features={"netuid": 2}, regime="bull", scenario_id=None, metadata={"prediction_id": "p2"}
    )
    assert direct_same is None
    assert scen.read_bytes() == before_bytes
    assert os.stat(scen).st_mtime_ns == before_mtime

    own_diff = scenario_memory.record_outcome(
        "A", "wrong", features={"netuid": 1}, regime="bull", scenario_id=r1["id"], metadata={"prediction_id": "p1"}
    )
    assert own_diff is not None and own_diff["id"] == r1["id"]
    assert _row(scen, r1["id"])["outcome"] == "wrong"

    direct_diff = scenario_memory.record_outcome(
        "B", "wrong", features={"netuid": 2}, regime="bull", scenario_id=None, metadata={"prediction_id": "p2"}
    )
    assert direct_diff is not None and direct_diff["id"] == r2["id"]
    assert _row(scen, r2["id"])["outcome"] == "wrong"

