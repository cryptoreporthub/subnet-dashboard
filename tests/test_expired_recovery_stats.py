"""Marker writes on the ledger must leave the resolver's stats block exactly as it was."""

from __future__ import annotations

import json

import pytest

from internal.council import resolver
from internal.judges import portfolios
from internal.learning import expired_recovery, predictions_store

KEY = ("id", "c1")


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    path = tmp_path / "predictions.json"
    monkeypatch.setattr(predictions_store, "PREDICTIONS_PATH", str(path))
    receipts = tmp_path / "receipts.json"
    monkeypatch.setattr(expired_recovery, "LEARNING_EFFECT_RECEIPTS_PATH", str(receipts), raising=False)
    monkeypatch.setenv("LEARNING_EFFECT_RECEIPTS_PATH", str(receipts))
    book = tmp_path / "judge_portfolios.json"
    book.write_text("{}")
    monkeypatch.setattr(portfolios, "PORTFOLIOS_PATH", str(book))
    data = {
        "predictions": [],
        "resolved": [
            {"id": "c1", "netuid": 7, "status": "resolved", "outcome": "hit", "correct": True,
             "learning_effects": {"pending": ["expert"], "done": [], "indeterminate": []}},
            {"id": "p1", "netuid": 8, "status": "resolved", "outcome": "miss", "correct": False,
             "pick_source": "pump_lead"},
            {"id": "e1", "netuid": 9, "status": "expired", "outcome": "expired", "correct": None},
        ],
    }
    data["stats"] = resolver._compute_stats(data)
    path.write_text(json.dumps(data))
    return path, data["stats"]


def _stats(path):
    return json.loads(path.read_text())["stats"]


def test_stats_baseline_excludes_pump_lead(ledger):
    _, expected = ledger
    assert expected["accuracy"] == 1.0
    assert len(expected) > 4


def test_move_effects_on_ledger_keeps_resolver_stats(ledger):
    path, expected = ledger
    expired_recovery.move_effects_on_ledger([(KEY, "expert")])
    assert json.loads(path.read_text())["resolved"][0]["learning_effects"]["done"] == ["expert"]
    assert _stats(path) == expected


def test_move_effect_on_ledger_keeps_resolver_stats(ledger):
    path, expected = ledger
    row = json.loads(path.read_text())["resolved"][0]
    expired_recovery._move_effect_on_ledger(row, "expert")
    assert json.loads(path.read_text())["resolved"][0]["learning_effects"]["done"] == ["expert"]
    assert _stats(path) == expected


def test_mark_effect_indeterminate_keeps_resolver_stats(ledger):
    path, expected = ledger
    row = json.loads(path.read_text())["resolved"][0]
    expired_recovery._mark_effect_indeterminate(row, "expert")
    assert json.loads(path.read_text())["resolved"][0]["learning_effects"]["indeterminate"] == ["expert"]
    assert _stats(path) == expected


def test_recover_expired_predictions_writes_resolver_stats(ledger, monkeypatch):
    from internal.council import price_reference

    path, _ = ledger
    data = json.loads(path.read_text())
    data["resolved"].append({
        "id": "x1", "netuid": 7, "status": "expired", "outcome": "expired", "correct": None,
        "direction": "up", "reference_price": 100.0, "predicted_pct": 5.0,
        "resolve_at": "2026-07-01T12:00:00Z",
    })
    path.write_text(json.dumps(data))
    monkeypatch.setattr(price_reference, "price_at_resolve_at",
                        lambda *a, **k: ("ok", 110.0, {"price_source": "hourly"}))
    monkeypatch.setattr(resolver, "_stamp_and_nudge_expert", lambda *a, **k: ("quant", False))
    monkeypatch.setattr(resolver, "_stamp_expert_attribution", lambda *a, **k: ("quant", "existing"), raising=False)
    monkeypatch.setattr(resolver, "_nudge_attributed_expert", lambda *a, **k: None, raising=False)
    monkeypatch.setattr(resolver, "_ensure_subnet_snapshot", lambda *a, **k: None)
    monkeypatch.setattr(resolver, "_skip_council_learning", lambda *a, **k: True)

    result = expired_recovery.recover_expired_predictions()

    saved = json.loads(path.read_text())
    assert result["recovered"] == 1
    assert saved["stats"] == resolver._compute_stats(saved)
    assert saved["stats"]["correct"] == 2
