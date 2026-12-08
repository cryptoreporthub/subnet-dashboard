"""A judge is nudged only for a position it closed (or held closed with a stamped failure), once.

Gemini Q4 / A3 (PR #1604 round 3). The judges here read and write the real portfolios file, and
each sweep reloads the ledger and the receipt journal from disk, so no state survives in memory.
"""

from __future__ import annotations

import json
import logging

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
        except FileNotFoundError:
            return None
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


def test_settling_a_receipted_finalize_keeps_the_stamp_on_the_row(env):
    env.positions(closed_names=NAMES)
    env.row(side_effect_warnings=["judge_nudge_failed:echo"])
    row = env.saved()

    expired_recovery._move_effect_on_ledger(row, "finalize")

    saved = env.saved()
    assert saved["side_effect_warnings"] == ["judge_nudge_failed:echo"]
    assert saved["learning_effects"]["pending"] == []
    assert saved["learning_effects"]["done"] == ["finalize"]


def test_a_already_closed_in_the_same_sweep_is_not_nudged_again(env):
    env.positions(open_names=NAMES)
    env.row()

    _resolve(env.saved())
    assert sorted(env.calls) == sorted(NAMES)

    env.calls.clear()
    stale = {**env.saved(), "side_effect_warnings": [f"judge_nudge_failed:{n}" for n in NAMES]}
    summary = _resolve(stale)

    assert env.calls == []
    assert "judge_nudge_failed" not in summary


def test_c_close_raised_and_still_open_leaves_no_receipt_and_the_next_sweep_retries(env):
    env.positions(open_names=NAMES)
    env.row()
    env.fail_close["oracle"] = True

    first = expired_recovery.recover_expired_predictions()

    assert first["ok"] is not True or env.saved()["learning_effects"]["pending"] == ["finalize"]
    assert env.saved()["learning_effects"]["pending"] == ["finalize"]
    assert not expired_recovery.has_effect_receipt(KEY, "finalize")
    assert not _receipted("oracle")
    assert "oracle" not in env.calls
    assert json.loads(env.book.read_text())["oracle"]["open_positions"], "the position must still be open"

    env.fail_close["oracle"] = False
    env.calls.clear()
    second = expired_recovery.recover_expired_predictions()

    assert second["ok"] is True
    assert env.calls.count("oracle") == 1
    assert _receipted("oracle")
    assert expired_recovery.has_effect_receipt(KEY, "finalize")


def test_d_a_clean_close_nudges_once_and_a_replay_does_not_nudge_again(env):
    env.positions(open_names=NAMES)
    env.row()

    first = expired_recovery.recover_expired_predictions()
    assert first["ok"] is True
    assert sorted(env.calls) == sorted(NAMES)
    assert all(_receipted(n) for n in NAMES)

    env.calls.clear()
    row = env.saved()
    _resolve({**row, "side_effect_warnings": [f"judge_nudge_failed:{n}" for n in NAMES]})
    expired_recovery.recover_expired_predictions()

    assert env.calls == []


def test_crash_between_the_nudge_and_its_receipt_leaves_the_nudge_applied_and_finalize_pending(env, monkeypatch):
    env.positions(open_names=NAMES)
    env.row()
    real_write = expired_recovery.write_effect_receipt

    def die_on_oracle(row_key, effect):
        if effect == "judge_nudge:oracle":
            raise ProcessDied()
        return real_write(row_key, effect)

    monkeypatch.setattr(expired_recovery, "write_effect_receipt", die_on_oracle)

    with pytest.raises(ProcessDied):
        expired_recovery.recover_expired_predictions()

    assert env.calls == ["oracle"], "the nudge ran once before the crash"
    assert not _receipted("oracle")
    assert not expired_recovery.has_effect_receipt(KEY, "finalize")
    assert env.saved()["learning_effects"]["pending"] == ["finalize"]
    assert json.loads(env.book.read_text())["oracle"]["closed_positions"], "the close was durable"

    monkeypatch.setattr(expired_recovery, "write_effect_receipt", real_write)
    env.calls.clear()
    expired_recovery.recover_expired_predictions()

    # Accepted residual, the window the sweep already documents: oracle holds the row closed with no
    # receipt, so it owes a nudge and is nudged a second time. echo and pulse close now, so they are
    # nudged, and finalize completes.
    assert env.calls == ["oracle", "echo", "pulse"]
    assert expired_recovery.has_effect_receipt(KEY, "finalize")


