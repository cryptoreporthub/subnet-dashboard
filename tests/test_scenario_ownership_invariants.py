"""Deterministic ownership, redirect, CAS, and O(1) invariant regressions (#1652 PR 1)."""

from __future__ import annotations

import json
import os
import threading
from unittest.mock import patch

import pytest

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
    assert ret2 is not None
    assert ret2["id"] == r1["id"]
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
    assert retry is not None
    assert retry["id"] == minted["id"]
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
    """Returning APPLIED (not SKIPPED) avoids infinite expired_recovery retries on None."""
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
    assert own_same is not None and own_same["id"] == r1["id"]
    assert scen.read_bytes() == before_bytes
    assert os.stat(scen).st_mtime_ns == before_mtime

    direct_same = scenario_memory.record_outcome(
        "B", "correct", features={"netuid": 2}, regime="bull", scenario_id=None, metadata={"prediction_id": "p2"}
    )
    assert direct_same is not None and direct_same["id"] == r2["id"]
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


_DECLARED_MATRIX = [
    # (sid_kind, pid_kind, expected_tick, expected_live)
    ("absent", "owned_pend", "graded_r1", "graded_r1"),
    ("absent", "owned_gdiff", "none", "graded_r1"),
    ("absent", "owned_gsame", "none", "kept_r1"),
    ("absent", "unowned", "none", "mint"),
    ("absent", "empty", "none", "mint"),
    ("", "owned_pend", "graded_r1", "graded_r1"),
    ("", "owned_gdiff", "none", "graded_r1"),
    ("", "owned_gsame", "none", "kept_r1"),
    ("", "unowned", "none", "mint"),
    ("", "empty", "none", "mint"),
    # Model expected ("stale", "owned_pend") -> tick "none", whereas real _PendingIndex.stamp
    # intentionally redirects both refused and missing sid to pending owners[pid] -> "graded_r1".
    ("stale", "owned_pend", "graded_r1", "graded_r1"),
    ("stale", "owned_gdiff", "none", "graded_r1"),
    ("stale", "owned_gsame", "none", "kept_r1"),
    ("stale", "unowned", "none", "mint"),
    ("stale", "empty", "none", "mint"),
    ("valid_acc", "owned_pend", "graded_r1", "graded_r1"),
    ("valid_acc", "owned_gdiff", "none", "graded_r1"),
    ("valid_acc", "owned_gsame", "none", "kept_r1"),
    ("valid_acc", "unowned", "graded_r2", "graded_r2"),
    ("valid_acc", "empty", "graded_r2", "graded_r2"),
    ("valid_refpend", "owned_pend", "graded_r1", "graded_r1"),
    ("valid_refpend", "owned_gdiff", "none", "graded_r1"),
    ("valid_refpend", "owned_gsame", "none", "kept_r1"),
    ("valid_refpend", "unowned", "none", "mint"),
    ("valid_refpend", "empty", "none", "none"),
    ("valid_refgr", "owned_pend", "graded_r1", "graded_r1"),
    ("valid_refgr", "owned_gdiff", "none", "graded_r1"),
    ("valid_refgr", "owned_gsame", "none", "kept_r1"),
    ("valid_refgr", "unowned", "none", "mint"),
    ("valid_refgr", "empty", "none", "none"),
]


def _seed_matrix_world(scen, sid_kind, pid_kind):
    rows = []
    if pid_kind == "owned_pend":
        rows.append({"id": "r1", "name": "A", "regime": "bull", "features": {"netuid": 1}, "outcome": None, "metadata": {"prediction_id": "p1"}})
    elif pid_kind == "owned_gdiff":
        rows.append({"id": "r1", "name": "A", "regime": "bull", "features": {"netuid": 1}, "outcome": "wrong", "metadata": {"prediction_id": "p1"}})
    elif pid_kind == "owned_gsame":
        rows.append({"id": "r1", "name": "A", "regime": "bull", "features": {"netuid": 1}, "outcome": "correct", "metadata": {"prediction_id": "p1"}})

    if sid_kind == "valid_acc":
        rows.append({"id": "r2", "name": "A", "regime": "bull", "features": {"netuid": 1}, "outcome": None, "metadata": {}})
    elif sid_kind == "valid_refpend":
        rows.append({"id": "r2", "name": "A", "regime": "bull", "features": {"netuid": 1}, "outcome": None, "metadata": {"prediction_id": "p_other"}})
    elif sid_kind == "valid_refgr":
        rows.append({"id": "r2", "name": "A", "regime": "bull", "features": {"netuid": 1}, "outcome": "wrong", "metadata": {"prediction_id": "p_other"}})

    _write_rows(scen, rows)
    sid_arg = {"absent": None, "": "", "stale": "missing_sid", "valid_acc": "r2", "valid_refpend": "r2", "valid_refgr": "r2"}[sid_kind]
    pid_arg = None if pid_kind == "empty" else "p1"
    return rows, sid_arg, pid_arg


