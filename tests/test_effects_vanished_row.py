"""A ledger stamp for a row the ledger no longer holds fails closed (PR #1604 round 3, item B)."""

from __future__ import annotations

import json

import pytest

from internal.council import resolver
from internal.judges import portfolios
from internal.learning import expired_recovery, predictions_store


def _row(rid):
    return {
        "id": rid, "netuid": 7, "status": "resolved", "outcome": "hit", "correct": True,
        "actual_pct": 3.0, "resolved_at": "2026-07-01T12:00:00Z", "expert": "quant",
        "learning_effects": {"pending": ["impact"], "done": [], "indeterminate": []},
    }


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    receipts = tmp_path / "learning_effect_receipts.json"
    monkeypatch.setattr(expired_recovery, "LEARNING_EFFECT_RECEIPTS_PATH", str(receipts), raising=False)
    monkeypatch.setenv("LEARNING_EFFECT_RECEIPTS_PATH", str(receipts))
    monkeypatch.setattr(portfolios, "PORTFOLIOS_PATH", str(tmp_path / "judge_portfolios.json"))
    path = tmp_path / "predictions.json"
    monkeypatch.setattr(predictions_store, "PREDICTIONS_PATH", str(path))
    monkeypatch.setattr(resolver, "PREDICTIONS_PATH", str(path))
    return path


def _write(path, *rows):
    path.write_text(json.dumps({"predictions": [], "resolved": list(rows), "stats": {}}))


def test_stamping_a_row_the_ledger_does_not_hold_raises(ledger):
    _write(ledger)
    with pytest.raises(RuntimeError):
        expired_recovery._move_effect_on_ledger(_row("gone"), "impact")


def test_a_row_that_vanishes_mid_sweep_fails_the_sweep_once_and_the_next_sweep_still_settles_the_others(
    ledger, monkeypatch
):
    calls = []
    monkeypatch.setattr(
        resolver, "_apply_impact_guarded", lambda row, _correct: calls.append(row["id"]) or resolver.EffectResult.APPLIED
    )
    _write(ledger, _row("A"), _row("B"))
    expired_recovery.write_effect_receipt(("id", "A"), "impact")
    real_has = expired_recovery.has_effect_receipt
    state = {"vanished": False}

    def has(key, effect):
        if key == ("id", "A") and not state["vanished"]:
            state["vanished"] = True
            _write(ledger, _row("B"))
        return real_has(key, effect)

    monkeypatch.setattr(expired_recovery, "has_effect_receipt", has)

    first = expired_recovery.recover_expired_predictions()
    second = expired_recovery.recover_expired_predictions()

    assert (first["ok"], first.get("reason")) == (False, "effects_incomplete")
    assert second["ok"] is True
    assert calls == ["B"]
    settled = json.loads(ledger.read_text())["resolved"][0]["learning_effects"]
    assert settled["pending"] == [] and settled["done"] == ["impact"]


def test_marking_indeterminate_on_a_persisted_row_the_ledger_lost_raises(ledger):
    _write(ledger)
    with pytest.raises(RuntimeError):
        expired_recovery._mark_effect_indeterminate(_row("gone"), "impact")


def test_the_unpersisted_inline_path_still_carries_the_mark_in_memory(ledger):
    _write(ledger)
    row = _row("inline")
    expired_recovery.mark_applied_effect_indeterminate(row, "signal:rsi")
    assert row["learning_effects"]["indeterminate"] == ["signal:rsi"]
