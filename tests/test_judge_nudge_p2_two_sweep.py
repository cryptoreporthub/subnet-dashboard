"""Two-sweep regressions for owed judge nudges that an unstamped replay used to drop.

Gemini ruling on PR #1604 (comment 7498070052). Each sweep reloads the ledger, the book and the
receipt journal from disk, so only durable state carries across.
"""

from __future__ import annotations

import json

import pytest

from internal.judges import portfolios, tracker, weights as judge_weights
from internal.learning import expired_recovery
from tests.test_judge_nudge_guard import KEY, NAMES, _FileJudge, env  # noqa: F401  (env is a fixture)


def _receipted(name):
    return expired_recovery.has_effect_receipt(KEY, f"judge_nudge:{name}")


@pytest.mark.parametrize("unobs, fail", [("pulse", "oracle"), ("oracle", "pulse")])
def test_case1_unobservable_judge_is_stamped_with_the_failed_one_and_nudged_on_sweep2(env, monkeypatch, unobs, fail):
    env.positions(closed_names=NAMES)
    env.row()
    state = {"faults": True}
    real_holds_closed = portfolios.holds_closed

    def holds_closed(name, *a, **k):
        if state["faults"] and name == unobs:
            raise portfolios.PortfolioLockTimeout("held")
        return real_holds_closed(name, *a, **k)

    def nudge(name, **_kw):
        if state["faults"] and name == fail:
            raise RuntimeError("nudge blew up")
        env.calls.append(name)
        return 1.0

    monkeypatch.setattr(portfolios, "holds_closed", holds_closed)
    monkeypatch.setattr(judge_weights, "nudge_judge", nudge)

    first = expired_recovery.recover_expired_predictions()

    assert first["ok"] is False
    saved = env.saved()
    assert saved["learning_effects"]["pending"] == ["finalize"]
    warnings = saved["side_effect_warnings"]
    assert "portfolios_unobservable" in warnings
    assert f"judge_nudge_failed:{fail}" in warnings
    assert f"judge_nudge_failed:{unobs}" in warnings
    assert env.calls == ["echo"]

    state["faults"] = False
    second = expired_recovery.recover_expired_predictions()

    assert second["ok"] is True
    saved = env.saved()
    assert saved["learning_effects"]["pending"] == []
    assert saved["learning_effects"]["done"] == ["finalize"]
    assert not saved.get("side_effect_warnings")
    assert sorted(env.calls) == sorted(NAMES)
    assert len(env.calls) == 3
    assert all(_receipted(n) for n in NAMES)
    assert expired_recovery.has_effect_receipt(KEY, "finalize")


class _DuplicateOpenJudge(_FileJudge):
    """Prunes a duplicate open entry of an already-closed position and reports no fresh close."""

    def close_position(self, prediction, actual_pct, outcome):
        book = json.loads(self.book_path.read_text())
        judge = book[self.name]
        if any(p["id"] == "r1" for p in judge["closed_positions"]):
            judge["open_positions"] = [p for p in judge["open_positions"] if p["id"] != "r1"]
            self.book_path.write_text(json.dumps(book))
            return None
        return super().close_position(prediction, actual_pct, outcome)


def _duplicate_book(env):
    book = {
        n: {"open_positions": [], "closed_positions": [{"id": "r1", "netuid": 7, "pnl_pct": 3.0}]}
        for n in NAMES
    }
    book["oracle"]["open_positions"] = [{"id": "r1", "netuid": 7}]
    env.book.write_text(json.dumps(book))


def test_case2_duplicate_open_and_closed_oracle_is_nudged_once_across_two_sweeps(env, monkeypatch):
    monkeypatch.setattr(
        tracker, "all_judges", lambda: [_DuplicateOpenJudge(n, env.book, env.fail_close) for n in NAMES]
    )
    _duplicate_book(env)
    env.row()
    state = {"fail_echo": True}

    def nudge(name, **_kw):
        if state["fail_echo"] and name == "echo":
            raise RuntimeError("nudge blew up")
        env.calls.append(name)
        return 1.0

    monkeypatch.setattr(judge_weights, "nudge_judge", nudge)

    first = expired_recovery.recover_expired_predictions()

    assert first["ok"] is False
    assert json.loads(env.book.read_text())["oracle"]["open_positions"] == []
    assert env.calls == ["oracle", "pulse"]
    assert _receipted("oracle") and _receipted("pulse")

    state["fail_echo"] = False
    second = expired_recovery.recover_expired_predictions()

    assert second["ok"] is True
    assert env.saved()["learning_effects"]["pending"] == []
    assert env.saved()["learning_effects"]["done"] == ["finalize"]
    assert env.calls == ["oracle", "pulse", "echo"]


def test_case2_duplicate_open_entry_that_survives_close_is_never_nudged(env, monkeypatch):
    class _NoPrune(_FileJudge):
        def close_position(self, *_a, **_k):
            return None

    monkeypatch.setattr(tracker, "all_judges", lambda: [_NoPrune(n, env.book, env.fail_close) for n in NAMES])
    _duplicate_book(env)
    env.row()

    first = expired_recovery.recover_expired_predictions()

    assert first["ok"] is False
    assert "oracle" not in env.calls
    assert not _receipted("oracle")