@pytest.mark.parametrize("sid_kind,pid_kind,expected_tick,expected_live", _DECLARED_MATRIX)
def test_declared_tick_and_live_matrix(monkeypatch, tmp_path, sid_kind, pid_kind, expected_tick, expected_live):
    # Tick world
    tick_dir = tmp_path / "tick"
    tick_dir.mkdir(exist_ok=True)
    scen_t, _ = _setup_paths(monkeypatch, tick_dir)
    initial_t, sid_arg, pid_arg = _seed_matrix_world(scen_t, sid_kind, pid_kind)
    pred = {"name": "A", "netuid": 1, "correct": True, "status": "resolved"}
    if pid_arg is not None:
        pred["id"] = pid_arg
    if sid_kind != "absent":
        pred["scenario_id"] = sid_arg
    predictions_store.save_predictions({"predictions": [], "resolved": [pred], "stats": {}})

    res = scenario_outcomes.backfill_scenario_outcomes_from_predictions()
    after_t = json.loads(scen_t.read_text())["scenarios"]
    assert len(after_t) == len(initial_t)
    if expected_tick == "graded_r1":
        assert res["updated"] == 1
        assert _row(scen_t, "r1")["outcome"] == "correct"
    elif expected_tick == "graded_r2":
        assert res["updated"] == 1
        assert _row(scen_t, "r2")["outcome"] == "correct"
    else:
        assert res["updated"] == 0
        assert after_t == initial_t

    # Live world
    live_dir = tmp_path / "live"
    live_dir.mkdir(exist_ok=True)
    scen_l, _ = _setup_paths(monkeypatch, live_dir)
    initial_l, sid_arg, pid_arg = _seed_matrix_world(scen_l, sid_kind, pid_kind)
    meta = {"prediction_id": pid_arg} if pid_arg is not None else None
    ret = scenario_memory.record_outcome(
        "A", "correct", features={"netuid": 1}, regime="bull", metadata=meta, scenario_id=sid_arg
    )
    after_l = json.loads(scen_l.read_text())["scenarios"]
    if expected_live == "graded_r1":
        assert ret is not None and ret["id"] == "r1"
        assert _row(scen_l, "r1")["outcome"] == "correct"
        assert len(after_l) == len(initial_l)
    elif expected_live == "kept_r1":
        assert ret is not None and ret["id"] == "r1"
        assert after_l == initial_l
    elif expected_live == "graded_r2":
        assert ret is not None and ret["id"] == "r2"
        assert _row(scen_l, "r2")["outcome"] == "correct"
        assert len(after_l) == len(initial_l)
    elif expected_live == "mint":
        assert ret is not None and ret["id"] not in {r["id"] for r in initial_l}
        assert ret["outcome"] == "correct"
        assert len(after_l) == len(initial_l) + 1
    else:
        assert ret is None
        assert after_l == initial_l


