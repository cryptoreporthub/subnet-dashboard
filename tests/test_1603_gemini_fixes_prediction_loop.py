"""#1603 Gemini fixes: judge reconcile id handling and row isolation (items 1-3)."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from internal.judges import portfolios, postmortems
from internal.learning import prediction_loop as pl

JUDGES = ("oracle", "echo", "pulse")
SCORES = {name: {"confidence": 0.6} for name in JUDGES}


@pytest.fixture(autouse=True)
def _tmp_data(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()


def _open_ids(judge):
    obs = portfolios.observe_portfolios()
    if obs["kind"] != "readable":
        return []
    return [p.get("id") for p in obs["data"][judge].get("open_positions") or []]


def _closed_ids(judge):
    obs = portfolios.observe_portfolios()
    return [p.get("id") for p in obs["data"][judge].get("closed_positions") or []]


def _resolved_row(pred_id, actual_pct=-2.0):
    return {
        "id": pred_id, "status": "resolved", "outcome": "miss", "correct": False,
        "actual_pct": actual_pct, "netuid": 1, "name": "A", "direction": "up",
        "created_at": "2026-07-01T10:00:00Z",
    }


def _write_ledger(tmp_path, *, predictions=(), resolved=()):
    path = tmp_path / "predictions.json"
    path.write_text(json.dumps({"predictions": list(predictions), "resolved": list(resolved)}), encoding="utf-8")
    return str(path)


def _pending_council_row(pred_id):
    return {
        "id": pred_id, "pick_source": "council", "status": "pending", "netuid": 3, "name": "C",
        "direction": "up", "reference_price": 1.0, "horizon_hours": 4,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "judge_scores_at_creation": dict(SCORES),
    }


@pytest.mark.parametrize("raw_id", [42, " 43 "], ids=["int", "whitespace"])
def test_reconcile_closes_position_for_non_canonical_resolved_id(tmp_path, raw_id):
    portfolios.open_positions_for_prediction({"id": str(raw_id).strip(), "netuid": 1}, SCORES)
    assert _open_ids("oracle") == [str(raw_id).strip()]
    ledger = _write_ledger(tmp_path, resolved=[_resolved_row(raw_id)])

    reconciled = pl.reconcile_judge_positions(predictions_path=ledger)

    assert reconciled == 1
    for judge in JUDGES:
        assert _open_ids(judge) == []
        assert _closed_ids(judge) == [str(raw_id).strip()]


@pytest.mark.parametrize("raw_id", [42, " 43 "], ids=["int", "whitespace"])
def test_retry_postmortems_matches_non_canonical_resolved_id(monkeypatch, raw_id):
    canonical = str(raw_id).strip()
    observation = {
        "kind": "readable",
        "data": {"oracle": {"closed_positions": [{"id": canonical}]}},
        "error": None,
    }
    data = {"predictions": [], "resolved": [_resolved_row(raw_id)]}
    written = []
    monkeypatch.setattr(postmortems, "list_for_judge", lambda judge: [])
    monkeypatch.setattr(postmortems, "record", lambda judge, row, **_kw: written.append(judge))

    assert pl.retry_pending_postmortems(data["resolved"], observation) == 1
    assert written == ["oracle"]


def test_retry_postmortems_skips_existing_non_canonical_postmortem(monkeypatch):
    observation = {
        "kind": "readable",
        "data": {"oracle": {"closed_positions": [{"id": "42"}]}},
        "error": None,
    }
    data = {"predictions": [], "resolved": [_resolved_row(42)]}
    written = []
    monkeypatch.setattr(postmortems, "list_for_judge", lambda judge: [{"prediction_id": 42}])
    monkeypatch.setattr(postmortems, "record", lambda judge, row, **_kw: written.append(judge))

    assert pl.retry_pending_postmortems(data["resolved"], observation) == 0
    assert written == []


@pytest.mark.parametrize("blank", ["   ", "", True], ids=["spaces", "empty", "bool"])
def test_reconcile_opens_no_position_for_unidentifiable_id(tmp_path, blank):
    ledger = _write_ledger(tmp_path, predictions=[_pending_council_row(blank)])

    for _ in range(3):
        pl.reconcile_judge_positions(predictions_path=ledger)

    for judge in JUDGES:
        assert _open_ids(judge) == []


def test_reconcile_row_failure_does_not_starve_later_rows_or_postmortems(tmp_path, monkeypatch):
    for pred_id in ("bad", "good"):
        portfolios.open_positions_for_prediction({"id": pred_id, "netuid": 1}, SCORES)
    ledger = _write_ledger(
        tmp_path, resolved=[_resolved_row("bad", actual_pct="not-a-number"), _resolved_row("good")]
    )
    retried = []
    real_retry = pl.retry_pending_postmortems
    monkeypatch.setattr(
        pl, "retry_pending_postmortems", lambda *a, **k: retried.append(1) or real_retry(*a, **k)
    )
    monkeypatch.setattr(postmortems, "list_for_judge", lambda judge: [])
    monkeypatch.setattr(postmortems, "record", lambda *_a, **_k: None)

    reconciled = pl.reconcile_judge_positions(predictions_path=ledger)

    assert reconciled == 1
    assert retried == [1]
    for judge in JUDGES:
        assert _closed_ids(judge) == ["good"]
        assert _open_ids(judge) == ["bad"]


def test_reconcile_systemic_failure_still_propagates(tmp_path, monkeypatch):
    portfolios.open_positions_for_prediction({"id": "p1", "netuid": 1}, SCORES)
    ledger = _write_ledger(tmp_path, resolved=[_resolved_row("p1")])

    def unreadable(*_a, **_k):
        raise portfolios.PortfolioUnreadable("book unreadable")

    monkeypatch.setattr("internal.judges.tracker.on_prediction_resolved", unreadable)

    with pytest.raises(portfolios.PortfolioUnreadable):
        pl.reconcile_judge_positions(predictions_path=ledger)
