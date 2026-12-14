"""A refused soul-map write behind a judge nudge is a failure, not a quiet None.

Gemini Q9 (PR #1604 round 3): LOCK_WAIT_FAILED made nudge_judge return None, so the tracker
reported no failed judges and finalize was receipted APPLIED with the weights never moved.
"""

from __future__ import annotations

import json

import pytest

import internal.store.soul_map_io as soul_map_io
from internal.council.weights import SoulMapWriteRefused
from internal.judges import tracker
from internal.judges.weights import _LEARNING_MIN_WEIGHT, load_judge_weights, nudge_judge, save_judge_weights

NAMES = ("oracle", "echo", "pulse")


def _refuse(outcome):
    return lambda *_a, **_k: soul_map_io.WriteResult(outcome, None)


@pytest.mark.parametrize("outcome", [soul_map_io.WriteOutcome.LOCK_WAIT_FAILED, soul_map_io.WriteOutcome.REPLACE_FAILED])
def test_gemini_repro_q9_refused_write_raises_when_asked(tmp_path, monkeypatch, outcome):
    path = tmp_path / "soul_map.json"
    path.write_text(json.dumps({"judge_weights": {"oracle": 0.35, "echo": 0.30, "pulse": 0.35}}))
    before = load_judge_weights(str(path))
    monkeypatch.setattr(soul_map_io, "write_soul_map", _refuse(outcome))

    with pytest.raises(SoulMapWriteRefused):
        nudge_judge("oracle", True, path=str(path), raise_on_refused=True)
    assert nudge_judge("oracle", True, path=str(path)) is None
    assert load_judge_weights(str(path)) == before


def test_gemini_repro_q9_clamped_noop_is_not_a_refusal(tmp_path):
    path = tmp_path / "soul_map.json"
    save_judge_weights({"oracle": _LEARNING_MIN_WEIGHT, "echo": 1.0, "pulse": 1.0}, path=str(path))
    assert nudge_judge("oracle", False, path=str(path), raise_on_refused=True) is None


class _Judge:
    def __init__(self, name):
        self.name = name

    def close_position(self, _prediction, actual_pct, outcome):
        return {"pnl_pct": 1.0}

    def record_postmortem(self, *_a, **_k):
        return None


def _row():
    return {
        "id": "q9", "netuid": 7, "outcome": "hit", "correct": True, "actual_pct": 3.0,
        "direction": "up", "predicted_pct": 5.0, "expert": "quant",
    }


def test_gemini_repro_q9_refused_write_reports_every_judge_as_failed(tmp_path, monkeypatch):
    monkeypatch.setattr(tracker, "all_judges", lambda: [_Judge(n) for n in NAMES])
    monkeypatch.setattr("internal.judges.weights.SOUL_MAP_PATH", str(tmp_path / "soul_map.json"))
    monkeypatch.setattr(soul_map_io, "write_soul_map", _refuse(soul_map_io.WriteOutcome.LOCK_WAIT_FAILED))

    summary = tracker.on_prediction_resolved(_row())

    assert summary["judge_nudge_failed"] == list(NAMES)