@pytest.mark.parametrize("sid_kind", ["absent", ""])
@pytest.mark.parametrize("pid_kind", ["unowned", "empty"])
def test_heuristic_candidate_absent_vs_empty_sid(monkeypatch, tmp_path, sid_kind, pid_kind):
    tick_dir = tmp_path / "tick"
    tick_dir.mkdir(exist_ok=True)
    scen_t, _ = _setup_paths(monkeypatch, tick_dir)
    _write_rows(
        scen_t,
        [{"id": "r3", "name": "A", "regime": "bull", "features": {"netuid": 1}, "outcome": None, "metadata": {}}],
    )
    pred = {"name": "A", "netuid": 1, "correct": True, "status": "resolved"}
    if pid_kind == "unowned":
        pred["id"] = "p1"
    if sid_kind == "":
        pred["scenario_id"] = ""
    predictions_store.save_predictions({"predictions": [], "resolved": [pred], "stats": {}})
    t_res = scenario_outcomes.backfill_scenario_outcomes_from_predictions()
    if sid_kind == "absent":
        assert t_res["updated"] == 1
        assert _row(scen_t, "r3")["outcome"] == "correct"
    else:
        assert t_res["updated"] == 0
        assert _row(scen_t, "r3")["outcome"] is None

    live_dir = tmp_path / "live"
    live_dir.mkdir(exist_ok=True)
    scen_l, _ = _setup_paths(monkeypatch, live_dir)
    _write_rows(
        scen_l,
        [{"id": "r3", "name": "A", "regime": "bull", "features": {"netuid": 1}, "outcome": None, "metadata": {}}],
    )
    meta = {"prediction_id": "p1"} if pid_kind == "unowned" else None
    ret = scenario_memory.record_outcome(
        "A", "correct", features={"netuid": 1}, regime="bull", metadata=meta, scenario_id=(None if sid_kind == "absent" else "")
    )
    after_l = json.loads(scen_l.read_text())["scenarios"]
    if sid_kind == "absent":
        assert ret is not None and ret["id"] == "r3"
        assert len(after_l) == 1
    else:
        assert ret is not None and ret["id"] != "r3"
        assert _row(scen_l, "r3")["outcome"] is None
        assert len(after_l) == 2


def test_awaiting_prediction_respects_reserved_sids(monkeypatch, tmp_path):
    scen, _ = _setup_paths(monkeypatch, tmp_path)
    s0 = scenario_memory.add_scenario(
        "Targon", {"netuid": 4}, outcome="correct", regime="bull", prediction_id="p_open"
    )
    assert s0["outcome"] == "correct"
    s1 = scenario_memory.add_scenario("Targon", {"netuid": 4}, outcome=None, regime="bull")
    predictions_store.save_predictions(
        {
            "predictions": [
                {"id": "p_open", "name": "Targon", "netuid": 4, "scenario_id": s1["id"], "status": "pending"},
                {"id": "p_other_open", "name": "Targon", "netuid": 4, "status": "pending"},
            ],
            "resolved": [],
            "stats": {},
        }
    )
    unres = scenario_outcomes.list_unresolvable_scenarios()
    assert [u["scenario_id"] for u in unres] == [s1["id"]]
    stats = scenario_outcomes.scenario_outcome_stats()
    assert stats["unresolvable_count"] == 1
    assert [u["scenario_id"] for u in stats["unresolvable"]] == [s1["id"]]


def test_id_none_persisted_row_not_mutated_in_memory(monkeypatch, tmp_path):
    scen, _ = _setup_paths(monkeypatch, tmp_path)
    _write_rows(
        scen,
        [{"id": None, "name": "NoId", "regime": "bull", "features": {"netuid": 3}, "outcome": None}],
    )
    predictions_store.save_predictions(
        {
            "predictions": [],
            "resolved": [{"id": "p1", "name": "NoId", "netuid": 3, "correct": True, "status": "resolved"}],
            "stats": {},
        }
    )
    res = scenario_outcomes.backfill_scenario_outcomes_from_predictions()
    assert res["updated"] == 0
    assert res["pending_after"] == 1
    disk = json.loads(scen.read_text())["scenarios"]
    assert disk[0]["outcome"] is None


def test_row_level_reservation_leaves_sibling_twin_open(monkeypatch, tmp_path):
    scen, _ = _setup_paths(monkeypatch, tmp_path)
    s1 = scenario_memory.add_scenario("Targon", {"netuid": 4}, outcome=None, regime="bull")
    s2 = scenario_memory.add_scenario("Targon", {"netuid": 4}, outcome=None, regime="bear")
    predictions_store.save_predictions(
        {
            "predictions": [{"id": "p_open", "name": "Targon", "netuid": 4, "scenario_id": s1["id"], "status": "pending"}],
            "resolved": [{"id": "p_old", "name": "Targon", "netuid": 4, "correct": True, "status": "resolved"}],
            "stats": {},
        }
    )
    t1 = scenario_outcomes.backfill_scenario_outcomes_from_predictions()
    assert t1["updated"] == 1
    assert _row(scen, s1["id"])["outcome"] is None
    assert _row(scen, s2["id"])["outcome"] == "correct"
    assert (_row(scen, s2["id"]).get("metadata") or {}).get("prediction_id") == "p_old"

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