def test_b_never_opened_judges_do_not_block_the_sweep_from_settling_finalize(env):
    env.positions(closed_names=("echo", "pulse"))
    env.row(side_effect_warnings=["judge_nudge_failed:oracle", "judge_nudge_failed:echo"])

    result = expired_recovery.recover_expired_predictions()

    assert result["ok"] is True
    assert env.calls == ["echo"]
    assert not _receipted("oracle")
    assert expired_recovery.has_effect_receipt(KEY, "finalize")


def test_finding1_a_stamped_judge_with_no_position_in_a_readable_book_is_terminal_and_warns(env, caplog):
    env.positions()
    env.row(side_effect_warnings=["judge_nudge_failed:oracle"])

    with caplog.at_level("WARNING"):
        result = expired_recovery.recover_expired_predictions()

    assert result["ok"] is True
    assert env.calls == []
    assert not _receipted("oracle")
    assert expired_recovery.has_effect_receipt(KEY, "finalize")
    saved = env.saved()
    assert saved["learning_effects"]["pending"] == []
    assert "finalize" in saved["learning_effects"]["done"]
    assert "judge_nudge_failed:oracle" not in (saved.get("side_effect_warnings") or [])
    warned = [r for r in caplog.records if r.levelname == "WARNING" and "oracle" in r.getMessage()]
    assert warned, "a stamped judge with no position must log a WARNING that names it"

    again = expired_recovery.recover_expired_predictions()
    assert again["ok"] is True
    assert env.calls == []
    assert "finalize" in env.saved()["learning_effects"]["done"]


def test_finding1_a_stamped_judge_in_a_missing_book_stays_pending_with_its_warnings(env):
    assert not env.book.exists()
    env.row(side_effect_warnings=["judge_nudge_failed:oracle"])

    result = expired_recovery.recover_expired_predictions()

    assert result["ok"] is False
    assert result["reason"] == "judge_close_incomplete"
    assert env.calls == []
    assert not _receipted("oracle")
    assert not expired_recovery.has_effect_receipt(KEY, "finalize")
    saved = env.saved()
    assert saved["learning_effects"]["pending"] == ["finalize"]
    warnings = saved.get("side_effect_warnings") or []
    assert "judge_nudge_failed:oracle" in warnings
    assert "portfolios_unobservable" in warnings

    again = expired_recovery.recover_expired_predictions()
    assert again["ok"] is False
    assert env.calls == []
    assert env.saved()["learning_effects"]["pending"] == ["finalize"]
    assert env.saved()["side_effect_warnings"] == warnings


def test_finding1_an_unstamped_row_in_a_missing_book_stays_pending_and_writes_no_finalize_receipt(env):
    assert not env.book.exists()
    env.row()

    result = expired_recovery.recover_expired_predictions()

    assert result["ok"] is False
    assert env.calls == []
    assert not expired_recovery.has_effect_receipt(KEY, "finalize")
    assert env.saved()["learning_effects"]["pending"] == ["finalize"]


def test_finding1_a_stamped_judge_in_an_unreadable_book_stays_pending_with_its_warnings(env):
    env.book.write_text("{not json")
    env.row(side_effect_warnings=["judge_nudge_failed:oracle"])

    result = expired_recovery.recover_expired_predictions()

    # The sweep refuses an unreadable book before it runs any effect, so the row is untouched.
    assert result["ok"] is False
    assert result["reason"] == "portfolio_unobservable"
    assert env.calls == []
    assert not _receipted("oracle")
    assert not expired_recovery.has_effect_receipt(KEY, "finalize")
    saved = env.saved()
    assert saved["learning_effects"]["pending"] == ["finalize"]
    assert saved["side_effect_warnings"] == ["judge_nudge_failed:oracle"]

    again = expired_recovery.recover_expired_predictions()
    assert again["ok"] is False
    assert env.calls == []
    assert env.saved() == saved


