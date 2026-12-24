"""A HOLD counterfactual (shadow=True) must not open judge paper positions."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from internal.council.replay import rebuild_judge_portfolios_from_stream
from internal.judges import portfolios as jp
from internal.judges import tracker as tr
from internal.learning import prediction_loop as pl
from internal.learning import predictions_store

_DAY = "2026-12-23"
_JUDGES = ("oracle", "echo", "pulse")
_SUBNET = {"netuid": 19, "name": "SN19", "price": 10.0}
_SCORES = {
    "oracle": {"score": 80, "verdict": "BULLISH", "confidence": 0.5},
    "echo": {"score": 78, "verdict": "BULLISH", "confidence": 0.5},
    "pulse": {"score": 76, "verdict": "BULLISH", "confidence": 0.5},
}


def _pick() -> dict:
    return {
        "action": "LONG",
        "netuid": 19,
        "name": "SN19",
        "subnet": dict(_SUBNET),
        "score": 80.0,
        "confidence": 0.5,
        "final_confidence": 0.5,
        "prediction": {"reference_price": 10.0, "predicted_pct": 5.0},
        "signal_impact": {"net_direction": "bullish", "net_predicted_pct": 5.0},
        "audit": {"approved": True},
    }


def _open_positions(portfolio: Path) -> dict:
    data = json.loads(portfolio.read_text(encoding="utf-8"))
    # A judge with no positions may have no key at all (replay rebuilds from {}).
    return {j: list(data.get(j, {}).get("open_positions", [])) for j in _JUDGES}


def _record(predictions: Path, *, shadow: bool) -> None:
    pl.record_pick(
        _pick(),
        dict(_SUBNET),
        horizon_type="day",
        shadow=shadow,
        predictions_path=str(predictions),
        pick_date=_DAY,
    )


@pytest.fixture
def legacy(tmp_path, monkeypatch):
    monkeypatch.setenv("COUNCIL_LEDGER_ENABLED", "off")
    portfolio = tmp_path / "judge_portfolios.json"
    portfolio.write_text(
        json.dumps({j: {"open_positions": [], "closed_positions": [], "summary": {}} for j in _JUDGES}),
        encoding="utf-8",
    )
    predictions = tmp_path / "predictions.json"
    predictions.write_text(
        json.dumps({"predictions": [], "resolved": [], "stats": {}}), encoding="utf-8"
    )
    monkeypatch.setattr(jp, "PORTFOLIOS_PATH", str(portfolio))
    # record_hold_decision has no path argument; keep it off the real data/predictions.json.
    monkeypatch.setattr(predictions_store, "PREDICTIONS_PATH", str(predictions))
    monkeypatch.setattr(pl, "_append_mindmap_trail", lambda *a, **k: None)
    monkeypatch.setattr(pl, "_mirror_pick_to_soul_map", lambda *a, **k: None)
    monkeypatch.setattr(tr, "evaluate_prediction", lambda *a, **k: dict(_SCORES))
    return predictions, portfolio


def test_shadow_pick_opens_no_positions_even_after_replay(legacy):
    predictions, portfolio = legacy
    _record(predictions, shadow=True)
    stream = json.loads(predictions.read_text(encoding="utf-8"))["predictions"]
    assert [row.get("shadow") for row in stream] == [True]
    assert _open_positions(portfolio) == {j: [] for j in _JUDGES}

    rebuild_judge_portfolios_from_stream(stream, portfolios_path=str(portfolio))
    assert _open_positions(portfolio) == {j: [] for j in _JUDGES}


def test_hold_decision_opens_no_judge_positions(legacy):
    predictions, portfolio = legacy
    pl.record_hold_decision(
        candidate=_pick(),
        reason="gate",
        horizon_type="day",
        subnet=dict(_SUBNET),
        pick_date=_DAY,
    )
    stream = json.loads(predictions.read_text(encoding="utf-8"))["predictions"]
    assert [row.get("shadow") for row in stream] == [True]
    assert _open_positions(portfolio) == {j: [] for j in _JUDGES}


def test_counterfactual_row_without_shadow_flag_opens_no_judge_positions(legacy):
    _, portfolio = legacy
    row = {
        "id": "9001",
        "netuid": 19,
        "counterfactual": True,
        "direction": "up",
        "predicted_pct": 5.0,
        "reference_price": 10.0,
        "horizon_type": "day",
        "horizon_hours": 24,
    }
    jp.open_positions_for_prediction(row, dict(_SCORES))
    assert _open_positions(portfolio) == {j: [] for j in _JUDGES}


def test_live_pick_still_opens_one_position_per_judge(legacy):
    predictions, portfolio = legacy
    _record(predictions, shadow=False)
    positions = _open_positions(portfolio)
    assert all(len(positions[j]) == 1 for j in _JUDGES)
