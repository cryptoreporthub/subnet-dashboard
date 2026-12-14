"""A live row's receipted finalize implies every judge that opened a position holds its nudge receipt.

Pins existing behaviour (PR #1604 round 4, option 1). Rows finalized with apply_judge_nudge=False
carry no judge receipts and are outside the invariant.
"""

from __future__ import annotations

import json

import pytest

from internal.council import pick_history, prediction_trace, resolver
from internal.judges import portfolios, tracker, weights as judge_weights
from internal.learning import expired_recovery, predictions_store, trail_events

KEY = ("id", "r1")
NAMES = ("oracle", "echo", "pulse")


class _FileJudge:
    def __init__(self, name, book_path):
        self.name = name
        self.book_path = book_path

    def close_position(self, _prediction, actual_pct, outcome):
        book = json.loads(self.book_path.read_text())
        judge = book[self.name]
        for pos in list(judge["open_positions"]):
            judge["open_positions"].remove(pos)
            judge["closed_positions"].append({**pos, "pnl_pct": 1.0})
            self.book_path.write_text(json.dumps(book))
            return {**pos, "pnl_pct": 1.0}
        return None

    def record_postmortem(self, *_a, **_k):
        return None


@pytest.fixture
def env(tmp_path, monkeypatch):
    receipts = tmp_path / "learning_effect_receipts.json"
    monkeypatch.setattr(expired_recovery, "LEARNING_EFFECT_RECEIPTS_PATH", str(receipts), raising=False)
    monkeypatch.setenv("LEARNING_EFFECT_RECEIPTS_PATH", str(receipts))
    book = tmp_path / "judge_portfolios.json"
    monkeypatch.setattr(portfolios, "PORTFOLIOS_PATH", str(book))
    ledger = tmp_path / "predictions.json"
    monkeypatch.setattr(predictions_store, "PREDICTIONS_PATH", str(ledger))
    monkeypatch.setattr(resolver, "PREDICTIONS_PATH", str(ledger))
    monkeypatch.setattr(prediction_trace, "record_prediction_resolved", lambda *_a, **_k: None)
    monkeypatch.setattr(trail_events, "emit_prediction_resolved", lambda *_a, **_k: None)
    monkeypatch.setattr(pick_history, "finalize_from_prediction", lambda *_a, **_k: None)
    monkeypatch.setattr(tracker, "all_judges", lambda: [_FileJudge(n, book) for n in NAMES])
    nudges: list = []
    fail_once: set = set()

    def nudge(name, **_kw):
        if name in fail_once:
            fail_once.discard(name)
            raise RuntimeError("nudge blew up")
        nudges.append(name)
        return 1.0

    monkeypatch.setattr(judge_weights, "nudge_judge", nudge)

    class Env:
        pass

    e = Env()
    e.ledger, e.nudges, e.fail_once = ledger, nudges, fail_once

    def open_positions(*opened):
        book.write_text(json.dumps({
            n: {"open_positions": [{"id": "r1", "netuid": 7}] if n in opened else [], "closed_positions": []}
            for n in NAMES
        }))
        e.opened = set(opened)

    def row(judge_nudge=True, **extra):
        data = {
            "id": "r1", "netuid": 7, "status": "resolved", "outcome": "hit", "correct": True,
            "actual_pct": 3.0, "resolved_price": 103.0, "resolved_at": "2026-07-01T12:00:00Z",
            "reference_price": 100.0, "predicted_pct": 5.0, "direction": "up", "expert": "quant",
            "learning_effects": {
                "pending": ["finalize"], "done": [], "indeterminate": [], "live": True, "judge_nudge": judge_nudge,
            },
        }
        data.update(extra)
        ledger.write_text(json.dumps({"predictions": [], "resolved": [data], "stats": {}}))
        return data

    e.open_positions, e.row = open_positions, row
    return e


def _flush(row, apply_judge_nudge=True):
    return resolver._run_keyed_effect_once(
        KEY, "finalize", lambda: resolver._finalize_effects_deferred(row, apply_judge_nudge=apply_judge_nudge), row
    )


def _finalized():
    return expired_recovery.has_effect_receipt(KEY, "finalize")


def _judge_receipted(name):
    return expired_recovery.has_effect_receipt(KEY, f"judge_nudge:{name}")


def _assert_invariant(env):
    assert _finalized()
    missing = [n for n in env.opened if not _judge_receipted(n)]
    assert missing == []


def test_a_clean_live_finalize_receipts_every_judge_that_opened(env):
    env.open_positions("oracle", "echo", "pulse")

    assert _flush(env.row()) is True

    _assert_invariant(env)
    assert sorted(env.nudges) == ["echo", "oracle", "pulse"]


@pytest.mark.parametrize("band_fields", [{"band": "noise"}, {"band": "near_hit", "capture_capped": None}])
def test_b_capture_terminal_skip_still_receipts_every_judge_that_opened(env, monkeypatch, band_fields):
    monkeypatch.setenv("GRADING_MODE", "capture")
    env.open_positions("oracle", "echo")

    assert _flush(env.row(**band_fields)) is True

    _assert_invariant(env)
    assert env.nudges == []


def test_c_a_failed_judge_nudge_blocks_the_finalize_receipt_until_the_retry_succeeds(env):
    env.open_positions("oracle", "echo")
    env.fail_once.add("oracle")
    row = env.row()

    assert _flush(row) is False
    assert not _finalized()
    assert not _judge_receipted("oracle")

    result = expired_recovery.recover_expired_predictions()

    assert result["ok"] is True
    _assert_invariant(env)
    assert env.nudges.count("oracle") == 1
    assert env.nudges.count("echo") == 1


def test_d_a_judge_that_never_opened_needs_no_receipt(env):
    env.open_positions("oracle")

    assert _flush(env.row()) is True

    _assert_invariant(env)
    assert not _judge_receipted("echo")
    assert not _judge_receipted("pulse")
    assert env.nudges == ["oracle"]


def test_e_a_row_finalized_without_the_judge_nudge_has_no_judge_receipts(env):
    env.open_positions("oracle", "echo")

    assert _flush(env.row(judge_nudge=False), apply_judge_nudge=False) is True

    assert _finalized()
    assert env.nudges == []
    assert not any(_judge_receipted(n) for n in NAMES)
