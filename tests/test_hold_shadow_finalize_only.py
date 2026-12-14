"""A HOLD shadow row only finalizes. It never queues the pump, on every resolve path."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from internal.council import pick_history, prediction_trace, resolver
from internal.judges import portfolios
from internal.learning import expired_recovery, predictions_store, pump_calibration, trail_events

KEY = ("id", "hold-shadow")
RESOLVE_AT = datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    receipts = str(tmp_path / "receipts.json")
    monkeypatch.setattr(expired_recovery, "LEARNING_EFFECT_RECEIPTS_PATH", receipts, raising=False)
    monkeypatch.setenv("LEARNING_EFFECT_RECEIPTS_PATH", receipts)
    book = tmp_path / "judge_portfolios.json"
    book.write_text("{}")
    monkeypatch.setattr(portfolios, "PORTFOLIOS_PATH", str(book))
    ledger = tmp_path / "predictions.json"
    monkeypatch.setattr(predictions_store, "PREDICTIONS_PATH", str(ledger))
    monkeypatch.setattr(resolver, "PREDICTIONS_PATH", str(ledger))
    monkeypatch.setattr(pump_calibration, "CALIBRATION_PATH", str(tmp_path / "pump_calibration.json"))
    monkeypatch.setattr(prediction_trace, "record_prediction_resolved", lambda *_a, **_k: None)
    monkeypatch.setattr(trail_events, "emit_prediction_resolved", lambda *_a, **_k: None)
    monkeypatch.setattr(pick_history, "finalize_from_prediction", lambda *_a, **_k: None)
    monkeypatch.setattr(resolver, "_cycle_writes_revoked_safe", lambda: False)
    calls = []
    monkeypatch.setattr(pump_calibration, "maybe_adapt_after_resolve", lambda **kw: calls.append(kw))
    return SimpleNamespace(ledger=ledger, pump_calls=calls, calibration=tmp_path / "pump_calibration.json")


def _hold_shadow(**extra):
    row = {
        "id": "hold-shadow", "netuid": 7, "action": "HOLD", "direction": "up", "shadow": True,
        "reference_price": 100.0, "predicted_pct": 0.0, "horizon_hours": 1,
        "resolve_at": RESOLVE_AT.isoformat().replace("+00:00", "Z"),
    }
    row.update(extra)
    return row


def test_inline_resolve_finalizes_a_hold_shadow_without_the_pump(_isolated):
    row = _hold_shadow()

    resolver.resolve_prediction(row, current_price=105.0)

    assert row["status"] == "resolved"
    assert _isolated.pump_calls == []
    assert not _isolated.calibration.exists()
    assert "pump" not in ((row.get("learning_effects") or {}).get("pending") or [])


def test_deferred_resolve_queues_only_finalize_for_a_hold_shadow(_isolated):
    row = _hold_shadow()
    deferral = resolver._LearningDeferral()
    token = resolver._learning_deferral.set(deferral)
    try:
        resolver.resolve_prediction_at_horizon(
            row, now=RESOLVE_AT + timedelta(minutes=1), live_prices={7: 105.0}
        )
    finally:
        resolver._learning_deferral.reset(token)

    assert row["status"] == "resolved"
    queued = [name for _key, name, _effect, _row in deferral.items if _key == KEY]
    assert queued == ["expert", "finalize"]
    assert _isolated.pump_calls == []
    assert not _isolated.calibration.exists()


def test_recovery_sweep_finalizes_a_hold_shadow_without_the_pump(_isolated):
    row = _hold_shadow(
        status="resolved", outcome="hit", correct=True, actual_pct=5.0, resolved_price=105.0,
        resolved_at="2026-07-01T12:01:00Z",
    )
    row["learning_effects"] = {
        "pending": expired_recovery._pending_list(row), "done": [], "indeterminate": [], "live": True,
    }
    assert row["learning_effects"]["pending"] == ["finalize"]
    _isolated.ledger.write_text(json.dumps({"predictions": [], "resolved": [row], "stats": {}}))

    expired_recovery.recover_expired_predictions()

    saved = json.loads(_isolated.ledger.read_text())["resolved"][0]["learning_effects"]
    assert saved["pending"] == []
    assert saved["done"] == ["finalize"]
    assert expired_recovery.has_effect_receipt(KEY, "finalize")
    assert not expired_recovery.has_effect_receipt(KEY, "pump")
    assert _isolated.pump_calls == []
    assert not _isolated.calibration.exists()


def test_a_pump_claim_does_queue_the_pump(_isolated):
    row = {
        "id": "pump-1", "netuid": 28, "pick_source": "pump_lead", "direction": "up", "predicted_pct": 2.0,
        "pump_claim": "ACCUMULATING", "reference_price": 100.0, "horizon_hours": 1,
        "resolve_at": RESOLVE_AT.isoformat().replace("+00:00", "Z"),
    }
    deferral = resolver._LearningDeferral()
    token = resolver._learning_deferral.set(deferral)
    try:
        resolver.resolve_prediction_at_horizon(
            row, now=RESOLVE_AT + timedelta(minutes=1), live_prices={28: 105.0}
        )
    finally:
        resolver._learning_deferral.reset(token)

    assert "pump" in [name for _k, name, _e, _r in deferral.items]
