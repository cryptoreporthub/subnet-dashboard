"""PR-A pure grading + outcomes (tests 10-14, 14h-14k)."""

from __future__ import annotations

import copy
import random

import pytest

from internal.council_ledger.grading import (
    compute_clean_stats,
    compute_expert_rank_ic,
    grade_outcome_pure,
    select_exit_candle,
    universe_median_bounds_pure,
    validate_entry_price,
)
from internal.council_ledger.store import CouncilLedgerWriter
from internal.learning.predictions_store import update_stats

import internal.owner_guard as og



def _published_scored_rows(netuid: int) -> list:
    return [{"netuid": netuid, "total_score": 1.0, "is_tradable": True}]


@pytest.fixture
def ledger_db(tmp_path, monkeypatch):
    monkeypatch.setenv("OWNER_GUARD_SKIP", "1")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    og.reset_owner_guard_for_tests()
    ok, _ = og.try_acquire_write_owner_lock()
    assert ok
    yield str(tmp_path / "council.db")
    og.reset_owner_guard_for_tests()


def test_exit_price_never_before_resolve_at():
    resolve_at = "2026-12-01T12:00:00Z"
    candles = [
        {"ts": "2026-12-01T11:55:00Z", "price": 1.0, "source": "live"},
        {"ts": "2026-12-01T12:10:00Z", "price": 1.1, "source": "live"},
        {"ts": "2026-12-01T12:30:00Z", "price": 1.2, "source": "live"},
    ]
    early, _ = select_exit_candle(
        [{"ts": "2026-12-01T11:55:00Z", "price": 1.0, "source": "live"}], resolve_at
    )
    assert early is None
    chosen, reason = select_exit_candle(candles, resolve_at)
    assert chosen and chosen["ts"] == "2026-12-01T12:10:00Z"
    assert reason is None
    none, reason2 = select_exit_candle([], resolve_at)
    assert none is None and reason2 == "no_exit_in_window"
    derived, reason3 = select_exit_candle(
        [{"ts": "2026-12-01T12:05:00Z", "price": 1.0, "source": "taomarketcap_derived"}],
        resolve_at,
    )
    assert derived is None and reason3 == "derived_candle_source"


def test_entry_price_after_as_of_ungradeable():
    ok, lag, reason = validate_entry_price("2026-12-01T00:10:00Z", "2026-12-01T00:15:00Z")
    assert ok is True
    assert lag == 300.0
    ok2, lag2, reason2 = validate_entry_price("2026-12-01T00:20:00Z", "2026-12-01T00:15:00Z")
    assert ok2 is False
    assert lag2 == 300.0
    assert reason2 == "entry_after_as_of"


def test_clean_stats_legacy_keys_match_update_stats():
    random.seed(1743)
    data = {"predictions": [], "resolved": []}
    for i in range(120):
        data["predictions"].append({"netuid": i, "pick_source": "council"})
    for i in range(80):
        shadow = i % 7 == 0
        duplicate = i % 11 == 0
        ung = i % 13 == 0
        row = {
            "netuid": i,
            "correct": (i % 3 != 0) if not ung else None,
            "shadow": shadow,
            "pick_source": "council",
        }
        if duplicate:
            row["outcome"] = "duplicate"
        elif ung:
            row["outcome"] = "ungradeable"
        else:
            row["outcome"] = "hit" if row["correct"] else "miss"
        data["resolved"].append(row)
    data["resolved"].append(
        {
            "netuid": 9001,
            "correct": True,
            "outcome": "hit",
            "pick_source": "council",
            "price_source": "vwap",
            "created_at": "2026-08-10T12:00:00Z",
            "reference_price": 0.01,
            "resolved_price": 0.012,
        }
    )
    data["resolved"].append(
        {
            "netuid": 9002,
            "correct": True,
            "outcome": "hit",
            "pick_source": "council",
            "reference_price": 0.003,
            "resolved_price": 0.63,
            "retirement_reason": "price_unit_mismatch",
        }
    )
    legacy = copy.deepcopy(data)
    update_stats(legacy)
    stats = compute_clean_stats(data)
    for key in ("correct", "wrong", "pending", "total", "accuracy"):
        assert stats[key] == legacy["stats"][key]
    assert stats["clean_correct"] <= stats["correct"]
    assert stats["ungradeable_pick_days"] >= 1
    legacy_eligible = stats["correct"] + stats["wrong"]
    clean_eligible = stats["clean_correct"] + stats["clean_wrong"]
    assert clean_eligible < legacy_eligible