def test_gemini_repro_q5_a_legacy_retry_grades_with_the_pnl_of_the_closed_position(env, monkeypatch):
    # A legacy row has no judge_scores_at_creation, so the nudge sign and scale come from the position pnl.
    seen = []

    def nudge(name, correct, **kw):
        seen.append((name, correct, kw["scale"]))
        if len(seen) == 1:
            raise OSError("disk full")
        return 1.0

    monkeypatch.setattr(judge_weights, "nudge_judge", nudge)

    class _Close(_FileJudge):
        def close_position(self, *_a, **_k):
            return {"id": "r1", "netuid": 7, "pnl_pct": -1.5}

    monkeypatch.setattr(tracker, "all_judges", lambda: [_Close("oracle", env.book)])
    env.book.write_text(json.dumps({"oracle": {"open_positions": [], "closed_positions": [{"id": "r1", "netuid": 7, "pnl_pct": -1.5}]}}))
    env.row()
    row = env.saved()
    row.pop("learning_effects")

    first = tracker.on_prediction_resolved(row, apply_judge_nudge=True)
    assert first["judge_nudge_failed"] == ["oracle"]
    # Attempt 1 saw the closed position: it was a loss, so the judge was wrong although the market hit.
    assert seen[0][1] is False

    class _Already(_Close):
        def close_position(self, *_a, **_k):
            return None

    monkeypatch.setattr(tracker, "all_judges", lambda: [_Already("oracle", env.book)])
    tracker.on_prediction_resolved(row, apply_judge_nudge=True, retry_nudge=("oracle",))

    assert seen[1] == seen[0]


def test_gemini_repro_q4_a_lost_stamp_after_a_live_failure_still_nudges_only_the_failed_judge(env, monkeypatch):
    # Live flush: oracle's nudge fails, echo and pulse apply. Both ledger writes that would stamp the
    # failure raise, so the row is left with no stamp. The sweep must still nudge oracle, and only oracle.
    from types import SimpleNamespace

    env.positions(open_names=NAMES)
    env.row()
    row = env.saved()
    state = {"fail_oracle": True}

    def nudge(name, **_kw):
        env.calls.append(name)
        if name == "oracle" and state["fail_oracle"]:
            raise OSError("disk full")
        return 1.0

    monkeypatch.setattr(judge_weights, "nudge_judge", nudge)
    real_move = expired_recovery.move_effects_on_ledger

    def no_ledger_write(*_a, **_k):
        raise RuntimeError("ledger write refused")

    monkeypatch.setattr(expired_recovery, "move_effects_on_ledger", no_ledger_write)
    deferral = resolver._LearningDeferral()
    deferral.items.append(
        (KEY, "finalize", lambda: resolver._finalize_effects_deferred(row, apply_judge_nudge=True), row)
    )
    token = resolver._learning_deferral.set(deferral)
    try:
        resolver._flush_deferred_learning(deferral, SimpleNamespace(conflicts=()))
    finally:
        resolver._learning_deferral.reset(token)

    assert env.calls == ["oracle", "echo", "pulse"]
    assert "side_effect_warnings" not in env.saved()
    assert not expired_recovery.has_effect_receipt(KEY, "finalize")

    monkeypatch.setattr(expired_recovery, "move_effects_on_ledger", real_move)
    env.calls.clear()
    monkeypatch.setattr(judge_weights, "nudge_judge", lambda name, **_kw: env.calls.append(name) or 1.0)
    result = expired_recovery.recover_expired_predictions()

    assert result["ok"] is True
    assert env.calls == ["oracle"]
    assert _receipted("oracle")
    assert expired_recovery.has_effect_receipt(KEY, "finalize")


def _flaky_write(monkeypatch, effect, exc):
    """Fail the first receipt write for ``effect`` with ``exc``; every other write is real."""
    real_write = expired_recovery.write_effect_receipt
    armed = {"on": True}

    def write(row_key, name):
        if armed["on"] and name == effect:
            armed["on"] = False
            raise exc
        return real_write(row_key, name)

    monkeypatch.setattr(expired_recovery, "write_effect_receipt", write)


def _assert_one_nudge_per_judge_and_settled(env):
    assert sorted(env.calls) == sorted(NAMES)
    assert all(_receipted(n) for n in NAMES)
    assert expired_recovery.has_effect_receipt(KEY, "finalize")
    effects = env.saved()["learning_effects"]
    assert effects["pending"] == []
    assert effects["indeterminate"] == []


def test_finding2_a_receipt_lock_timeout_after_a_judge_nudge_does_not_nudge_that_judge_again(env, monkeypatch):
    env.positions(open_names=NAMES)
    env.row()
    _flaky_write(monkeypatch, "judge_nudge:oracle", expired_recovery.LearningEffectReceiptsLockTimeout("injected"))

    first = expired_recovery.recover_expired_predictions()

    after_first = env.saved()["learning_effects"]
    second = expired_recovery.recover_expired_predictions()

    assert sorted(env.calls) == sorted(NAMES), "each judge is nudged exactly once across both sweeps"
    assert first["ok"] is False
    assert first["reason"] == "receipts_lock_timeout"
    assert after_first["pending"] == ["finalize"]
    assert after_first["indeterminate"] == ["judge_nudge:oracle"]
    assert second["ok"] is True
    _assert_one_nudge_per_judge_and_settled(env)


