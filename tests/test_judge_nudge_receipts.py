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


def _pending_signal_row():
    row = _signal_row()
    row["learning_effects"] = {"pending": ["signal"], "done": [], "indeterminate": [], "live": True}
    return row


def _flaky_write(monkeypatch, effect, exc):
    real_write = expired_recovery.write_effect_receipt
    armed = {"on": True}

    def write(row_key, name):
        if armed["on"] and name == effect:
            armed["on"] = False
            raise exc
        return real_write(row_key, name)

    monkeypatch.setattr(expired_recovery, "write_effect_receipt", write)


def test_finding2_a_receipt_lock_timeout_after_a_signal_nudge_does_not_nudge_that_signal_again(_isolated, monkeypatch):
    calls = []
    monkeypatch.setattr(resolver, "nudge_signal_weight", lambda _h, name, *_a, **_k: calls.append(name))
    _write(_isolated, _pending_signal_row())
    _flaky_write(monkeypatch, "signal:rsi", expired_recovery.LearningEffectReceiptsLockTimeout("injected"))

    first = expired_recovery.recover_expired_predictions()
    after_first = json.loads(_isolated.read_text())["resolved"][0]["learning_effects"]
    second = expired_recovery.recover_expired_predictions()

    assert calls == ["rsi", "volume"], "each signal is nudged exactly once across both sweeps"
    assert first["ok"] is False
    assert first["reason"] == "receipts_lock_timeout"
    assert after_first["pending"] == ["signal"]
    assert after_first["indeterminate"] == ["signal:rsi"]
    assert second["ok"] is True
    settled = json.loads(_isolated.read_text())["resolved"][0]["learning_effects"]
    assert settled["pending"] == [] and settled["indeterminate"] == []
    for effect in ("signal:rsi", "signal:volume", "signal"):
        assert expired_recovery.has_effect_receipt(KEY, effect)


def test_finding2_a_failed_receipt_write_after_a_signal_nudge_does_not_nudge_that_signal_again(_isolated, monkeypatch):
    calls = []
    state = {"volume_fails": True}

    def nudge(_h, name, *_a, **_k):
        calls.append(name)
        if name == "volume" and state["volume_fails"]:
            state["volume_fails"] = False
            raise OSError("disk full")

    monkeypatch.setattr(resolver, "nudge_signal_weight", nudge)
    _write(_isolated, _pending_signal_row())
    _flaky_write(monkeypatch, "signal:rsi", OSError("disk full"))

    first = expired_recovery.recover_expired_predictions()
    after_first = json.loads(_isolated.read_text())["resolved"][0]["learning_effects"]
    second = expired_recovery.recover_expired_predictions()

    assert calls == ["rsi", "volume", "volume"], "rsi once; volume failed once and then applied"
    assert first["ok"] is False
    assert after_first["pending"] == ["signal"]
    assert after_first["indeterminate"] == ["signal:rsi"]
    assert second["ok"] is True
    settled = json.loads(_isolated.read_text())["resolved"][0]["learning_effects"]
    assert settled["pending"] == [] and settled["indeterminate"] == []
    assert expired_recovery.has_effect_receipt(KEY, "signal:rsi")


def test_finding2_an_unpersisted_inline_row_carries_the_indeterminate_signal_in_memory(_isolated, monkeypatch):
    calls = []
    monkeypatch.setattr(resolver, "nudge_signal_weight", lambda _h, name, *_a, **_k: calls.append(name))
    row = _signal_row()
    row["learning_effects"] = {"pending": [], "done": [], "indeterminate": []}
    _flaky_write(monkeypatch, "signal:rsi", OSError("disk full"))

    assert resolver._nudge_signal_weights(row, True) is resolver.EffectResult.APPLIED
    assert row["learning_effects"]["indeterminate"] == ["signal:rsi"]

    resolver._nudge_signal_weights(row, True)
    assert calls == ["rsi", "volume"]


def test_finding2_an_indeterminate_signal_is_not_nudged_before_its_receipt_is_settled(monkeypatch):
    calls = []
    monkeypatch.setattr(resolver, "nudge_signal_weight", lambda _h, name, *_a, **_k: calls.append(name))
    row = _signal_row()
    row["learning_effects"] = {"pending": ["signal"], "done": [], "indeterminate": ["signal:rsi"]}

    assert resolver._nudge_signal_weights(row, True) is resolver.EffectResult.APPLIED
    assert calls == ["volume"]


