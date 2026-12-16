"""#1729 unit 4: the hero spotlight treats only a bearish expert as a directional conflict."""

from __future__ import annotations

import pytest

from internal.learning.dpick_spotlight import attach_hero_spotlight_from_weighing_rows

WEIGHING_ROWS = [
    {
        "netuid": 25,
        "name": "Mainframe",
        "conviction": 89,
        "judge_long": True,
        "judge_scores": {"oracle": {"score": 0.9, "confidence": 0.9}},
    }
]


def _hold_with_expert(signal_impact):
    expert = {
        "subnet": {"netuid": 13, "name": "Data Universe"},
        "final_confidence": 0.58,
    }
    if signal_impact is not None:
        expert["signal_impact"] = signal_impact
    return {"action": "HOLD", "candidate": expert, "reason": "Low confidence"}, expert


@pytest.mark.parametrize(
    "signal_impact",
    [None, {}, {"net_direction": "neutral", "net_predicted_pct": 0.0}],
    ids=["missing", "empty", "neutral"],
)
def test_missing_or_neutral_direction_is_not_a_bearish_conflict(signal_impact):
    payload, expert = _hold_with_expert(signal_impact)
    out = attach_hero_spotlight_from_weighing_rows(payload, WEIGHING_ROWS)
    assert out is payload
    assert out.get("candidate") is expert
    assert "hero_spotlight_source" not in out


def test_bearish_expert_is_replaced_by_weighing_lead():
    payload, _ = _hold_with_expert({"net_direction": "bearish", "net_predicted_pct": -0.5})
    out = attach_hero_spotlight_from_weighing_rows(payload, WEIGHING_ROWS)
    assert out.get("hero_spotlight_source") == "judge_long"