def test_resolver_retry_after_emit_failure_logs_one_trail_row(monkeypatch, tmp_path):
    scen, _ = _setup_paths(monkeypatch, tmp_path)
    import internal.council.weights as weights_mod

    soul = tmp_path / "soul_map.json"
    soul.write_text(json.dumps({"soul_map_state": {"learning_trail": []}, "adversarial_state": {}}))
    monkeypatch.setattr(weights_mod, "SOUL_MAP_PATH", str(soul))
    monkeypatch.setattr(resolver, "_cycle_writes_revoked_safe", lambda: False)

    row = scenario_memory.add_scenario("A", {"netuid": 1}, outcome=None, regime="bull", prediction_id="p1")
    pred = {
        "id": "p1",
        "name": "A",
        "netuid": 1,
        "direction": "up",
        "predicted_pct": 2.0,
        "scenario_id": row["id"],
    }

    real_emit = trail_bus.emit_scenario_tagged
    calls = [0]

    def fail_once(*args, **kwargs):
        calls[0] += 1
        if calls[0] == 1:
            raise RuntimeError("crash before emit")
        return real_emit(*args, **kwargs)

    monkeypatch.setattr(trail_bus, "emit_scenario_tagged", fail_once)

    r1 = resolver._record_scenario_outcome(pred, 2.5, "hit", True, "quant")
    assert r1 == resolver.EffectResult.APPLIED
    assert _row(scen, row["id"])["outcome"] == "correct"
    trail_after_first = json.loads(soul.read_text())["soul_map_state"]["learning_trail"]
    assert [e for e in trail_after_first if e.get("event_type") == "scenario_tagged"] == []

    r2 = resolver._record_scenario_outcome(pred, 2.5, "hit", True, "quant")
    assert r2 == resolver.EffectResult.APPLIED
    trail_after_retry = json.loads(soul.read_text())["soul_map_state"]["learning_trail"]
    tagged = [e for e in trail_after_retry if e.get("event_type") == "scenario_tagged"]
    assert len(tagged) == 1
    assert tagged[0]["evidence"]["scenario_id"] == row["id"]


def test_tick_first_then_live_resolver_merges_actual_pct_and_emits_trail(monkeypatch, tmp_path):
    scen, _ = _setup_paths(monkeypatch, tmp_path)
    import internal.council.weights as weights_mod

    soul = tmp_path / "soul_map.json"
    soul.write_text(json.dumps({"soul_map_state": {"learning_trail": []}, "adversarial_state": {}}))
    monkeypatch.setattr(weights_mod, "SOUL_MAP_PATH", str(soul))
    monkeypatch.setattr(resolver, "_cycle_writes_revoked_safe", lambda: False)

    row = scenario_memory.add_scenario("A", {"netuid": 1}, outcome=None, regime="bull", prediction_id="p1")
    predictions_store.save_predictions(
        {
            "predictions": [],
            "resolved": [{"id": "p1", "name": "A", "netuid": 1, "scenario_id": row["id"], "correct": True, "status": "resolved"}],
            "stats": {},
        }
    )
    tick = scenario_outcomes.backfill_scenario_outcomes_from_predictions()
    assert tick["updated"] == 1
    assert _row(scen, row["id"])["outcome"] == "correct"

    pred = {
        "id": "p1",
        "name": "A",
        "netuid": 1,
        "direction": "up",
        "predicted_pct": 2.0,
        "scenario_id": row["id"],
    }
    res = resolver._record_scenario_outcome(pred, 2.5, "hit", True, "quant")
    assert res == resolver.EffectResult.APPLIED
    stored = _row(scen, row["id"])
    assert stored["outcome"] == "correct"
    assert stored["metadata"]["actual_pct"] == 2.5

    tagged = [
        e
        for e in json.loads(soul.read_text())["soul_map_state"]["learning_trail"]
        if e.get("event_type") == "scenario_tagged"
    ]
    assert len(tagged) == 1
    assert tagged[0]["evidence"]["outcome"] == "correct"


