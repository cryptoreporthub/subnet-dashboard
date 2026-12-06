"""The sweep's under-lock settle branch clears a stale retryable stamp and keeps a best-effort one.

PR #1604 round 4 (F5). Another actor receipts finalize between the sweep's first receipt check and its
recheck under the apply lock, so the sweep settles the marker without replaying finalize.
"""

from __future__ import annotations

import contextlib
import json

import pytest

from internal.council import pick_history, prediction_trace, resolver
from internal.judges import portfolios, tracker, weights as judge_weights
from internal.learning import expired_recovery, predictions_store, trail_events

KEY = ("id", "r1")


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    receipts = tmp_path / "learning_effect_receipts.json"
    monkeypatch.setattr(expired_recovery, "LEARNING_EFFECT_RECEIPTS_PATH", str(receipts), raising=False)
    monkeypatch.setenv("LEARNING_EFFECT_RECEIPTS_PATH", str(receipts))
    book = tmp_path / "judge_portfolios.json"
    book.write_text(json.dumps({"oracle": {"open_positions": [], "closed_positions": [{"id": "r1", "netuid": 7}]}}))
    monkeypatch.setattr(portfolios, "PORTFOLIOS_PATH", str(book))
    path = tmp_path / "predictions.json"
    monkeypatch.setattr(predictions_store, "PREDICTIONS_PATH", str(path))
    monkeypatch.setattr(resolver, "PREDICTIONS_PATH", str(path))
    monkeypatch.setattr(prediction_trace, "record_prediction_resolved", lambda *_a, **_k: None)
    monkeypatch.setattr(trail_events, "emit_prediction_resolved", lambda *_a, **_k: None)
    monkeypatch.setattr(pick_history, "finalize_from_prediction", lambda *_a, **_k: None)
    monkeypatch.setattr(tracker, "all_judges", lambda: [])
    return path


def _saved(path):
    return json.loads(path.read_text())["resolved"][0]


def test_under_lock_settle_clears_the_retryable_stamp_and_keeps_the_best_effort_one(ledger, monkeypatch):
    row = {
        "id": "r1", "netuid": 7, "status": "resolved", "outcome": "hit", "correct": True,
        "actual_pct": 3.0, "resolved_price": 103.0, "resolved_at": "2026-07-01T12:00:00Z",
        "reference_price": 100.0, "predicted_pct": 5.0, "direction": "up", "expert": "quant",
        "side_effect_warnings": ["judge_nudge_failed:oracle", "record_prediction_resolved"],
        "learning_effects": {"pending": ["finalize"], "done": [], "indeterminate": [], "live": True, "judge_nudge": True},
    }
    ledger.write_text(json.dumps({"predictions": [], "resolved": [row], "stats": {}}))
    nudged: list = []
    monkeypatch.setattr(judge_weights, "nudge_judge", lambda name, **_kw: nudged.append(name) or 1.0)

    real = expired_recovery.has_effect_receipt
    real_lock = expired_recovery._apply_lock
    held = []
    checks = []

    @contextlib.contextmanager
    def tracked_lock(*a, **kw):
        with real_lock(*a, **kw):
            held.append(1)
            try:
                yield
            finally:
                held.pop()

    def receipt_lands_after_first_check(key, effect, *a, **kw):
        found = real(key, effect, *a, **kw)
        if key == KEY and effect == "finalize":
            checks.append((bool(held), found))
            if len(checks) == 1:
                expired_recovery.write_effect_receipt(KEY, "finalize")
        return found

    monkeypatch.setattr(expired_recovery, "_apply_lock", tracked_lock)
    monkeypatch.setattr(expired_recovery, "has_effect_receipt", receipt_lands_after_first_check)

    result = expired_recovery.recover_expired_predictions()

    assert result["ok"] is True
    assert checks == [(False, False), (True, True)]
    assert nudged == []
    saved = _saved(ledger)
    assert saved["learning_effects"]["pending"] == []
    assert saved["learning_effects"]["done"] == ["finalize"]
    assert saved["side_effect_warnings"] == ["record_prediction_resolved"]
