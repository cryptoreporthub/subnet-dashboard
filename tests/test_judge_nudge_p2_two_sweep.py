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


def _case1_faults(env, monkeypatch, unobs, fail):
    """Sweep-1 faults: `unobs` cannot read its closed position, `fail` raises from its nudge."""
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
    return state


@pytest.mark.parametrize("unobs, fail", [("pulse", "oracle"), ("oracle", "pulse")])
def test_case1_unobservable_judge_that_already_has_a_receipt_is_not_nudged_again(env, monkeypatch, unobs, fail):
    env.positions(closed_names=NAMES)
    env.row()
    expired_recovery.write_effect_receipt(KEY, f"judge_nudge:{unobs}")
    state = _case1_faults(env, monkeypatch, unobs, fail)

    first = expired_recovery.recover_expired_predictions()
    assert first["ok"] is False

    state["faults"] = False
    second = expired_recovery.recover_expired_predictions()

    assert second["ok"] is True
    assert env.saved()["learning_effects"]["done"] == ["finalize"]
    assert unobs not in env.calls
    assert sorted(env.calls) == sorted(n for n in NAMES if n != unobs)


@pytest.mark.parametrize("unobs, fail", [("pulse", "oracle"), ("oracle", "pulse")])
def test_case1_unobservable_judge_that_never_opened_settles_without_a_nudge(env, monkeypatch, unobs, fail):
    env.positions(closed_names=[n for n in NAMES if n != unobs])
    env.row()
    state = _case1_faults(env, monkeypatch, unobs, fail)

    first = expired_recovery.recover_expired_predictions()
    assert first["ok"] is False

    state["faults"] = False
    second = expired_recovery.recover_expired_predictions()

    assert second["ok"] is True
    saved = env.saved()
    assert saved["learning_effects"]["pending"] == []
    assert saved["learning_effects"]["done"] == ["finalize"]
    assert not saved.get("side_effect_warnings")
    assert unobs not in env.calls
    assert sorted(env.calls) == sorted(n for n in NAMES if n != unobs)
    assert not _receipted(unobs)


def test_case2_duplicate_open_entry_of_an_already_receipted_judge_is_pruned_without_a_nudge(env, monkeypatch):
    monkeypatch.setattr(
        tracker, "all_judges", lambda: [_DuplicateOpenJudge(n, env.book, env.fail_close) for n in NAMES]
    )
    _duplicate_book(env)
    env.row()
    expired_recovery.write_effect_receipt(KEY, "judge_nudge:oracle")

    result = expired_recovery.recover_expired_predictions()

    assert result["ok"] is True
    assert json.loads(env.book.read_text())["oracle"]["open_positions"] == []
    assert sorted(env.calls) == ["echo", "pulse"]


def test_case2_unreadable_reread_after_duplicate_prune_is_never_nudged(env, monkeypatch):
    state = {"pruned": False}

    class _PruneThenUnreadable(_DuplicateOpenJudge):
        def close_position(self, *a, **k):
            before = json.loads(self.book_path.read_text())[self.name]["open_positions"]
            result = super().close_position(*a, **k)
            state["pruned"] = state["pruned"] or bool(before)
            return result

    real_observe = portfolios.observe_portfolios

    def observe():
        # The first read is readable; the one right after the prune is not.
        if state["pruned"]:
            state["pruned"] = False
            return {"kind": "unreadable", "data": None, "error": "re-read failed"}
        return real_observe()

    monkeypatch.setattr(portfolios, "observe_portfolios", observe)
    monkeypatch.setattr(
        tracker, "all_judges", lambda: [_PruneThenUnreadable(n, env.book, env.fail_close) for n in NAMES]
    )
    _duplicate_book(env)
    env.row()

    result = expired_recovery.recover_expired_predictions()

    assert result["ok"] is False
    saved = env.saved()
    assert saved["learning_effects"]["pending"] == ["finalize"]
    assert "portfolios_unobservable" in saved["side_effect_warnings"]
    assert "oracle" not in env.calls
    assert not _receipted("oracle")
    assert sorted(env.calls) == ["echo", "pulse"]