def test_different_label_regrade_emits_second_trail_row(monkeypatch, tmp_path):
    _setup_paths(monkeypatch, tmp_path)
    import internal.council.weights as weights_mod

    soul = tmp_path / "soul_map.json"
    soul.write_text(json.dumps({"soul_map_state": {"learning_trail": []}, "adversarial_state": {}}))
    monkeypatch.setattr(weights_mod, "SOUL_MAP_PATH", str(soul))
    monkeypatch.setattr(resolver, "_cycle_writes_revoked_safe", lambda: False)

    row = scenario_memory.add_scenario("A", {"netuid": 1}, outcome=None, regime="bull", prediction_id="p1")
    pred = {"id": "p1", "name": "A", "netuid": 1, "direction": "up", "predicted_pct": 2.0, "scenario_id": row["id"]}
    assert resolver._record_scenario_outcome(pred, 2.5, "hit", True, "quant") == resolver.EffectResult.APPLIED
    assert resolver._record_scenario_outcome(pred, -1.5, "miss", False, "quant") == resolver.EffectResult.APPLIED

    tagged = [
        e
        for e in json.loads(soul.read_text())["soul_map_state"]["learning_trail"]
        if e.get("event_type") == "scenario_tagged"
    ]
    assert len(tagged) == 2
    assert [e["evidence"]["outcome"] for e in tagged] == ["correct", "wrong"]


def test_two_idless_scenarios_both_emit_distinct_trail_rows(monkeypatch, tmp_path):
    scen, _ = _setup_paths(monkeypatch, tmp_path)
    import internal.council.weights as weights_mod

    soul = tmp_path / "soul_map.json"
    soul.write_text(json.dumps({"soul_map_state": {"learning_trail": []}, "adversarial_state": {}}))
    monkeypatch.setattr(weights_mod, "SOUL_MAP_PATH", str(soul))
    monkeypatch.setattr(resolver, "_cycle_writes_revoked_safe", lambda: False)

    _write_rows(
        scen,
        [
            {"id": None, "name": "A", "regime": "bull", "features": {"netuid": 1}, "outcome": None, "metadata": {"prediction_id": "p1"}},
            {"id": None, "name": "A", "regime": "bull", "features": {"netuid": 1}, "outcome": None, "metadata": {"prediction_id": "p2"}},
        ],
    )
    p1 = {"id": "p1", "name": "A", "netuid": 1, "direction": "up", "predicted_pct": 2.0, "scenario_id": None}
    p2 = {"id": "p2", "name": "A", "netuid": 1, "direction": "up", "predicted_pct": 2.0, "scenario_id": None}
    assert resolver._record_scenario_outcome(p1, 2.5, "hit", True, "quant") == resolver.EffectResult.APPLIED
    assert resolver._record_scenario_outcome(p2, 2.5, "hit", True, "quant") == resolver.EffectResult.APPLIED

    tagged = [
        e
        for e in json.loads(soul.read_text())["soul_map_state"]["learning_trail"]
        if e.get("event_type") == "scenario_tagged"
    ]
    assert len(tagged) == 2


def test_real_trail_same_label_retry_dedupes_via_mindmap_bridge(monkeypatch, tmp_path):
    _setup_paths(monkeypatch, tmp_path)
    import internal.council.weights as weights_mod

    soul = tmp_path / "soul_map.json"
    soul.write_text(json.dumps({"soul_map_state": {"learning_trail": []}, "adversarial_state": {}}))
    monkeypatch.setattr(weights_mod, "SOUL_MAP_PATH", str(soul))
    monkeypatch.setattr(resolver, "_cycle_writes_revoked_safe", lambda: False)

    row = scenario_memory.add_scenario("A", {"netuid": 1}, outcome=None, regime="bull", prediction_id="p1")
    pred = {"id": "p1", "name": "A", "netuid": 1, "direction": "up", "predicted_pct": 2.0, "scenario_id": row["id"]}
    assert resolver._record_scenario_outcome(pred, 2.5, "hit", True, "quant") == resolver.EffectResult.APPLIED
    assert resolver._record_scenario_outcome(pred, 2.5, "hit", True, "quant") == resolver.EffectResult.APPLIED

    tagged = [
        e
        for e in json.loads(soul.read_text())["soul_map_state"]["learning_trail"]
        if e.get("event_type") == "scenario_tagged"
    ]
    assert len(tagged) == 1
    assert tagged[0]["evidence"]["scenario_id"] == row["id"]
    assert tagged[0]["evidence"]["outcome"] == "correct"