def test_finding2_a_failed_receipt_write_after_a_judge_nudge_does_not_nudge_that_judge_again(env, monkeypatch):
    env.positions(open_names=NAMES)
    env.row()
    _flaky_write(monkeypatch, "judge_nudge:oracle", OSError("disk full"))
    # Something else ends the first sweep with finalize still pending and no stamp, the case where a
    # replay falls back to nudging every judge that holds the row closed with no receipt.
    real_has = expired_recovery.has_effect_receipt
    armed = {"on": True}

    def has(row_key, name):
        if armed["on"] and name == "judge_nudge:echo":
            armed["on"] = False
            raise expired_recovery.LearningEffectReceiptsLockTimeout("injected")
        return real_has(row_key, name)

    monkeypatch.setattr(expired_recovery, "has_effect_receipt", has)

    first = expired_recovery.recover_expired_predictions()

    after_first = env.saved()["learning_effects"]
    second = expired_recovery.recover_expired_predictions()

    assert sorted(env.calls) == sorted(NAMES), "each judge is nudged exactly once across both sweeps"
    assert first["ok"] is False
    assert after_first["indeterminate"] == ["judge_nudge:oracle"]
    assert second["ok"] is True
    _assert_one_nudge_per_judge_and_settled(env)


def test_finding2_a_judge_marked_indeterminate_is_not_nudged_even_while_its_receipt_is_unsettled(env):
    env.positions(closed_names=NAMES)
    env.row(side_effect_warnings=["judge_nudge_failed:oracle"])
    row = env.saved()
    row["learning_effects"]["indeterminate"] = ["judge_nudge:oracle"]

    summary = tracker.on_prediction_resolved(row, apply_judge_nudge=True, retry_nudge=("oracle",))

    assert env.calls == []
    assert "judge_nudge_failed" not in summary
    assert not _receipted("oracle")


def test_finding2_when_the_indeterminate_mark_also_fails_the_judge_nudge_is_not_repeated_in_this_pass(env, monkeypatch, caplog):
    # Residual, accepted: the mark is the only durable record of a nudge whose receipt failed. If it
    # cannot land either, a LATER sweep that reloads the row from the ledger can nudge this judge
    # again. Within this pass the row carries the mark in memory, the write is tried twice, the
    # failure is logged at ERROR, and the remaining judges still run.
    env.positions(open_names=NAMES)
    env.row()
    _flaky_write(monkeypatch, "judge_nudge:oracle", OSError("disk full"))
    marks = []

    def broken_mark(row, effect, **_kw):
        marks.append(effect)
        raise RuntimeError("ledger lock timeout")

    monkeypatch.setattr(expired_recovery, "_mark_effect_indeterminate", broken_mark)
    row = env.saved()

    with caplog.at_level("ERROR"):
        summary = tracker.on_prediction_resolved(row, apply_judge_nudge=True)

    assert marks == ["judge_nudge:oracle", "judge_nudge:oracle"]
    assert sorted(env.calls) == sorted(NAMES)
    assert "judge_nudge_failed" not in summary
    assert row["learning_effects"]["indeterminate"] == ["judge_nudge:oracle"]
    assert any(r.levelname == "ERROR" and "oracle" in r.getMessage() for r in caplog.records)
    assert not _receipted("oracle")


def test_finding2_a_live_flush_marks_the_judge_before_it_releases_the_apply_lock(env, monkeypatch):
    # The flush holds the apply lock while the judge nudges. A mark that took the ledger lock in the
    # opposite order would hang here, so the pass also shows the two locks do not invert.
    env.positions(open_names=NAMES)
    env.row()
    row = env.saved()
    _flaky_write(monkeypatch, "judge_nudge:oracle", expired_recovery.LearningEffectReceiptsLockTimeout("injected"))

    with pytest.raises(resolver._FlushStopped):
        resolver._run_keyed_effect_once(
            KEY, "finalize", lambda: resolver._finalize_effects_deferred(row, apply_judge_nudge=True), row
        )

    assert env.calls == ["oracle"]
    assert env.saved()["learning_effects"]["indeterminate"] == ["judge_nudge:oracle"]
    second = expired_recovery.recover_expired_predictions()
    assert second["ok"] is True
    _assert_one_nudge_per_judge_and_settled(env)


