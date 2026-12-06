"""A judge is nudged only for a position it closed (or held closed with a stamped failure), once.

Gemini Q4 / A3 (PR #1604 round 3). The judges here read and write the real portfolios file, and
each sweep reloads the ledger and the receipt journal from disk, so no state survives in memory.
"""

from __future__ import annotations

import json

import pytest

from internal.council import pick_history, prediction_trace, resolver
from internal.judges import portfolios, tracker, weights as judge_weights
from internal.learning import expired_recovery, predictions_store, trail_events

KEY = ("id", "r1")
NAMES = ("oracle", "echo", "pulse")


class ProcessDied(BaseException):
    """A crash: nothing in the code under test may catch it."""


class _FileJudge:
    """Closes its position by moving it from open to closed in the real portfolios file."""

    def __init__(self, name, book_path, fail_close=None):
        self.name = name
        self.book_path = book_path
        self.fail_close = fail_close

    def close_position(self, _prediction, actual_pct, outcome):
        if self.fail_close and self.fail_close.get(self.name):
            raise RuntimeError("close blew up")
        try:
            book = json.loads(self.book_path.read_text())
        except ValueError as exc:
            raise portfolios.PortfolioUnreadable(str(exc)) from exc
        judge = book[self.name]
        for pos in list(judge["open_positions"]):
            if pos["id"] == "r1":
                judge["open_positions"].remove(pos)
                closed = {**pos, "pnl_pct": 1.0}
                judge["closed_positions"].append(closed)
                self.book_path.write_text(json.dumps(book))
                return closed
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
    fail_close: dict = {}
    monkeypatch.setattr(tracker, "all_judges", lambda: [_FileJudge(n, book, fail_close) for n in NAMES])
    calls: list = []
    monkeypatch.setattr(judge_weights, "nudge_judge", lambda name, **_kw: calls.append(name) or 1.0)

    class Env:
        pass

    e = Env()
    e.ledger, e.book, e.calls, e.fail_close, e.receipts = ledger, book, calls, fail_close, receipts

    def positions(open_names=(), closed_names=()):
        e.book.write_text(json.dumps({
            n: {
                "open_positions": [{"id": "r1", "netuid": 7}] if n in open_names else [],
                "closed_positions": [{"id": "r1", "netuid": 7, "pnl_pct": 1.0}] if n in closed_names else [],
            }
            for n in NAMES
        }))

    def row(**extra):
        data = {
            "id": "r1", "netuid": 7, "status": "resolved", "outcome": "hit", "correct": True,
            "actual_pct": 3.0, "resolved_price": 103.0, "resolved_at": "2026-07-01T12:00:00Z",
            "reference_price": 100.0, "predicted_pct": 5.0, "direction": "up", "expert": "quant",
            "learning_effects": {"pending": ["finalize"], "done": [], "indeterminate": [], "live": True, "judge_nudge": True},
        }
        data.update(extra)
        e.ledger.write_text(json.dumps({"predictions": [], "resolved": [data], "stats": {}}))

    def saved():
        return json.loads(e.ledger.read_text())["resolved"][0]

    e.positions, e.row, e.saved = positions, row, saved
    return e


def _resolve(row):
    return tracker.on_prediction_resolved(row, apply_judge_nudge=True)


def _receipted(name):
    return expired_recovery.has_effect_receipt(KEY, f"judge_nudge:{name}")


def test_b_positions_never_opened_get_no_nudge_and_finalize_applies(env):
    env.positions()
    env.row(side_effect_warnings=["judge_nudge_failed:oracle"])
    row = env.saved()

    warnings = resolver._finalize_effects(row, apply_judge_nudge=True, retry_nudge=("oracle",))

    assert env.calls == []
    assert warnings == []
    assert resolver._finalize_result(warnings) is resolver.EffectResult.APPLIED
    assert not _receipted("oracle")


def test_b_an_unreadable_book_is_not_never_opened(env):
    env.book.write_text("{not json")
    env.row()

    summary = _resolve({**env.saved(), "side_effect_warnings": ["judge_nudge_failed:oracle"]})
    warnings = resolver._finalize_effects(env.saved(), apply_judge_nudge=True, retry_nudge=("oracle",))

    assert env.calls == []
    assert "portfolios_unobservable" in warnings
    assert "judge_nudge_failed:oracle" in warnings
    assert summary.get("portfolios_unobservable") is True


def test_c_a_stamped_judge_whose_position_is_still_open_is_not_nudged_and_stays_pending(env, monkeypatch):
    env.positions(open_names=("oracle",), closed_names=("echo", "pulse"))
    env.row()

    class _NoClose(_FileJudge):
        def close_position(self, *_a, **_k):
            return None

    monkeypatch.setattr(tracker, "all_judges", lambda: [_NoClose(n, env.book) for n in NAMES])

    warnings = resolver._finalize_effects(env.saved(), apply_judge_nudge=True, retry_nudge=("oracle",))

    assert env.calls == []
    assert warnings == ["judge_nudge_failed:oracle"]
    assert not _receipted("oracle")




def _receipt(*effects):
    for effect in effects:
        expired_recovery.write_effect_receipt(KEY, effect)


def test_a4_sweep_skips_the_judge_with_a_receipt_and_nudges_the_one_without(env):
    env.positions(closed_names=NAMES)
    env.row(side_effect_warnings=["judge_nudge_failed:oracle", "judge_nudge_failed:echo"])
    _receipt("judge_nudge:oracle")

    result = expired_recovery.recover_expired_predictions()

    assert result["ok"] is True
    assert env.calls == ["echo"]
    assert _receipted("echo")
    assert expired_recovery.has_effect_receipt(KEY, "finalize")


def test_a4_live_flush_skips_the_judge_with_a_receipt_and_nudges_the_rest(env):
    env.positions(open_names=NAMES)
    env.row()
    row = env.saved()
    _receipt("judge_nudge:oracle")

    receipted = resolver._run_keyed_effect_once(
        KEY, "finalize", lambda: resolver._finalize_effects_deferred(row, apply_judge_nudge=True), row
    )

    assert receipted is True
    assert sorted(env.calls) == ["echo", "pulse"]
    assert expired_recovery.has_effect_receipt(KEY, "finalize")


def test_a4_a_row_with_the_global_finalize_receipt_is_settled_without_any_nudge(env):
    # A row finalized before per-judge receipts existed has only the global receipt.
    env.positions(closed_names=NAMES)
    env.row(side_effect_warnings=["judge_nudge_failed:echo"])
    _receipt("finalize", "judge_nudge:oracle")

    expired_recovery.recover_expired_predictions()

    assert env.calls == []
    assert env.saved()["learning_effects"]["pending"] == []
