"""Which finalize warnings keep the finalize effect pending.

Gemini repro Q10 (PR #1604 round 3): portfolios_unobservable and on_prediction_resolved mean a judge
close or the judge hook failed, yet finalize was receipted APPLIED. A failed sink (trace, trail,
pick history) never blocks it, because the sweep cannot redo a sink with nothing to repair.
"""

from __future__ import annotations

import json

import pytest

from internal.council import pick_history, prediction_trace, resolver
from internal.judges import portfolios
from internal.learning import expired_recovery, predictions_store, trail_events

KEY = ("id", "r1")


@pytest.mark.parametrize(
    "warnings",
    [["portfolios_unobservable"], ["on_prediction_resolved"], ["judge_nudge_failed:oracle"], ["pick_history_finalize", "on_prediction_resolved"]],
)
def test_gemini_repro_q10_retryable_warnings_fail_finalize(warnings):
    assert resolver._finalize_result(warnings) is resolver.EffectResult.FAILED


@pytest.mark.parametrize(
    "warnings",
    [[], ["pick_history_finalize"], ["record_prediction_resolved"], ["emit_prediction_resolved"], ["pick_history_finalize", "emit_prediction_resolved"]],
)
def test_sink_only_warnings_do_not_fail_finalize(warnings):
    assert resolver._finalize_result(warnings) is resolver.EffectResult.APPLIED


def test_a_revoke_still_outranks_a_retryable_warning(monkeypatch):
    monkeypatch.setattr(resolver, "_cycle_writes_revoked_safe", lambda: True)
    assert resolver._finalize_result(["on_prediction_resolved"]) is resolver.EffectResult.SKIPPED


def test_gemini_repro_q10_a_failing_judge_hook_leaves_finalize_unreceipted(tmp_path, monkeypatch):
    monkeypatch.setenv("LEARNING_EFFECT_RECEIPTS_PATH", str(tmp_path / "receipts.json"))
    monkeypatch.setattr(prediction_trace, "record_prediction_resolved", lambda *_a, **_k: None)
    monkeypatch.setattr(trail_events, "emit_prediction_resolved", lambda *_a, **_k: None)
    monkeypatch.setattr(pick_history, "finalize_from_prediction", lambda *_a, **_k: None)

    def boom(*_a, **_k):
        raise RuntimeError("boom")

    monkeypatch.setattr(resolver, "on_prediction_resolved", boom)
    row = {"id": "r1", "netuid": 7, "outcome": "hit", "correct": True, "actual_pct": 3.0}

    receipted = resolver._run_keyed_effect_once(
        KEY, "finalize", lambda: resolver._finalize_effects_deferred(row, apply_judge_nudge=True), row
    )

    assert receipted is False
    assert not expired_recovery.has_effect_receipt(KEY, "finalize")
    assert row["side_effect_warnings"] == ["on_prediction_resolved"]


def test_a_failing_pick_history_sink_still_receipts_finalize(tmp_path, monkeypatch):
    monkeypatch.setenv("LEARNING_EFFECT_RECEIPTS_PATH", str(tmp_path / "receipts.json"))
    monkeypatch.setattr(prediction_trace, "record_prediction_resolved", lambda *_a, **_k: None)
    monkeypatch.setattr(trail_events, "emit_prediction_resolved", lambda *_a, **_k: None)
    monkeypatch.setattr(resolver, "on_prediction_resolved", lambda *_a, **_k: {"judges": {}})

    def boom(*_a, **_k):
        raise RuntimeError("history down")

    monkeypatch.setattr(pick_history, "finalize_from_prediction", boom)
    row = {"id": "r1", "netuid": 7, "outcome": "hit", "correct": True, "actual_pct": 3.0}

    receipted = resolver._run_keyed_effect_once(
        KEY, "finalize", lambda: resolver._finalize_effects_deferred(row, apply_judge_nudge=True), row
    )

    assert receipted is True
    assert expired_recovery.has_effect_receipt(KEY, "finalize")
    assert row["side_effect_warnings"] == ["pick_history_finalize"]