def test_clean_stats_excludes_shadow_pump_and_row_kinds():
    stats = compute_clean_stats(
        {
            "predictions": [
                {"shadow": False, "pick_source": "council", "row_kind": "retracted_long"},
                {"shadow": False, "pick_source": "council", "row_kind": "hold_shadow"},
                {"shadow": False, "pick_source": "council", "row_kind": "pump_desk"},
            ],
            "resolved": [
                {"outcome": "expired", "shadow": True, "pick_source": "council"},
                {"outcome": "expired", "counterfactual": True, "pick_source": "council"},
                {"outcome": "expired", "pick_source": "pump_lead"},
                {"outcome": "ungradeable", "counterfactual": True, "pick_source": "council"},
                {"outcome": "ungradeable", "pick_source": "pump_lead"},
            ],
        }
    )
    assert stats["clean_total"] == 0
    assert stats["clean_pending"] == 0
    assert stats["ungradeable_pick_days"] == 0


def test_clean_stats_excludes_counterfactual_pending():
    stats = compute_clean_stats(
        {
            "predictions": [
                {"shadow": False, "pick_source": "council"},
                {"counterfactual": True, "pick_source": "council"},
            ],
            "resolved": [],
        }
    )
    assert stats["clean_pending"] == 1
    assert stats["pending"] == 1


def test_expert_rank_ic_spearman():
    rows = [
        {"expert": "hype", "expert_score": 1.0, "excess_return": 2.0},
        {"expert": "hype", "expert_score": 2.0, "excess_return": 4.0},
        {"expert": "hype", "expert_score": 3.0, "excess_return": 6.0},
        {"expert": "hype", "expert_score": 4.0, "excess_return": 8.0},
    ]
    ic = compute_expert_rank_ic(rows, expert_field="expert")
    assert ic.expert == "hype"
    assert ic.n == 4
    assert ic.ic == 1.0


def test_outcomes_versioned(ledger_db):
    w = CouncilLedgerWriter(ledger_db)
    day = "2026-12-20"
    res = w.commit_published_long(
        attempt_id="o1",
        pick_date_utc=day,
        as_of="2026-12-20T00:15:00Z",
        netuid=1,
        prediction_id="pred-o1",
    scored_rows=_published_scored_rows(1),
    )
    build_id = res.decision.build_id
    w.insert_outcome(
        build_id=build_id,
        pick_date_utc=day,
        netuid=1,
        horizon_days=1,
        rule_version=1,
        row_kind="published",
        grade_status="hit",
        return_pct=1.0,
        universe_median_low=0.0,
        universe_median_high=0.0,
    )
    w.insert_outcome(
        build_id=build_id,
        pick_date_utc=day,
        netuid=1,
        horizon_days=1,
        rule_version=2,
        row_kind="published",
        grade_status="miss",
        return_pct=-1.0,
        universe_median_low=0.0,
        universe_median_high=0.0,
    )
    w.close()
    import sqlite3

    conn = sqlite3.connect(ledger_db)
    v1 = conn.execute(
        """
        SELECT grade_status, return_pct FROM daily_outcomes
        WHERE build_id=? AND rule_version=1
        """,
        (build_id,),
    ).fetchone()
    v2 = conn.execute(
        """
        SELECT grade_status FROM daily_outcomes WHERE build_id=? AND rule_version=2
        """,
        (build_id,),
    ).fetchone()
    assert v1[0] == "hit" and v1[1] == 1.0
    assert v2[0] == "miss"