def test_chutes_orphaned_rows_not_misclassified_as_name_only_refused(monkeypatch, tmp_path):
    _setup_paths(monkeypatch, tmp_path)
    s1 = scenario_memory.add_scenario(
        "Chutes", {"netuid": 64}, outcome=None, regime="bull", prediction_id="p1"
    )
    orphan_pid = scenario_memory.add_scenario(
        "Chutes", {"netuid": 64}, outcome=None, regime="bull", prediction_id="p2_missing"
    )
    orphan_idless = scenario_memory.add_scenario(
        "Chutes", {"netuid": 64}, outcome=None, regime="bear"
    )
    predictions_store.save_predictions(
        {
            "predictions": [],
            "resolved": [
                {
                    "id": "p1",
                    "name": "Chutes",
                    "netuid": 64,
                    "scenario_id": s1["id"],
                    "correct": True,
                    "status": "resolved",
                }
            ],
            "stats": {},
        }
    )
    tick = scenario_outcomes.backfill_scenario_outcomes_from_predictions()
    assert tick["updated"] == 1
    reasons = {u["scenario_id"]: u["reason"] for u in scenario_outcomes.list_unresolvable_scenarios()}
    assert reasons[orphan_pid["id"]] == "no_matching_prediction"
    assert reasons[orphan_idless["id"]] == "no_matching_prediction"


def test_classify_unresolvable_prediction_already_graded_checks_owner_outcome_and_norm_pid(monkeypatch, tmp_path):
    scen, _ = _setup_paths(monkeypatch, tmp_path)
    _write_rows(
        scen,
        [
            {"id": "dup1", "name": "NumPid", "regime": "bull", "features": {"netuid": 1}, "outcome": None, "metadata": {"prediction_id": "42"}},
            {"id": "dup2", "name": "NumPid", "regime": "bull", "features": {"netuid": 1}, "outcome": None, "metadata": {"prediction_id": "42"}},
        ],
    )
    predictions_store.save_predictions(
        {
            "predictions": [],
            "resolved": [
                {"id": 42, "name": "NumPid", "netuid": 1, "outcome": "expired", "status": "resolved"}
            ],
            "stats": {},
        }
    )
    reasons_pending = {u["scenario_id"]: u["reason"] for u in scenario_outcomes.list_unresolvable_scenarios()}
    assert reasons_pending["dup1"] == "prediction_ungradeable"
    assert reasons_pending["dup2"] == "no_matching_prediction"

    predictions_store.save_predictions(
        {
            "predictions": [],
            "resolved": [
                {"id": 42, "name": "NumPid", "netuid": 1, "correct": True, "status": "resolved"}
            ],
            "stats": {},
        }
    )
    assert scenario_outcomes.backfill_scenario_outcomes_from_predictions()["updated"] == 1
    reasons_graded = {u["scenario_id"]: u["reason"] for u in scenario_outcomes.list_unresolvable_scenarios()}
    assert reasons_graded["dup2"] == "prediction_already_graded"


def test_integer_scenario_id_stamped_by_backfill_and_apply_stamps(monkeypatch, tmp_path):
    scen, _ = _setup_paths(monkeypatch, tmp_path)
    _write_rows(
        scen,
        [{"id": 42, "name": "NumId", "regime": "bull", "features": {"netuid": 5}, "outcome": None}],
    )
    predictions_store.save_predictions(
        {
            "predictions": [],
            "resolved": [
                {"id": "p42", "name": "NumId", "netuid": 5, "scenario_id": 42, "correct": True, "status": "resolved"}
            ],
            "stats": {},
        }
    )
    res = scenario_outcomes.backfill_scenario_outcomes_from_predictions()
    assert res["updated"] == 1
    assert _row(scen, 42)["outcome"] == "correct"
    assert _row(scen, 42)["metadata"]["prediction_id"] == "p42"


def test_integer_scenario_id_live_record_and_update_with_string_sid(monkeypatch, tmp_path):
    scen, _ = _setup_paths(monkeypatch, tmp_path)
    _write_rows(
        scen,
        [{"id": 42, "name": "NumLive", "regime": "bull", "features": {"netuid": 5}, "outcome": None}],
    )
    ret = scenario_memory.record_outcome(
        "NumLive",
        "correct",
        features={"netuid": 5},
        regime="bull",
        scenario_id="42",
        metadata={"prediction_id": "p_str"},
    )
    assert ret is not None and ret["id"] == 42
    assert len(scenario_memory.list_scenarios()) == 1
    assert _row(scen, 42)["outcome"] == "correct"

    upd = scenario_memory.update_outcome("42", "wrong", metadata={"prediction_id": "p_str"})
    assert upd is not None and upd["id"] == 42
    assert _row(scen, 42)["outcome"] == "wrong"