def test_finding2_when_the_indeterminate_mark_also_fails_the_signal_nudge_is_not_repeated_in_this_pass(
    _isolated, monkeypatch, caplog
):
    # Residual, accepted: with no durable mark, a later sweep that reloads the row from the ledger can
    # nudge this signal again. Within this pass the row carries the mark in memory, the write is tried
    # twice, the failure is logged at ERROR, and the remaining signals still run.
    calls = []
    monkeypatch.setattr(resolver, "nudge_signal_weight", lambda _h, name, *_a, **_k: calls.append(name))
    marks = []

    def broken_mark(row, effect, **_kw):
        marks.append(effect)
        raise RuntimeError("ledger lock timeout")

    monkeypatch.setattr(expired_recovery, "_mark_effect_indeterminate", broken_mark)
    _flaky_write(monkeypatch, "signal:rsi", OSError("disk full"))
    row = _signal_row()
    row["learning_effects"] = {"pending": [], "done": [], "indeterminate": []}

    with caplog.at_level("ERROR"):
        result = resolver._nudge_signal_weights(row, True)
        resolver._nudge_signal_weights(row, True)

    assert marks == ["signal:rsi", "signal:rsi"]
    assert result is resolver.EffectResult.APPLIED
    assert calls == ["rsi", "volume"]
    assert row["learning_effects"]["indeterminate"] == ["signal:rsi"]
    assert any(r.levelname == "ERROR" and "rsi" in r.getMessage() for r in caplog.records)


def test_finding2_the_inline_stamp_keeps_an_indeterminate_signal_when_other_effects_stay_pending(_isolated, monkeypatch):
    calls = []
    monkeypatch.setattr(resolver, "nudge_signal_weight", lambda _h, name, *_a, **_k: calls.append(name))
    monkeypatch.setattr(resolver, "_in_replay_mode", lambda: False)
    monkeypatch.setattr(resolver, "_stamp_and_nudge_expert", lambda *_a, **_k: ("quant", resolver.EffectResult.APPLIED))
    monkeypatch.setattr(resolver, "_apply_impact_guarded", lambda *_a, **_k: resolver.EffectResult.APPLIED)
    monkeypatch.setattr(resolver, "atomic_finalize_resolution", lambda *_a, **_k: [])
    monkeypatch.setattr(resolver, "_record_scenario_outcome", lambda *_a, **_k: resolver.EffectResult.FAILED)
    _flaky_write(monkeypatch, "signal:rsi", OSError("disk full"))
    row = _signal_row()
    for graded in ("learning_effects", "status", "outcome", "correct", "actual_pct", "resolved_price", "resolved_at"):
        row.pop(graded)

    resolver.resolve_prediction(row, current_price=103.0)

    assert calls == ["rsi", "volume"]
    assert row["learning_effects"]["pending"] == ["scenario"]
    assert row["learning_effects"]["indeterminate"] == ["signal:rsi"]


def test_finding2_an_inline_resolve_with_nothing_pending_keeps_the_indeterminate_signal_after_the_row_is_persisted(
    _isolated, monkeypatch
):
    calls = []
    monkeypatch.setattr(resolver, "nudge_signal_weight", lambda _h, name, *_a, **_k: calls.append(name))
    monkeypatch.setattr(resolver, "_in_replay_mode", lambda: False)
    monkeypatch.setattr(resolver, "_stamp_and_nudge_expert", lambda *_a, **_k: ("quant", resolver.EffectResult.APPLIED))
    monkeypatch.setattr(resolver, "_apply_impact_guarded", lambda *_a, **_k: resolver.EffectResult.APPLIED)
    monkeypatch.setattr(resolver, "atomic_finalize_resolution", lambda *_a, **_k: [])
    monkeypatch.setattr(resolver, "_record_scenario_outcome", lambda *_a, **_k: resolver.EffectResult.APPLIED)
    _flaky_write(monkeypatch, "signal:rsi", OSError("disk full"))
    row = _signal_row()
    for graded in ("learning_effects", "status", "outcome", "correct", "actual_pct", "resolved_price", "resolved_at"):
        row.pop(graded)
    _isolated.write_text(json.dumps({"predictions": [row], "resolved": [], "stats": {}}))

    resolver.resolve_prediction(row, current_price=103.0)

    assert calls == ["rsi", "volume"]
    assert row["learning_effects"]["pending"] == [], "nothing is pending, so the inline stamp did not run"
    _isolated.write_text(json.dumps({"predictions": [], "resolved": [row], "stats": {}}))
    reloaded = predictions_store.load_predictions(fail_closed=True)["resolved"][0]
    assert reloaded["learning_effects"]["indeterminate"] == ["signal:rsi"]
