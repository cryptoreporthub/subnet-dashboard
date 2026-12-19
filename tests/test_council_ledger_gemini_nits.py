"""Gemini PR-A follow-ups folded into PR-B (issue #1749 comment 7859279541)."""

from __future__ import annotations

import math

import pytest

import internal.owner_guard as og
from internal.council_ledger.grading import (
    compute_clean_stats,
    compute_expert_rank_ic,
    grade_outcome_pure,
    universe_median_bounds_pure,
)
from internal.council_ledger.store import CouncilLedgerWriter, RetractionError


def _published_scored_rows(netuid: int) -> list:
    return [{"netuid": netuid, "total_score": 1.0, "is_tradable": True}]


@pytest.fixture
def ledger_db(tmp_path, monkeypatch):
    monkeypatch.setenv("OWNER_GUARD_SKIP", "1")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    og.reset_owner_guard_for_tests()
    ok, _ = og.try_acquire_write_owner_lock()
    assert ok
    db = tmp_path / "council.db"
    yield str(db)
    og.reset_owner_guard_for_tests()


def _w(db: str) -> CouncilLedgerWriter:
    return CouncilLedgerWriter(db)


def test_expert_rank_ic_skips_non_finite():
    rows = [
        {"expert": "hype", "expert_score": 1.0, "excess_return": 1.0},
        {"expert": "hype", "expert_score": float("nan"), "excess_return": 2.0},
        {"expert": "hype", "expert_score": 2.0, "excess_return": float("inf")},
        {"expert": "hype", "expert_score": 3.0, "excess_return": 3.0},
    ]
    ic = compute_expert_rank_ic(rows, expert_field="expert")
    assert ic.n == 2
    assert ic.ic == 1.0


def test_universe_median_bounds_skips_non_finite_returns():
    build_rows = [{"netuid": 1, "is_tradable": True}, {"netuid": 2, "is_tradable": True}]
    returns = {1: 1.0, 2: float("nan")}
    low, high = universe_median_bounds_pure(build_rows, returns)
    assert low is not None and high is not None
    assert math.isfinite(low) and math.isfinite(high)


def test_grade_outcome_pure_handles_non_finite_pick_return():
    build_rows = [{"netuid": 1, "is_tradable": True}]
    grade = grade_outcome_pure(
        pick_return=float("nan"),
        build_rows=build_rows,
        returns_by_netuid={1: 0.0},
    )
    assert grade.grade_status == "ungradeable"
    assert grade.return_pct is None
    assert grade.excess_return_low is None
    assert grade.excess_return_high is None
    for val in (
        grade.return_pct,
        grade.excess_return_low,
        grade.excess_return_high,
        grade.universe_median_low,
        grade.universe_median_high,
    ):
        if val is not None:
            assert math.isfinite(val)


def test_model_hold_retract_rejects_successor_netuid(ledger_db):
    day = "2026-12-22"
    w = _w(ledger_db)
    w.commit_published_long(
        attempt_id="mh1",
        pick_date_utc=day,
        as_of="2026-12-22T00:15:00Z",
        netuid=1,
        prediction_id="pred-mh1",
        scored_rows=_published_scored_rows(1),
    )
    with pytest.raises(RetractionError, match="successor_netuid_must_be_none"):
        w.retract_gate_recheck(
            pick_date_utc=day,
            successor_kind="model_hold",
            successor_netuid=99,
            successor_attempt_id="mh2",
            successor_prediction_id=None,
            as_of="2026-12-22T01:00:00Z",
        )
    w.close()


def test_commit_published_long_requires_netuid_in_scored_rows(ledger_db):
    w = _w(ledger_db)
    r = w.commit_published_long(
        attempt_id="nr1",
        pick_date_utc="2026-12-23",
        as_of="2026-12-23T00:15:00Z",
        netuid=5,
        prediction_id="pred-nr1",
        scored_rows=[{"netuid": 6, "total_score": 1.0, "is_tradable": True}],
    )
    assert r.ok is False
    assert r.error == "netuid_not_in_scored_rows"
    w.close()


def test_retract_successor_netuid_must_be_in_scored_rows(ledger_db):
    day = "2026-12-24"
    w = _w(ledger_db)
    w.commit_published_long(
        attempt_id="rs1",
        pick_date_utc=day,
        as_of="2026-12-24T00:15:00Z",
        netuid=1,
        prediction_id="pred-rs1",
        scored_rows=_published_scored_rows(1),
    )
    with pytest.raises(RetractionError, match="netuid_not_in_scored_rows"):
        w.retract_gate_recheck(
            pick_date_utc=day,
            successor_kind="published_long",
            successor_netuid=2,
            successor_attempt_id="rs2",
            successor_prediction_id="pred-rs2",
            as_of="2026-12-24T01:00:00Z",
            successor_scored_rows=[{"netuid": 3, "total_score": 1.0, "is_tradable": True}],
        )
    w.close()


def test_clean_stats_excludes_price_unit_mismatch_pending():
    stats = compute_clean_stats(
        {
            "predictions": [
                {
                    "shadow": False,
                    "pick_source": "council",
                    "retirement_reason": "price_unit_mismatch",
                }
            ],
            "resolved": [],
        }
    )
    assert stats["clean_pending"] == 0


def test_successor_prediction_id_trimmed_on_insert(ledger_db):
    day = "2026-12-25"
    w = _w(ledger_db)
    w.commit_published_long(
        attempt_id="trim1",
        pick_date_utc=day,
        as_of="2026-12-25T00:15:00Z",
        netuid=1,
        prediction_id="pred-trim1",
        scored_rows=_published_scored_rows(1),
    )
    w.retract_gate_recheck(
        pick_date_utc=day,
        successor_kind="published_long",
        successor_netuid=2,
        successor_attempt_id="trim2",
        successor_prediction_id="  pred-trim2  ",
        as_of="2026-12-25T01:00:00Z",
        successor_scored_rows=_published_scored_rows(2),
    )
    import sqlite3

    row = sqlite3.connect(ledger_db).execute(
        "SELECT prediction_id FROM predictions WHERE prediction_id LIKE 'pred-trim2%'"
    ).fetchone()
    assert row and row[0] == "pred-trim2"
    w.close()