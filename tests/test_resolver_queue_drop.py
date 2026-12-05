"""A row that does not reach a graded state leaves no learning effect queued.

The effects queue behind the ledger save. One that was queued for a row the cycle then
gave up on (a revoke, a cold cache, a failed regrade) would still run at the flush.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from internal.council import resolver


def _iso(delta):
    return (datetime.now(timezone.utc) + delta).isoformat().replace("+00:00", "Z")


def _row(row_id, resolve_delta):
    return {
        "id": row_id,
        "netuid": 7,
        "status": "pending",
        "horizon_type": "hour",
        "direction": "long",
        "expert": "oracle",
        "reference_price": 10.0,
        "predicted_pct": 5.0,
        "predicted_at": _iso(resolve_delta - timedelta(hours=1)),
        "resolve_at": _iso(resolve_delta),
    }


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    path = tmp_path / "predictions.json"
    monkeypatch.setattr(resolver, "PREDICTIONS_PATH", str(path))
    monkeypatch.setattr(resolver, "fetch_prices", lambda _subnets=None: {})
    monkeypatch.setattr(resolver, "hydrate_candles_for_netuid", lambda *_a, **_kw: False)
    monkeypatch.setattr(resolver, "_cycle_writes_revoked_safe", lambda: False)
    monkeypatch.setenv("LEARNING_EFFECT_RECEIPTS_PATH", str(tmp_path / "receipts.json"))
    return path


def test_revoke_during_snapshot_backfill_queues_no_expert_effect(monkeypatch):
    revoked = {"on": False}
    monkeypatch.setattr(resolver, "_cycle_writes_revoked_safe", lambda: revoked["on"])
    monkeypatch.setattr(
        resolver,
        "lookup_horizon_price",
        lambda *_a, **_kw: ("ok", 12.0, {"price_source": "t", "price_lag_seconds": 0}),
    )
    monkeypatch.setattr(resolver, "_skip_council_learning", lambda _p: False)

    def snapshot_then_revoke(*_a, **_kw):
        revoked["on"] = True
        return False

    monkeypatch.setattr(resolver, "_ensure_subnet_snapshot", snapshot_then_revoke)
    deferral = resolver._LearningDeferral()
    token = resolver._learning_deferral.set(deferral)
    try:
        row = resolver.resolve_prediction_at_horizon(_row("p0b", timedelta(seconds=-60)))
    finally:
        resolver._learning_deferral.reset(token)

    assert row["status"] == "pending"
    assert deferral.items == []


def test_late_grade_that_stays_pending_runs_no_queued_effect(ledger, monkeypatch):
    ledger.write_text(json.dumps({"predictions": [_row("late", timedelta(days=-30))], "resolved": [], "stats": {}}))
    ran = []

    def queue_then_stay_pending(pred, **_kw):
        resolver._run_or_defer(pred, lambda: ran.append(pred["id"]), "expert")
        pred["status"] = "pending"
        return pred

    monkeypatch.setattr(resolver, "resolve_prediction_at_horizon", queue_then_stay_pending)

    resolver._resolve_due_predictions(subnets=[])

    assert ran == []


def test_regrade_that_fails_runs_no_queued_effect_beside_a_row_that_grades(ledger, monkeypatch):
    def expired(row_id):
        row = _row(row_id, timedelta(days=-3))
        row.update(status="expired", outcome="expired", correct=None)
        return row

    ledger.write_text(json.dumps({"predictions": [], "resolved": [expired("bad"), expired("good")], "stats": {}}))
    ran = []

    def grade_only_good(pred, **_kw):
        resolver._run_or_defer(pred, lambda: ran.append(pred["id"]), "expert")
        if pred["id"] == "good":
            pred.update(status="resolved", outcome="hit", correct=True, actual_pct=6.0)
        else:
            pred.update(status="expired", outcome="expired")
        return pred

    monkeypatch.setattr(resolver, "resolve_prediction_at_horizon", grade_only_good)

    resolver.regrade_expired_predictions()

    assert ran == ["good"]
