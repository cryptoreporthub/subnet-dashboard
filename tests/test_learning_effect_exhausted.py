"""A finalize that keeps failing is capped: after five real FAILED attempts it moves to exhausted.

PR #1604 unit 0. No receipt is written for an exhausted effect.
"""

from __future__ import annotations

import json

import pytest

from internal.council import pick_history, prediction_trace, resolver
from internal.judges import portfolios, tracker
from internal.learning import expired_recovery, predictions_store, trail_events

KEY = ("id", "r1")


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    receipts = tmp_path / "learning_effect_receipts.json"
    monkeypatch.setattr(expired_recovery, "LEARNING_EFFECT_RECEIPTS_PATH", str(receipts), raising=False)
    monkeypatch.setenv("LEARNING_EFFECT_RECEIPTS_PATH", str(receipts))
    book = tmp_path / "judge_portfolios.json"
    book.write_text(json.dumps({"oracle": {"open_positions": [], "closed_positions": [{"id": "r1", "netuid": 7}]}}))
    monkeypatch.setattr(portfolios, "PORTFOLIOS_PATH", str(book))
    path = tmp_path / "predictions.json"
    monkeypatch.setattr(predictions_store, "PREDICTIONS_PATH", str(path))
    monkeypatch.setattr(resolver, "PREDICTIONS_PATH", str(path))
    monkeypatch.setattr(prediction_trace, "record_prediction_resolved", lambda *_a, **_k: None)
    monkeypatch.setattr(trail_events, "emit_prediction_resolved", lambda *_a, **_k: None)
    monkeypatch.setattr(pick_history, "finalize_from_prediction", lambda *_a, **_k: None)
    monkeypatch.setattr(tracker, "all_judges", lambda: [])
    return path, receipts


def test_five_failed_finalize_attempts_exhaust_the_effect_without_a_receipt(ledger, monkeypatch):
    path, receipts = ledger
    row = {
        "id": "r1", "netuid": 7, "status": "resolved", "outcome": "hit", "correct": True,
        "actual_pct": 3.0, "resolved_price": 103.0, "resolved_at": "2026-07-01T12:00:00Z",
        "reference_price": 100.0, "predicted_pct": 5.0, "direction": "up", "expert": "quant",
        "learning_effects": {"pending": ["finalize"], "done": [], "indeterminate": [], "live": True, "judge_nudge": True},
    }
    path.write_text(json.dumps({"predictions": [], "resolved": [row], "stats": {}}))

    def judge_sink_fails(*_a, **_k):
        raise RuntimeError("judge sink down")

    monkeypatch.setattr(resolver, "on_prediction_resolved", judge_sink_fails)

    for _ in range(5):
        expired_recovery.recover_expired_predictions()

    effects = json.loads(path.read_text())["resolved"][0]["learning_effects"]
    receipt_keys = list(json.loads(receipts.read_text())) if receipts.exists() else []
    assert {
        "pending": effects.get("pending"),
        "exhausted": effects.get("exhausted"),
        "attempts": effects.get("attempts"),
        "finalize_receipts": [k for k in receipt_keys if "finalize" in k],
    } == {
        "pending": [],
        "exhausted": ["finalize"],
        "attempts": {"finalize": 5},
        "finalize_receipts": [],
    }
