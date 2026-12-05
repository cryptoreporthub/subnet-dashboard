"""The scenario effect replays with the indicator signals the row was graded with."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from internal.council import pick_history, prediction_trace, resolver, scenario_memory
from internal.judges import portfolios
from internal.learning import expired_recovery, predictions_store, trail_events


def test_replay_after_a_crash_before_learning_records_the_grade_time_signals(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    ledger = tmp_path / "predictions.json"
    now = datetime.now(timezone.utc)
    row = {
        "id": "crash-1",
        "netuid": 7,
        "status": "pending",
        "horizon_type": "hour",
        "direction": "long",
        "expert": "oracle",
        "name": "Seven",
        "reference_price": 10.0,
        "predicted_pct": 5.0,
        "predicted_at": (now - timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
        "resolve_at": (now - timedelta(seconds=60)).isoformat().replace("+00:00", "Z"),
    }
    ledger.write_text(json.dumps({"predictions": [row], "resolved": [], "stats": {}}))
    book = tmp_path / "judge_portfolios.json"
    book.write_text("{}")
    monkeypatch.setattr(portfolios, "PORTFOLIOS_PATH", str(book))
    monkeypatch.setattr(resolver, "PREDICTIONS_PATH", str(ledger))
    monkeypatch.setattr(predictions_store, "PREDICTIONS_PATH", str(ledger))
    receipts = tmp_path / "receipts.json"
    monkeypatch.setattr(expired_recovery, "LEARNING_EFFECT_RECEIPTS_PATH", str(receipts), raising=False)
    monkeypatch.setenv("LEARNING_EFFECT_RECEIPTS_PATH", str(receipts))
    monkeypatch.setattr(resolver, "fetch_prices", lambda _subnets=None: {})
    monkeypatch.setattr(resolver, "hydrate_candles_for_netuid", lambda *_a, **_kw: False)
    monkeypatch.setattr(resolver, "_cycle_writes_revoked_safe", lambda: False)
    monkeypatch.setattr(
        resolver,
        "lookup_horizon_price",
        lambda *_a, **_kw: ("ok", 12.0, {"price_source": "t", "price_lag_seconds": 0}),
    )
    monkeypatch.setattr(
        resolver, "_scenario_signals_for_subnet", lambda _s: {"rsi": "oversold", "volume": "spike"}
    )
    for name in ("_nudge_attributed_expert", "_nudge_impact_strength", "_nudge_signal_weights"):
        monkeypatch.setattr(resolver, name, lambda *_a, **_k: None)
    monkeypatch.setattr(resolver, "on_prediction_resolved", lambda *_a, **_k: {})
    monkeypatch.setattr(prediction_trace, "record_prediction_resolved", lambda *_a, **_k: None)
    monkeypatch.setattr(trail_events, "emit_prediction_resolved", lambda *_a, **_k: None)
    monkeypatch.setattr(pick_history, "finalize_from_prediction", lambda *_a, **_k: None)
    seen = []
    monkeypatch.setattr(
        scenario_memory, "record_outcome", lambda **kw: seen.append(kw["features"]) or {}
    )

    # The process dies after the ledger save and before any learning runs.
    monkeypatch.setattr(resolver, "_flush_deferred_learning", lambda *_a, **_k: None)
    resolver._resolve_due_predictions(subnets=[{"netuid": 7}])
    assert seen == []
    saved = json.loads(ledger.read_text())["resolved"][0]
    assert "scenario" in saved["learning_effects"]["pending"]
    assert "_rsi_signal" not in saved

    result = expired_recovery.recover_expired_predictions()

    assert result["ok"] is True
    assert len(seen) == 1
    assert (seen[0].get("rsi"), seen[0].get("volume")) == ("oversold", "spike")
