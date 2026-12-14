"""Round-3 pump calibration: recovery replay honours revoke, and a retry never double-applies."""

from __future__ import annotations

import json

import pytest

from internal.council import pick_history, prediction_trace, resolver
from internal.judges import portfolios
from internal.learning import expired_recovery, predictions_store, pump_calibration, pump_lead_stats, pump_lead_train, trail_events

SNAP = {
    "volume_intensity": 0.9,
    "momentum_1h": 0.04,
    "price_change_24h": 0.08,
    "buy_ratio": 0.9,
    "chatter_intensity": 0.8,
}


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    receipts = tmp_path / "learning_effect_receipts.json"
    monkeypatch.setattr(expired_recovery, "LEARNING_EFFECT_RECEIPTS_PATH", str(receipts), raising=False)
    monkeypatch.setenv("LEARNING_EFFECT_RECEIPTS_PATH", str(receipts))
    book = tmp_path / "judge_portfolios.json"
    book.write_text("{}")
    monkeypatch.setattr(portfolios, "PORTFOLIOS_PATH", str(book))
    ledger = tmp_path / "predictions.json"
    monkeypatch.setattr(predictions_store, "PREDICTIONS_PATH", str(ledger))
    monkeypatch.setattr(resolver, "PREDICTIONS_PATH", str(ledger))
    cal = tmp_path / "pump_calibration.json"
    monkeypatch.setattr(pump_calibration, "CALIBRATION_PATH", str(cal))
    monkeypatch.setattr(prediction_trace, "record_prediction_resolved", lambda *_a, **_k: None)
    monkeypatch.setattr(trail_events, "emit_prediction_resolved", lambda *_a, **_k: None)
    monkeypatch.setattr(pick_history, "finalize_from_prediction", lambda *_a, **_k: None)
    return ledger


def _pump_row(rid):
    return {
        "id": rid,
        "netuid": 7,
        "status": "resolved",
        "outcome": "hit",
        "correct": True,
        "actual_pct": 3.0,
        "resolved_price": 103.0,
        "resolved_at": "2026-07-01T12:00:00Z",
        "reference_price": 100.0,
        "predicted_pct": 5.0,
        "direction": "up",
        "pick_source": "pump_lead",
        "pump_claim": "ACCUMULATING",
        "signal_snapshot": dict(SNAP),
        "learning_effects": {"pending": ["pump"], "done": [], "indeterminate": [], "live": True},
    }


def _write(ledger, *rows):
    ledger.write_text(json.dumps({"predictions": [], "resolved": list(rows), "stats": {}}))


def _pending_on_disk(ledger):
    return {r["id"]: r["learning_effects"]["pending"] for r in json.loads(ledger.read_text())["resolved"]}


def test_bug2a_revoked_pump_replay_writes_nothing_and_no_receipt(_isolated, monkeypatch, tmp_path):
    _write(_isolated, _pump_row("bug2-pump-1"))
    monkeypatch.setattr(resolver, "_cycle_writes_revoked_safe", lambda: True)

    expired_recovery.recover_expired_predictions()

    assert not (tmp_path / "pump_calibration.json").exists()
    assert not expired_recovery.has_effect_receipt(("id", "bug2-pump-1"), "pump")
    assert _pending_on_disk(_isolated)["bug2-pump-1"] == ["pump"]


def test_bug2b_one_failing_pump_row_does_not_stop_the_next_row(_isolated, monkeypatch):
    _write(_isolated, _pump_row("bug2-pump-1"), _pump_row("bug2-pump-2"))
    monkeypatch.setattr(resolver, "_cycle_writes_revoked_safe", lambda: False)
    seen = []

    def adapt(*, prediction=None, **_kw):
        seen.append(prediction["id"])
        if prediction["id"] == "bug2-pump-1":
            raise OSError("cal fail")

    monkeypatch.setattr(pump_calibration, "maybe_adapt_after_resolve", adapt)

    expired_recovery.recover_expired_predictions()

    assert "bug2-pump-2" in seen
    assert expired_recovery.has_effect_receipt(("id", "bug2-pump-2"), "pump")
    assert not expired_recovery.has_effect_receipt(("id", "bug2-pump-1"), "pump")
    pending = _pending_on_disk(_isolated)
    assert pending["bug2-pump-1"] == ["pump"]
    assert "pump" not in pending["bug2-pump-2"]


def test_q2_retry_after_failed_evaluation_applies_the_online_update_once(monkeypatch):
    monkeypatch.setattr(resolver, "_cycle_writes_revoked_safe", lambda: False)
    monkeypatch.setattr(
        pump_lead_stats, "build_pump_desk_trust", lambda *_a, **_k: {"early": {"n": 40, "hit_rate": 0.45}}
    )
    monkeypatch.setattr(
        pump_lead_stats, "pump_evidence_snapshot", lambda *_a, **_k: {"ledger": "l", "population": "p", "fingerprint": "f"}
    )
    calls = []

    def evaluation():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")
        return {"status": "held", "adaptation_gate": {"passed": False}}

    monkeypatch.setattr(pump_lead_train, "build_pump_evaluation", evaluation)
    monkeypatch.setattr(pump_lead_train, "persist_pump_evaluation", lambda *_a, **_k: None)
    pred = _pump_row("q2")

    first = resolver._adapt_pump_calibration(pred)
    second = resolver._adapt_pump_calibration(pred)

    assert first is resolver.EffectResult.FAILED
    assert second is resolver.EffectResult.APPLIED
    once = pump_calibration._online_update_blend_weights(pump_calibration.default_calibration(), pred)
    assert once["blend_weights"] != pump_calibration.default_calibration()["blend_weights"]
    assert pump_calibration.load_calibration()["blend_weights"] == once["blend_weights"]


def test_bug5_online_update_counter_survives_reload(monkeypatch):
    monkeypatch.setattr(
        pump_lead_stats, "build_pump_desk_trust", lambda *_a, **_k: {"early": {"n": 3, "hit_rate": None}}
    )
    monkeypatch.setattr(
        pump_lead_stats, "pump_evidence_snapshot", lambda *_a, **_k: {"ledger": "l", "population": "p", "fingerprint": "f"}
    )

    pump_calibration.maybe_adapt_after_resolve(prediction=_pump_row("b5-1"))
    pump_calibration.maybe_adapt_after_resolve(prediction=_pump_row("b5-2"))

    reloaded = pump_calibration.load_calibration()
    assert reloaded["online_updates"] == 2
    assert reloaded["last_online_update_at"]


def test_a_raising_pump_effect_does_not_stop_the_next_row(_isolated, monkeypatch):
    _write(_isolated, _pump_row("bug2-pump-1"), _pump_row("bug2-pump-2"))
    monkeypatch.setattr(resolver, "_cycle_writes_revoked_safe", lambda: False)
    real = resolver._adapt_pump_calibration
    seen = []

    def adapt(prediction=None):
        seen.append(prediction["id"])
        if prediction["id"] == "bug2-pump-1":
            raise RuntimeError("guard blew up")
        return real(prediction)

    monkeypatch.setattr(resolver, "_adapt_pump_calibration", adapt)

    result = expired_recovery.recover_expired_predictions()

    assert seen == ["bug2-pump-1", "bug2-pump-2"]
    assert result["ok"] is False
    assert not expired_recovery.has_effect_receipt(("id", "bug2-pump-1"), "pump")
    assert expired_recovery.has_effect_receipt(("id", "bug2-pump-2"), "pump")
    pending = _pending_on_disk(_isolated)
    assert pending["bug2-pump-1"] == ["pump"]
    assert "pump" not in pending["bug2-pump-2"]
