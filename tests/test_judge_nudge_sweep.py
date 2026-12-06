"""PR #1604 round 3 (Gemini reply 7450393840): receipt authority, retry guard and lock-timeout fixes."""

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


class _Judge:
    """Closes its position on the first call only; later calls see it already closed."""

    def __init__(self, name, closes_left=0):
        self.name = name
        self.closes_left = closes_left

    def close_position(self, _prediction, actual_pct, outcome):
        if self.closes_left:
            self.closes_left -= 1
            return {"pnl_pct": 1.0}
        return None

    def record_postmortem(self, *_a, **_k):
        return None


def _wire(monkeypatch, closes_left=0):
    monkeypatch.setattr(tracker, "all_judges", lambda: [_Judge(n, closes_left) for n in NAMES])


def _record_nudges(monkeypatch):
    calls = []
    monkeypatch.setattr(judge_weights, "nudge_judge", lambda name, **_kw: calls.append(name) or 1.0)
    return calls


def test_sweep1_unreadable_open_check_never_nudges_or_receipts(monkeypatch):
    nudged = _record_nudges(monkeypatch)
    _wire(monkeypatch)
    monkeypatch.setattr(portfolios, "holds_closed", lambda j, *a, **kw: j == "oracle")

    def open_check(j, *a, **kw):
        if j == "oracle":
            raise portfolios.PortfolioLockTimeout("busy")
        return False

    monkeypatch.setattr(portfolios, "holds_open", open_check)

    summary = tracker.on_prediction_resolved(_row(), apply_judge_nudge=True, retry_nudge=("oracle",))

    assert nudged == []
    assert summary["portfolios_unobservable"] is True
    assert not expired_recovery.has_effect_receipt(KEY, "judge_nudge:oracle")


def test_sweep5_one_book_snapshot_per_judge(monkeypatch):
    _record_nudges(monkeypatch)
    _wire(monkeypatch)
    reads = []
    real = portfolios.observe_portfolios
    monkeypatch.setattr(portfolios, "observe_portfolios", lambda: reads.append(1) or real())

    tracker.on_prediction_resolved(_row(), apply_judge_nudge=True)

    assert len(reads) == len(NAMES)


def test_sweep5_closed_position_read_timeout_is_unobservable_not_a_nudge_failure(monkeypatch):
    nudged = _record_nudges(monkeypatch)
    _wire(monkeypatch)

    def busy(*_a, **_k):
        raise portfolios.PortfolioLockTimeout("busy")

    monkeypatch.setattr(portfolios, "closed_position_for_prediction", busy)

    summary = tracker.on_prediction_resolved(_row(), apply_judge_nudge=True)

    assert nudged == []
    assert summary["portfolios_unobservable"] is True
    assert "judge_nudge_failed" not in summary


def _write(ledger, row):
    ledger.write_text(json.dumps({"predictions": [], "resolved": [row], "stats": {}}))


@pytest.mark.parametrize("band_fields", [{"band": "noise"}, {"band": "near_hit", "capture_capped": None}])
def test_sweep2_capture_skip_receipts_every_judge_with_the_finalize_receipt(_isolated, monkeypatch, band_fields):
    monkeypatch.setenv("GRADING_MODE", "capture")
    nudged = _record_nudges(monkeypatch)
    _wire(monkeypatch, closes_left=1)
    row = _row(**band_fields)
    _write(_isolated, row)

    receipted = resolver._run_keyed_effect_once(
        KEY, "finalize", lambda: resolver._finalize_effects_deferred(row, apply_judge_nudge=True), row
    )

    assert receipted is True
    assert nudged == []
    assert expired_recovery.has_effect_receipt(KEY, "finalize")
    for name in NAMES:
        assert expired_recovery.has_effect_receipt(KEY, f"judge_nudge:{name}")
