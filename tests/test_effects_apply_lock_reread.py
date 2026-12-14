"""Under the apply lock, a flush or sweep reads the row's markers from the ledger first (PR #1604 round 3, item C).

Disk is never older than memory for a persisted row: the new cycle's stamp is committed before the
flush runs. A concurrent sweep or flush may have marked a sub-effect indeterminate since the caller
loaded its row, so the caller adopts the ledger's markers before it applies anything.
"""

from __future__ import annotations

import json
from copy import deepcopy

from internal.council import resolver
from internal.judges import weights as judge_weights
from internal.learning import expired_recovery, predictions_store
from tests.test_judge_nudge_receipts import (  # noqa: F401
    KEY, _flaky_write, _isolated, _pending_signal_row, _row, _wire, _write,
)


def _disk(ledger):
    return json.loads(ledger.read_text())["resolved"][0]["learning_effects"]


def test_scenario1_a_flush_with_stale_memory_skips_the_signal_a_sweep_marked_indeterminate(_isolated, monkeypatch):
    calls = []
    monkeypatch.setattr(resolver, "nudge_signal_weight", lambda _h, name, *_a, **_k: calls.append(name))
    _write(_isolated, _pending_signal_row())
    _flaky_write(monkeypatch, "signal:rsi", expired_recovery.LearningEffectReceiptsLockTimeout("injected"))
    expired_recovery.recover_expired_predictions()
    assert _disk(_isolated)["indeterminate"] == ["signal:rsi"]

    stale = _pending_signal_row()
    resolver._run_keyed_effect_once(KEY, "signal", lambda: resolver._nudge_signal_weights(stale, True), stale)

    assert calls == ["rsi", "volume"], "rsi was nudged by the sweep and is not nudged again by the flush"


def test_scenario2_a_sweep_with_stale_memory_skips_the_judge_a_flush_marked_indeterminate(_isolated, monkeypatch):
    calls = []
    monkeypatch.setattr(judge_weights, "nudge_judge", lambda name, **_kw: calls.append(name) or 1.0)
    _wire(monkeypatch)
    _write(_isolated, _row())
    real_has = expired_recovery.has_effect_receipt
    state = {"flushed": False}

    def has(key, effect):
        if not state["flushed"]:
            # The live flush nudged oracle and marked it, after the sweep loaded its row.
            state["flushed"] = True
            row = _row()
            row["learning_effects"]["indeterminate"] = ["judge_nudge:oracle"]
            _write(_isolated, row)
        return real_has(key, effect)

    monkeypatch.setattr(expired_recovery, "has_effect_receipt", has)

    expired_recovery.recover_expired_predictions()

    assert "oracle" not in calls
    assert sorted(calls) == ["echo", "pulse"]


def test_scenario3_a_flush_does_not_apply_an_effect_the_sweep_marked_indeterminate(_isolated):
    calls = []
    disk = _row()
    disk["learning_effects"] = {"pending": [], "done": [], "indeterminate": ["expert"], "live": True}
    _write(_isolated, disk)
    stale = _row()
    stale["learning_effects"] = {"pending": ["expert"], "done": [], "indeterminate": [], "live": True}

    receipted = resolver._run_keyed_effect_once(
        KEY, "expert", lambda: calls.append("expert") or resolver.EffectResult.APPLIED, stale
    )

    assert calls == []
    assert receipted is False
    assert stale["learning_effects"]["indeterminate"] == ["expert"]


def test_a_flush_treats_an_effect_the_ledger_holds_as_done_as_receipted(_isolated):
    calls = []
    disk = _row()
    disk["learning_effects"] = {"pending": [], "done": ["expert"], "indeterminate": []}
    _write(_isolated, disk)
    stale = _row()
    stale["learning_effects"] = {"pending": ["expert"], "done": [], "indeterminate": []}

    assert resolver._run_keyed_effect_once(
        KEY, "expert", lambda: calls.append("expert") or resolver.EffectResult.APPLIED, stale
    ) is True
    assert calls == []


