"""Judge and signal nudges are receipted one by one, and an unreadable journal fails closed.

Gemini repro Q3 / Q4 (PR #1604 round 3): with no per-nudge record a retry nudged a unit that had
already applied, and an unreadable receipt journal let the nudge run again without any record.
"""

from __future__ import annotations

import json

import pytest

from internal.council import pick_history, prediction_trace, resolver
from internal.judges import portfolios, tracker, weights as judge_weights
from internal.learning import expired_recovery, predictions_store, trail_events

KEY = ("id", "r1")
NAMES = ("oracle", "echo", "pulse")


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    receipts = tmp_path / "learning_effect_receipts.json"
    monkeypatch.setattr(expired_recovery, "LEARNING_EFFECT_RECEIPTS_PATH", str(receipts), raising=False)
    monkeypatch.setenv("LEARNING_EFFECT_RECEIPTS_PATH", str(receipts))
    book = tmp_path / "judge_portfolios.json"
    book.write_text(json.dumps({n: {"open_positions": [], "closed_positions": [{"id": "r1", "netuid": 7}]} for n in NAMES}))
    monkeypatch.setattr(portfolios, "PORTFOLIOS_PATH", str(book))
    ledger = tmp_path / "predictions.json"
    monkeypatch.setattr(predictions_store, "PREDICTIONS_PATH", str(ledger))
    monkeypatch.setattr(resolver, "PREDICTIONS_PATH", str(ledger))
    monkeypatch.setattr(prediction_trace, "record_prediction_resolved", lambda *_a, **_k: None)
    monkeypatch.setattr(trail_events, "emit_prediction_resolved", lambda *_a, **_k: None)
    monkeypatch.setattr(pick_history, "finalize_from_prediction", lambda *_a, **_k: None)
    return ledger


def _row(**extra):
    row = {
        "id": "r1", "netuid": 7, "status": "resolved", "outcome": "hit", "correct": True,
        "actual_pct": 3.0, "resolved_price": 103.0, "resolved_at": "2026-07-01T12:00:00Z",
        "reference_price": 100.0, "predicted_pct": 5.0, "direction": "up", "expert": "quant",
        "learning_effects": {"pending": ["finalize"], "done": [], "indeterminate": [], "live": True, "judge_nudge": True},
    }
    row.update(extra)
    return row


def _write(ledger, row):
    ledger.write_text(json.dumps({"predictions": [], "resolved": [row], "stats": {}}))


def _receipts_path(tmp_path):
    return tmp_path / "learning_effect_receipts.json"


class _Judge:
    """Closes its position on the first call only; later calls see it already closed."""

    def __init__(self, name, closes_left=1):
        self.name = name
        self.closes_left = closes_left

    def close_position(self, _prediction, actual_pct, outcome):
        if self.closes_left:
            self.closes_left -= 1
            return {"pnl_pct": 1.0}
        return None

    def record_postmortem(self, *_a, **_k):
        return None


def _wire(monkeypatch, closes_left=1):
    judges = [_Judge(n, closes_left) for n in NAMES]
    monkeypatch.setattr(tracker, "all_judges", lambda: judges)


def test_gemini_repro_q4_unreadable_journal_nudges_nothing_and_leaves_finalize_pending(_isolated, tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(judge_weights, "nudge_judge", lambda name, **_kw: calls.append(name) or 1.0)
    _wire(monkeypatch)
    _receipts_path(tmp_path).write_text("{not json")
    row = _row()
    _write(_isolated, row)

    receipted = resolver._run_keyed_effect_once(
        KEY, "finalize", lambda: resolver._finalize_effects_deferred(row, apply_judge_nudge=True), row
    )

    assert calls == []
    assert receipted is False
    assert row["side_effect_warnings"] == [f"judge_nudge_failed:{n}" for n in NAMES]
    saved = json.loads(_isolated.read_text())["resolved"][0]
    assert saved["learning_effects"]["pending"] == ["finalize"]


def test_gemini_repro_q4_journal_back_nudges_each_judge_once(_isolated, tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(judge_weights, "nudge_judge", lambda name, **_kw: calls.append(name) or 1.0)
    _wire(monkeypatch)
    _receipts_path(tmp_path).write_text("{not json")
    row = _row()
    resolver._run_keyed_effect_once(
        KEY, "finalize", lambda: resolver._finalize_effects_deferred(row, apply_judge_nudge=True), row
    )
    assert calls == []
    _write(_isolated, row)
    _receipts_path(tmp_path).write_text("{}")
    _wire(monkeypatch, closes_left=0)

    result = expired_recovery.recover_expired_predictions()
    assert result["ok"] is True
    assert sorted(calls) == sorted(NAMES)
    assert expired_recovery.has_effect_receipt(KEY, "finalize")
    for name in NAMES:
        assert expired_recovery.has_effect_receipt(KEY, f"judge_nudge:{name}")

    calls.clear()
    expired_recovery.recover_expired_predictions()
    assert calls == []


def _signal_row():
    return _row(
        horizon_type="hour",
        signal_contributions={"rsi": {"score": 0.9}, "volume": {"score": 0.1}},
        active_signals=["rsi", "volume"],
    )


def test_gemini_repro_q3_unreadable_journal_nudges_no_signal(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(resolver, "nudge_signal_weight", lambda _h, name, *_a, **_k: calls.append(name))
    _receipts_path(tmp_path).write_text("{not json")

    assert resolver._nudge_signal_weights(_signal_row(), True) is resolver.EffectResult.FAILED
    assert calls == []


def test_gemini_repro_q3_failed_signal_retries_only_that_signal(tmp_path, monkeypatch):
    calls = []
    state = {"rsi_fails": True}

    def nudge(_h, name, *_a, **_k):
        calls.append(name)
        if name == "rsi" and state["rsi_fails"]:
            raise OSError("disk full")

    monkeypatch.setattr(resolver, "nudge_signal_weight", nudge)
    row = _signal_row()

    assert resolver._nudge_signal_weights(row, True) is resolver.EffectResult.FAILED
    assert calls == ["rsi", "volume"]

    calls.clear()
    state["rsi_fails"] = False
    assert resolver._nudge_signal_weights(row, True) is resolver.EffectResult.APPLIED
    assert calls == ["rsi"]
