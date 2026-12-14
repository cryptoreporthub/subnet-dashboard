"""A HOLD counterfactual shadow finalizes but never calibrates the pump desk."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from internal.council import resolver
from internal.learning import expired_recovery, predictions_store, pump_calibration


def _due_row(**extra):
    now = datetime.now(timezone.utc)
    row = {
        "id": "shadow-1",
        "netuid": 7,
        "status": "pending",
        "horizon_type": "hour",
        "direction": "long",
        "expert": "oracle",
        "reference_price": 10.0,
        "predicted_pct": 5.0,
        "predicted_at": (now - timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
        "resolve_at": (now - timedelta(seconds=60)).isoformat().replace("+00:00", "Z"),
    }
    row.update(extra)
    return row


def test_graded_hold_shadow_row_queues_and_runs_no_pump_effect(tmp_path, monkeypatch):
    ledger = tmp_path / "predictions.json"
    ledger.write_text(json.dumps({"predictions": [_due_row(shadow=True)], "resolved": [], "stats": {}}))
    monkeypatch.setattr(resolver, "PREDICTIONS_PATH", str(ledger))
    monkeypatch.setattr(predictions_store, "PREDICTIONS_PATH", str(ledger))
    monkeypatch.setattr(resolver, "fetch_prices", lambda _subnets=None: {})
    monkeypatch.setattr(resolver, "hydrate_candles_for_netuid", lambda *_a, **_kw: False)
    monkeypatch.setattr(resolver, "_cycle_writes_revoked_safe", lambda: False)
    monkeypatch.setattr(
        resolver,
        "lookup_horizon_price",
        lambda *_a, **_kw: ("ok", 12.0, {"price_source": "t", "price_lag_seconds": 0}),
    )
    monkeypatch.setenv("LEARNING_EFFECT_RECEIPTS_PATH", str(tmp_path / "receipts.json"))
    monkeypatch.setattr(resolver, "on_prediction_resolved", lambda *_a, **_k: {})
    calibrated = []
    monkeypatch.setattr(pump_calibration, "maybe_adapt_after_resolve", lambda **kw: calibrated.append(kw))

    resolver._resolve_due_predictions(subnets=[])

    effects = json.loads(ledger.read_text())["resolved"][0]["learning_effects"]
    assert "pump" not in effects["pending"] + effects["done"]
    assert "finalize" in effects["done"]
    assert calibrated == []


def test_recovery_pending_list_gives_a_shadow_only_finalize():
    assert expired_recovery._pending_list({"id": "s", "shadow": True}) == ["finalize"]
    assert expired_recovery._pending_list({"id": "s", "counterfactual": True}) == ["finalize"]
    assert expired_recovery._pending_list({"id": "p", "pick_source": "pump_lead"}) == ["finalize", "pump"]