def test_an_unpersisted_inline_row_is_neither_rejected_nor_overwritten(_isolated):
    calls = []
    _isolated.write_text(json.dumps({"predictions": [], "resolved": [], "stats": {}}))
    row = _row()
    row["learning_effects"] = {"pending": ["expert"], "done": [], "indeterminate": ["signal:rsi"], "live": True}
    before = deepcopy(row["learning_effects"])

    resolver._run_keyed_effect_once(
        KEY, "expert", lambda: calls.append("expert") or resolver.EffectResult.APPLIED, row
    )

    assert calls == ["expert"]
    assert row["learning_effects"] == before


def test_after_a_regrade_commits_the_flush_adopts_the_new_cycle_markers_not_the_prior_cycle(_isolated):
    calls = []
    prior = _row()
    prior["learning_effects"] = {
        "pending": [], "done": ["expert"], "indeterminate": ["signal:rsi"], "live": True, "judge_nudge": False,
    }
    _write(_isolated, prior)
    before = predictions_store.load_predictions(fail_closed=True)
    after = deepcopy(before)
    regraded = after["resolved"][0]
    expired_recovery.stamp_learning_effects_pending(regraded, ["expert", "finalize"], {"live": True, "judge_nudge": True})
    result = predictions_store.merge_ledger_changes(before, after, caller="resolver", trigger="regrade")
    assert result.outcome is predictions_store.PersistOutcome.APPLIED

    assert resolver._run_keyed_effect_once(
        KEY, "expert", lambda: calls.append("expert") or resolver.EffectResult.APPLIED, regraded
    ) is True

    # Gemini ruling (PR #1604 comment 7476226844): done is monotonic and a name in done is never re-pended.
    assert calls == [], "expert is already in done, so the new cycle does not run it again"
    effects = regraded["learning_effects"]
    assert effects["done"] == ["expert"]
    assert effects["pending"] == ["finalize"]
    assert effects["indeterminate"] == []
    assert effects["judge_nudge"] is True


def test_adopt_ledger_effects_does_not_resurrect_a_settled_sub_effect_into_indeterminate():
    row = {"learning_effects": {"pending": [], "done": [], "indeterminate": ["signal:rsi", "signal:macd"]}}
    fresh = {"pending": [], "done": ["signal:rsi"], "indeterminate": []}
    expired_recovery.adopt_ledger_effects(row, fresh)
    assert row["learning_effects"]["indeterminate"] == ["signal:macd"]
    assert row["learning_effects"]["done"] == ["signal:rsi"]


def test_a_flush_does_not_run_an_effect_the_in_memory_row_marks_indeterminate_when_the_ledger_does_not(_isolated):
    calls = []
    disk = _row()
    disk["learning_effects"] = {"pending": ["expert"], "done": [], "indeterminate": [], "live": True}
    _write(_isolated, disk)
    memory = _row()
    memory["learning_effects"] = {"pending": [], "done": [], "indeterminate": ["expert"], "live": True}

    receipted = resolver._run_keyed_effect_once(
        KEY, "expert", lambda: calls.append("ran4") or resolver.EffectResult.APPLIED, memory
    )

    assert calls == []
    assert receipted is False


def test_an_inline_row_with_no_ledger_entry_does_not_run_an_effect_its_memory_marks_indeterminate(_isolated):
    calls = []
    _isolated.write_text(json.dumps({"predictions": [], "resolved": [], "stats": {}}))
    row = _row()
    row["learning_effects"] = {"pending": [], "done": [], "indeterminate": ["expert"], "live": True}

    receipted = resolver._run_keyed_effect_once(
        KEY, "expert", lambda: calls.append("expert") or resolver.EffectResult.APPLIED, row
    )

    assert calls == []
    assert receipted is False


def test_an_inline_row_with_no_ledger_entry_and_no_mark_runs_the_effect(_isolated):
    calls = []
    _isolated.write_text(json.dumps({"predictions": [], "resolved": [], "stats": {}}))
    row = _row()
    row["learning_effects"] = {"pending": ["expert"], "done": [], "indeterminate": [], "live": True}

    resolver._run_keyed_effect_once(
        KEY, "expert", lambda: calls.append("expert") or resolver.EffectResult.APPLIED, row
    )

    assert calls == ["expert"]
