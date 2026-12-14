"""The marker helpers find a pending learning effect in either ledger bucket and fail closed."""

from __future__ import annotations

import json

import pytest

from internal.judges import portfolios
from internal.learning import expired_recovery, predictions_store

KEY = ("id", "p1")


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(predictions_store, "PREDICTIONS_PATH", str(tmp_path / "predictions.json"))
    receipts = tmp_path / "receipts.json"
    monkeypatch.setattr(expired_recovery, "LEARNING_EFFECT_RECEIPTS_PATH", str(receipts), raising=False)
    monkeypatch.setenv("LEARNING_EFFECT_RECEIPTS_PATH", str(receipts))
    book = tmp_path / "judge_portfolios.json"
    book.write_text("{}")
    monkeypatch.setattr(portfolios, "PORTFOLIOS_PATH", str(book))
    return tmp_path / "predictions.json"


def _row():
    return {
        "id": "p1",
        "netuid": 7,
        "status": "pending",
        "learning_effects": {"pending": ["pump"], "done": [], "indeterminate": []},
    }


def _write(path, *, predictions=(), resolved=()):
    path.write_text(json.dumps({"predictions": list(predictions), "resolved": list(resolved), "stats": {}}))


def test_move_effects_finds_a_pending_effect_in_the_pending_bucket(_isolated):
    _write(_isolated, predictions=[_row()])

    expired_recovery.move_effects_on_ledger([(KEY, "pump")])

    effects = json.loads(_isolated.read_text())["predictions"][0]["learning_effects"]
    assert effects["pending"] == [] and effects["done"] == ["pump"]


def test_move_effects_raises_when_the_row_is_in_neither_bucket(_isolated):
    _write(_isolated)

    with pytest.raises(RuntimeError, match="found no row"):
        expired_recovery.move_effects_on_ledger([(KEY, "pump")])


def test_sweep_settles_a_receipted_effect_held_by_a_pending_bucket_row(_isolated):
    _write(_isolated, predictions=[_row()])
    expired_recovery.write_effect_receipt(KEY, "pump")

    result = expired_recovery.recover_expired_predictions()

    effects = json.loads(_isolated.read_text())["predictions"][0]["learning_effects"]
    assert result["ok"] is True
    assert effects["pending"] == [] and effects["done"] == ["pump"]


def test_move_effects_clears_stored_warnings_for_an_empty_warnings_list(_isolated):
    row = _row()
    row["side_effect_warnings"] = ["judge_nudge_failed:oracle"]
    _write(_isolated, predictions=[row])

    expired_recovery.move_effects_on_ledger([], warnings={KEY: []})

    assert "side_effect_warnings" not in json.loads(_isolated.read_text())["predictions"][0]