def test_record_outcome_minted_rows_carry_match_minted(monkeypatch, tmp_path):
    scen, _ = _setup_paths(monkeypatch, tmp_path)
    claimed = scenario_memory.add_scenario(
        "A", {"netuid": 1}, outcome="correct", regime="bull", prediction_id="p_claimed"
    )
    mint_refused_sid = scenario_memory.record_outcome(
        "A",
        "wrong",
        features={"netuid": 1},
        regime="bull",
        scenario_id=claimed["id"],
        metadata={"prediction_id": "p_unowned"},
    )
    assert mint_refused_sid is not None
    stored_ref = _row(scen, mint_refused_sid["id"])
    assert stored_ref["metadata"]["match"] == "minted"
    assert isinstance(stored_ref.get("resolved_at"), str) and stored_ref["resolved_at"].endswith("Z")

    mint_fallback = scenario_memory.record_outcome(
        "Fresh",
        "correct",
        features={"netuid": 9},
        regime="bear",
        scenario_id="",
        metadata={"prediction_id": "p_fresh"},
    )
    assert mint_fallback is not None
    stored_fb = _row(scen, mint_fallback["id"])
    assert stored_fb["metadata"]["match"] == "minted"
    assert isinstance(stored_fb.get("resolved_at"), str) and stored_fb["resolved_at"].endswith("Z")


def test_idless_same_label_retry_dedupes_when_pid_present(monkeypatch, tmp_path):
    scen, _ = _setup_paths(monkeypatch, tmp_path)
    import internal.council.weights as weights_mod

    soul = tmp_path / "soul_map.json"
    soul.write_text(json.dumps({"soul_map_state": {"learning_trail": []}, "adversarial_state": {}}))
    monkeypatch.setattr(weights_mod, "SOUL_MAP_PATH", str(soul))
    monkeypatch.setattr(resolver, "_cycle_writes_revoked_safe", lambda: False)

    _write_rows(
        scen,
        [{"id": None, "name": "A", "regime": "bull", "features": {"netuid": 1}, "outcome": None, "metadata": {"prediction_id": "p1"}}],
    )
    pred = {"id": "p1", "name": "A", "netuid": 1, "direction": "up", "predicted_pct": 2.0, "scenario_id": None}
    assert resolver._record_scenario_outcome(pred, 2.5, "hit", True, "quant") == resolver.EffectResult.APPLIED
    assert resolver._record_scenario_outcome(pred, 2.5, "hit", True, "quant") == resolver.EffectResult.APPLIED

    tagged = [
        e
        for e in json.loads(soul.read_text())["soul_map_state"]["learning_trail"]
        if e.get("event_type") == "scenario_tagged"
    ]
    assert len(tagged) == 1


def test_empty_sid_and_empty_pid_do_not_collide_in_trail(monkeypatch, tmp_path):
    _setup_paths(monkeypatch, tmp_path)
    import internal.council.weights as weights_mod

    soul = tmp_path / "soul_map.json"
    soul.write_text(json.dumps({"soul_map_state": {"learning_trail": []}, "adversarial_state": {}}))
    monkeypatch.setattr(weights_mod, "SOUL_MAP_PATH", str(soul))
    monkeypatch.setattr(resolver, "_cycle_writes_revoked_safe", lambda: False)
    monkeypatch.setattr(
        scenario_memory,
        "record_outcome",
        lambda **kw: {"id": "", "name": kw["name"], "regime": kw["regime"], "features": kw["features"], "outcome": kw["outcome"], "metadata": {}},
    )
    p1 = {"id": None, "name": "S1", "netuid": 1, "direction": "up", "predicted_pct": 2.0, "scenario_id": ""}
    p2 = {"id": None, "name": "S2", "netuid": 2, "direction": "up", "predicted_pct": 2.0, "scenario_id": ""}
    assert resolver._record_scenario_outcome(p1, 2.5, "hit", True, "quant") == resolver.EffectResult.APPLIED
    assert resolver._record_scenario_outcome(p2, 2.5, "hit", True, "quant") == resolver.EffectResult.APPLIED

    tagged = [
        e
        for e in json.loads(soul.read_text())["soul_map_state"]["learning_trail"]
        if e.get("event_type") == "scenario_tagged"
    ]
    assert len(tagged) == 2
