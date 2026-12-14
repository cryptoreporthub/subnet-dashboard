"""Round-3 inline resolve_prediction: only pump claims calibrate, failed effects stay pending."""

from __future__ import annotations

import json

import pytest

from internal.council import pick_history, prediction_trace, resolver
from internal.council.weights import SoulMapWriteRefused
from internal.judges import portfolios
from internal.learning import expired_recovery, pump_calibration, predictions_store, trail_events


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(expired_recovery, "LEARNING_EFFECT_RECEIPTS_PATH", str(tmp_path / "receipts.json"), raising=False)
    monkeypatch.setenv("LEARNING_EFFECT_RECEIPTS_PATH", str(tmp_path / "receipts.json"))
    book = tmp_path / "judge_portfolios.json"
    book.write_text("{}")
    monkeypatch.setattr(portfolios, "PORTFOLIOS_PATH", str(book))
    ledger = str(tmp_path / "predictions.json")
    monkeypatch.setattr(predictions_store, "PREDICTIONS_PATH", ledger)
    monkeypatch.setattr(resolver, "PREDICTIONS_PATH", ledger)
    monkeypatch.setattr(pump_calibration, "CALIBRATION_PATH", str(tmp_path / "pump_calibration.json"))
    monkeypatch.setattr(prediction_trace, "record_prediction_resolved", lambda *_a, **_k: None)
    monkeypatch.setattr(trail_events, "emit_prediction_resolved", lambda *_a, **_k: None)
    monkeypatch.setattr(pick_history, "finalize_from_prediction", lambda *_a, **_k: None)
    monkeypatch.setattr(resolver, "_cycle_writes_revoked_safe", lambda: False)


def _refuse(*_a, **_k):
    raise SoulMapWriteRefused("refused")


def test_bug3_shadow_hold_row_does_not_calibrate_the_pump(monkeypatch):
    calls = []
    monkeypatch.setattr(pump_calibration, "maybe_adapt_after_resolve", lambda **kw: calls.append(kw))
    row = {"id": "bug3-shadow", "netuid": 7, "action": "HOLD", "direction": "up", "shadow": True, "reference_price": 1.0}

    resolver.resolve_prediction(row, current_price=1.05)

    assert calls == []
    assert not (row.get("learning_effects") or {}).get("pending")


def test_bug3_pump_claim_still_calibrates_the_pump(monkeypatch):
    calls = []
    monkeypatch.setattr(pump_calibration, "maybe_adapt_after_resolve", lambda **kw: calls.append(kw))
    row = {
        "id": "pump-1", "netuid": 28, "pick_source": "pump_lead", "direction": "up", "predicted_pct": 2.0,
        "pump_claim": "ACCUMULATING", "reference_price": 1.0,
    }

    resolver.resolve_prediction(row, current_price=1.05)

    assert len(calls) == 1


def test_q8_failed_pump_calibration_on_a_pump_claim_is_pending(monkeypatch):
    def boom(**_kw):
        raise OSError("cal fail")

    monkeypatch.setattr(pump_calibration, "maybe_adapt_after_resolve", boom)
    row = {
        "id": "pump-2", "netuid": 28, "pick_source": "pump_lead", "direction": "up", "predicted_pct": 2.0,
        "pump_claim": "ACCUMULATING", "reference_price": 1.0,
    }

    resolver.resolve_prediction(row, current_price=1.05)

    assert row["learning_effects"]["pending"] == ["pump"]


def test_q8_all_failing_effects_are_stamped_pending_not_dropped(monkeypatch):
    monkeypatch.setattr(resolver, "_nudge_weights", _refuse)
    monkeypatch.setattr(resolver, "nudge_impact_strength", _refuse)
    monkeypatch.setattr(resolver, "nudge_signal_weight", _refuse)
    row = {
        "id": "q8-1",
        "netuid": 1,
        "direction": "up",
        "predicted_pct": 2.0,
        "reference_price": 10.0,
        "horizon_type": "hour",
        "pick_source": "council",
        "signal_impact": {"impacts": [{"signal_type": "hot", "magnitude_pct": 4.0, "learned_weight": 1.0}]},
        "signal_contributions": {"rsi": {"score": 0.9}},
        "active_signals": ["rsi"],
    }

    resolver.resolve_prediction(row, current_price=10.4)

    effects = row.get("learning_effects")
    assert effects is not None, "failed effects were dropped"
    assert {"impact", "signal"} <= set(effects["pending"])
