"""A new grade cycle restamps the learning-effect marker from scratch (PR #1604 round 3, item A).

A same-cycle restamp keeps an indeterminate sub-effect because its caller passes it in ``extras``
(the inline resolve does). A new cycle passes nothing, so its stale indeterminate list is dropped.
"""

from __future__ import annotations

import json

from internal.council import replay, resolver
from tests.test_judge_nudge_receipts import _isolated, _signal_row  # noqa: F401
from internal.learning import expired_recovery


def _stale():
    return {
        "id": "r1", "netuid": 7,
        "learning_effects": {
            "pending": ["finalize"], "done": ["expert"], "indeterminate": ["judge_nudge:oracle"],
            "live": True, "judge_nudge": True,
        },
    }


def test_new_cycle_restamp_replaces_stale_pending_indeterminate_and_flags():
    row = _stale()
    expired_recovery.stamp_learning_effects_pending(
        row, ["expert", "finalize", "signal"], {"live": True, "judge_nudge": False}
    )
    effects = row["learning_effects"]
    # Gemini ruling (PR #1604 comment 7476226844): done is monotonic and a name in done is never re-pended.
    assert effects["pending"] == ["finalize", "signal"]
    assert effects["indeterminate"] == []
    assert effects["judge_nudge"] is False
    assert effects["done"] == ["expert"]


def test_same_cycle_restamp_keeps_the_indeterminate_sub_effect_its_caller_passes():
    row = _stale()
    row["learning_effects"]["indeterminate"] = ["signal:rsi"]
    expired_recovery.stamp_learning_effects_pending(
        row, ["scenario"], {"live": True, "judge_nudge": True, "indeterminate": ["signal:rsi"]}
    )
    effects = row["learning_effects"]
    assert effects["pending"] == ["scenario"]
    assert effects["indeterminate"] == ["signal:rsi"]


def test_replay_drops_the_stale_marker_and_warnings_of_the_prior_cycle(tmp_path):
    ledger = tmp_path / "predictions.json"
    row = _stale()
    row.update({"status": "resolved", "side_effect_warnings": ["judge_nudge_failed:oracle"], "created_at": "2026-07-01T00:00:00Z"})
    ledger.write_text(json.dumps({"predictions": [], "resolved": [row], "stats": {}}))
    out = replay.replay_predictions(
        predictions_path=str(ledger), portfolios_path=str(tmp_path / "p.json"), persist=False
    )
    rows = out["predictions"] + out["resolved"]
    assert rows, "replay returned no rows"
    for r in rows:
        assert "side_effect_warnings" not in r
        assert "learning_effects" not in r


def test_inline_resolve_keeps_a_judge_marked_indeterminate_in_this_cycle_when_other_effects_stay_pending(
    _isolated, monkeypatch
):
    # Only the inline stamp's extras carry the mark through the restamp. Dropping it would
    # let the next sweep nudge that judge a second time.
    monkeypatch.setattr(resolver, "_in_replay_mode", lambda: False)
    monkeypatch.setattr(resolver, "nudge_signal_weight", lambda *_a, **_k: None)
    monkeypatch.setattr(resolver, "_stamp_and_nudge_expert", lambda *_a, **_k: ("quant", resolver.EffectResult.APPLIED))
    monkeypatch.setattr(resolver, "_apply_impact_guarded", lambda *_a, **_k: resolver.EffectResult.APPLIED)
    monkeypatch.setattr(resolver, "_record_scenario_outcome", lambda *_a, **_k: resolver.EffectResult.FAILED)

    def finalize(prediction, **_kw):
        expired_recovery.mark_applied_effect_indeterminate(prediction, "judge_nudge:oracle")
        return []

    monkeypatch.setattr(resolver, "atomic_finalize_resolution", finalize)
    row = _signal_row()
    for graded in ("learning_effects", "status", "outcome", "correct", "actual_pct", "resolved_price", "resolved_at"):
        row.pop(graded)

    resolver.resolve_prediction(row, current_price=103.0)

    assert row["learning_effects"]["pending"] == ["scenario"]
    assert row["learning_effects"]["indeterminate"] == ["judge_nudge:oracle"]