def _tradable_rows(n: int, tradable_netuids):
    return [{"netuid": i, "is_tradable": i in tradable_netuids} for i in range(1, n + 1)]


def test_tradable_frozen_at_build():
    rows = _tradable_rows(3, {1, 2, 3})
    returns = {1: -5.0, 2: -4.0, 3: None}
    low, high = universe_median_bounds_pure(rows, returns)
    assert low == -5.0
    assert high == -4.0


def test_nan_and_none_returns_treated_as_missing_exits():
    rows = _tradable_rows(3, {1, 2, 3})
    returns = {1: float("nan"), 2: 2.0, 3: None}
    low, high = universe_median_bounds_pure(rows, returns)
    # Only netuid 2 has a finite exit; 1 (NaN) and 3 (None) fill missing slots at -100 / max_obs.
    assert low == -100.0
    assert high == 2.0
    from internal.council_ledger.grading import _finite_or_none

    assert _finite_or_none(float("nan")) is None
    priced_finite = sum(1 for n in (1, 2, 3) if _finite_or_none(returns.get(n)) is not None)
    assert priced_finite == 1
    grade = grade_outcome_pure(
        pick_return=2.0,
        build_rows=rows,
        returns_by_netuid=returns,
        coverage_threshold=0.8,
    )
    assert grade.grade_status == "ungradeable"
    assert grade.ungradeable_reason == "below_coverage_threshold"


def test_nan_majority_below_coverage_threshold():
    rows = _tradable_rows(5, {1, 2, 3, 4, 5})
    nan = float("nan")
    returns = {1: nan, 2: nan, 3: nan, 4: nan, 5: 5.0}
    grade = grade_outcome_pure(
        pick_return=5.0,
        build_rows=rows,
        returns_by_netuid=returns,
        coverage_threshold=0.8,
    )
    assert grade.grade_status == "ungradeable"
    assert grade.ungradeable_reason == "below_coverage_threshold"


def test_low_coverage_day_excluded_and_counted():
    rows = _tradable_rows(10, set(range(1, 11)))
    returns = {i: float(i - 5) for i in range(1, 6)}
    grade = grade_outcome_pure(
        pick_return=1.0,
        build_rows=rows,
        returns_by_netuid=returns,
        coverage_threshold=0.8,
    )
    assert grade.grade_status == "ungradeable"
    assert grade.ungradeable_reason == "below_coverage_threshold"


def test_missing_exit_grade_bounds():
    rows = _tradable_rows(10, set(range(1, 11)))
    observed = [-3.0, -2.0, -1.0, 0.0, 0.0, 1.0, 2.0, 3.0]
    returns = {i: observed[i - 1] for i in range(1, 9)}
    undet = grade_outcome_pure(
        pick_return=-0.25,
        build_rows=rows,
        returns_by_netuid=returns,
        coverage_threshold=0.8,
    )
    assert undet.grade_status == "undetermined"
    full = {i: float(i - 5) for i in range(1, 11)}
    plain = grade_outcome_pure(
        pick_return=-0.25,
        build_rows=rows,
        returns_by_netuid=full,
        coverage_threshold=0.8,
    )
    assert plain.universe_median_low == plain.universe_median_high
    hit = grade_outcome_pure(
        pick_return=10.0,
        build_rows=rows,
        returns_by_netuid=returns,
        coverage_threshold=0.8,
    )
    assert hit.grade_status == "hit"
    stats = compute_clean_stats(
        {
            "predictions": [],
            "resolved": [{"outcome": "ungradeable", "correct": None, "shadow": False}],
        }
    )
    assert stats["ungradeable_pick_days"] == 1
