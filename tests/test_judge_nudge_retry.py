"""A failed judge nudge keeps its stamp until a retry applies it, and the retry nudges only the judges that owe one.

Gemini repro BUG-1A / BUG-1B (PR #1604 round 3): a failed finalize replay dropped its warnings, so the next
sweep either skipped every nudge or nudged a judge that had already succeeded.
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



def test_gemini_repro_bug1a_crash_recovered_failed_sweep_does_not_lose_the_nudges(_isolated, monkeypatch):
    # Sweep 1 closes the positions and every nudge fails, with no warnings on the ledger row.
    calls = []
    state = {"fail": True}

    def nudge(name, **_kw):
        calls.append(name)
        if state["fail"]:
            raise OSError("disk full")
        return 1.0

    monkeypatch.setattr(judge_weights, "nudge_judge", nudge)
    _wire(monkeypatch)
    _write(_isolated, _row())

    expired_recovery.recover_expired_predictions()
    assert not expired_recovery.has_effect_receipt(KEY, "finalize")

    calls.clear()
    state["fail"] = False
    result = expired_recovery.recover_expired_predictions()

    assert calls == list(NAMES)
    assert result["ok"] is True
    assert expired_recovery.has_effect_receipt(KEY, "finalize")


def test_gemini_repro_bug1b_partial_failure_does_not_double_nudge_the_judge_that_succeeded(_isolated, monkeypatch):
    # oracle applied, echo failed again: sweep 2 must nudge echo only.
    calls = []
    state = {"echo_fails": True}

    def nudge(name, **_kw):
        calls.append(name)
        if name == "echo" and state["echo_fails"]:
            raise OSError("disk full")
        return 1.0

    monkeypatch.setattr(judge_weights, "nudge_judge", nudge)
    _wire(monkeypatch, closes_left=0)
    _write(_isolated, _row(side_effect_warnings=["judge_nudge_failed:oracle", "judge_nudge_failed:echo"]))

    expired_recovery.recover_expired_predictions()
    assert calls == ["oracle", "echo"]

    calls.clear()
    state["echo_fails"] = False
    expired_recovery.recover_expired_predictions()

    assert calls == ["echo"]


def test_stamp_loss_failed_finalize_replay_persists_its_warnings_on_the_row(_isolated, monkeypatch):
    def nudge(name, **_kw):
        if name == "echo":
            raise OSError("disk full")
        return 1.0

    monkeypatch.setattr(judge_weights, "nudge_judge", nudge)
    _wire(monkeypatch)
    _write(_isolated, _row())

    expired_recovery.recover_expired_predictions()

    saved = json.loads(_isolated.read_text())["resolved"][0]
    assert saved["side_effect_warnings"] == ["judge_nudge_failed:echo"]
    assert saved["learning_effects"]["pending"] == ["finalize"]


def test_stamp_loss_a_replay_under_a_revoke_keeps_the_earlier_stamp(monkeypatch):
    # atomic_finalize_resolution popped the stamp before it knew the replay had run any sink.
    monkeypatch.setattr(resolver, "_cycle_writes_revoked_safe", lambda: True)
    row = _row(side_effect_warnings=["judge_nudge_failed:oracle"])

    resolver.atomic_finalize_resolution(
        row, actual_pct=3.0, outcome="hit", correct=True, resolved_price=103.0,
        resolved_at="2026-07-01T12:00:00Z", apply_judge_nudge=True,
    )

    assert row["side_effect_warnings"] == ["judge_nudge_failed:oracle"]
