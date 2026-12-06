"""A ledger move or indeterminate stamp must not drop the other learning-effect markers from the in-memory row.

PR #1604 unit B (Gemini EXPREC-1).
"""

from __future__ import annotations

import json

import pytest

from internal.learning import expired_recovery, predictions_store

SIGNALS = {"conviction": 0.7, "tags": ["a", "b"]}


def _seeded_row():
    return {
        "id": "r1", "netuid": 7, "status": "resolved", "outcome": "hit", "correct": True,
        "resolved_at": "2026-07-01T12:00:00Z",
        "learning_effects": {
            "pending": ["finalize"], "done": [], "indeterminate": [],
            "live": True, "judge_nudge": True, "scenario_signals": dict(SIGNALS),
        },
    }


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    path = tmp_path / "predictions.json"
    monkeypatch.setattr(predictions_store, "PREDICTIONS_PATH", str(path))
    path.write_text(json.dumps({"predictions": [], "resolved": [_seeded_row()], "stats": {}}))
    return path


@pytest.mark.parametrize("move", [expired_recovery._move_effect_on_ledger, expired_recovery._mark_effect_indeterminate])
def test_in_memory_row_keeps_markers_after_ledger_stamp(ledger, move):
    row = _seeded_row()
    move(row, "finalize")
    effects = row["learning_effects"]
    assert {k: effects.get(k) for k in ("live", "judge_nudge", "scenario_signals")} == {
        "live": True, "judge_nudge": True, "scenario_signals": SIGNALS,
    }
    on_disk = json.loads(ledger.read_text())["resolved"][0]["learning_effects"]
    assert effects == on_disk