def _strand_finalize_after_oracle(monkeypatch):
    """First sweep: oracle's receipt write fails (OSError), then echo's pre-nudge receipt check times out."""
    _flaky_write(monkeypatch, "judge_nudge:oracle", OSError("disk full"))
    real_has = expired_recovery.has_effect_receipt
    armed = {"on": True}

    def has(row_key, name):
        if armed["on"] and name == "judge_nudge:echo":
            armed["on"] = False
            raise expired_recovery.LearningEffectReceiptsLockTimeout("injected")
        return real_has(row_key, name)

    monkeypatch.setattr(expired_recovery, "has_effect_receipt", has)


def test_finding2_residual_with_no_durable_mark_a_later_sweep_nudges_that_judge_a_second_time(env, monkeypatch):
    # Measured residual, accepted. Needs three things together: the nudge applied, its receipt write
    # failed, AND the indeterminate mark failed twice, with finalize left pending and unstamped. Any one
    # of them landing keeps it to one nudge (see the finding2 tests above).
    # KNOWN GAP, not intended behaviour. Invert this assertion when the nudge/receipt gap is closed (follow-up: atomic idempotency ledger).
    env.positions(open_names=NAMES)
    env.row()
    monkeypatch.setattr(expired_recovery, "_mark_effect_indeterminate", lambda *_a: (_ for _ in ()).throw(RuntimeError("ledger lock timeout")))
    _strand_finalize_after_oracle(monkeypatch)

    first = expired_recovery.recover_expired_predictions()
    second = expired_recovery.recover_expired_predictions()

    assert first["ok"] is False
    assert second["ok"] is True
    assert env.calls.count("oracle") == 2
    assert env.calls.count("echo") == 1 and env.calls.count("pulse") == 1


def test_finding2_a_bare_receipt_failure_with_a_failed_mark_does_not_nudge_twice_when_finalize_completes(env, monkeypatch):
    env.positions(open_names=NAMES)
    env.row()
    monkeypatch.setattr(expired_recovery, "_mark_effect_indeterminate", lambda *_a: (_ for _ in ()).throw(RuntimeError("ledger lock timeout")))
    _flaky_write(monkeypatch, "judge_nudge:oracle", OSError("disk full"))

    first = expired_recovery.recover_expired_predictions()
    second = expired_recovery.recover_expired_predictions()

    assert first["ok"] is True and second["ok"] is True
    assert sorted(env.calls) == sorted(NAMES)


def _finalize_directly(row, **kw):
    return resolver.atomic_finalize_resolution(
        row, actual_pct=3.0, outcome="hit", correct=True, resolved_price=103.0,
        resolved_at="2026-07-01T12:00:00Z", **kw,
    )


def test_fix3_the_no_stamp_fallback_in_a_missing_book_stays_pending_and_writes_no_finalize_receipt(env):
    assert not env.book.exists()
    env.row()
    row = env.saved()

    out = _finalize_directly(row, allow_no_stamp_fallback=True)

    assert "portfolios_unobservable" in out["side_effect_warnings"]
    assert resolver._finalize_result(out["side_effect_warnings"]) is not resolver.EffectResult.APPLIED
    assert env.calls == []
    assert not expired_recovery.has_effect_receipt(KEY, "finalize")


def test_fix3_the_no_stamp_fallback_with_no_position_in_a_readable_book_settles_as_never_opened_and_warns(env, caplog):
    env.positions()
    env.row()
    row = env.saved()

    with caplog.at_level("WARNING"):
        out = _finalize_directly(row, allow_no_stamp_fallback=True)

    assert not out.get("side_effect_warnings")
    assert resolver._finalize_result(out.get("side_effect_warnings") or []) is resolver.EffectResult.APPLIED
    assert env.calls == []
    assert not any(_receipted(n) for n in NAMES)
    warned = [r for r in caplog.records if r.levelname == "WARNING" and "never opened" in r.getMessage()]
    assert warned, "a judge with no position in a readable book must log a WARNING"


def test_a_live_resolve_with_no_stamp_and_no_position_in_a_readable_book_does_not_warn(env, caplog):
    env.positions()
    env.row()
    row = env.saved()

    with caplog.at_level("DEBUG"):
        out = _finalize_directly(row, allow_no_stamp_fallback=False)

    assert not out.get("side_effect_warnings")
    assert env.calls == []
    noisy = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING and "never opened" in r.getMessage()]
    assert noisy == []
