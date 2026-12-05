"""#1603 Gemini round 2 (Q2): pick history compares prediction ids through one canonical form."""

from __future__ import annotations

import json

import pytest

from internal.council import pick_history
from internal.learning import predictions_store
from internal.learning.prediction_loop import PickRecord, PickRecordKind


@pytest.fixture
def history(tmp_path, monkeypatch):
    path = tmp_path / "pick_history.json"
    monkeypatch.setattr(pick_history, "PICK_HISTORY_PATH", str(path))
    monkeypatch.setattr(predictions_store, "PREDICTIONS_PATH", str(tmp_path / "predictions.json"))
    return path


def _seed(path, *, active=None, rows=()):
    path.write_text(json.dumps({"active": active, "history": list(rows)}), encoding="utf-8")


def _active(prediction_id, netuid=7):
    return {"netuid": netuid, "name": f"SN{netuid}", "entry_price": 2.0, "picked_at": "2026-07-01T10:00:00Z",
            "prediction_id": prediction_id, "direction": "up", "confidence": 0.5, "finalized": False}


def _record(prediction_id, netuid=7):
    return pick_history.record_hour_pick(
        {"action": "long", "confidence": 0.6}, {"netuid": netuid, "name": f"SN{netuid}", "price": 3.0},
        prediction_id=prediction_id,
    )


def _store(path):
    return json.loads(path.read_text())


def _duplicate(prediction):
    return PickRecord(PickRecordKind.SKIPPED, prediction=prediction, reason="duplicate")


def test_duplicate_retry_for_pending_id_zero_writes_history_row(history):
    stored = {"id": 0, "netuid": 7, "name": "SN7", "direction": "up", "pick_confidence": 0.4,
              "reference_price": 2.0}

    outcome = pick_history.settle_hour_pick_history(
        _duplicate(stored), {"netuid": 7}, {"netuid": 7, "price": 2.0}
    )

    assert outcome == "skipped"
    assert _store(history)["active"]["prediction_id"] == 0
    assert pick_history.has_prediction(0)


@pytest.mark.parametrize("active_id,incoming", [("42", 42), (42, "42"), ("42", " 42 ")])
def test_same_id_in_another_form_keeps_active_row(history, active_id, incoming):
    _seed(history, active=_active(active_id))

    returned = _record(incoming)

    store = _store(history)
    assert returned["prediction_id"] == active_id
    assert store["active"]["prediction_id"] == active_id
    assert store["active"]["entry_price"] == 2.0
    assert store["history"] == []


def test_settle_duplicate_in_another_form_does_not_replace_active_row(history):
    _seed(history, active=_active("42"))
    stored = {"id": 42, "netuid": 7, "name": "SN7", "direction": "down", "pick_confidence": 0.9,
              "reference_price": 9.0}

    outcome = pick_history.settle_hour_pick_history(
        _duplicate(stored), {"netuid": 7}, {"netuid": 7, "price": 9.0}
    )

    store = _store(history)
    assert outcome == "skipped"
    assert store["active"]["prediction_id"] == "42"
    assert store["active"]["entry_price"] == 2.0
    assert store["history"] == []


def test_finalized_row_matches_id_in_another_form(history):
    finalized = dict(_active(42), finalized=True)
    _seed(history, rows=[finalized])

    returned = _record("42")

    store = _store(history)
    assert returned["finalized"] is True
    assert store["active"] is None
    assert len(store["history"]) == 1


def test_finalize_matches_active_id_in_another_form(history):
    _seed(history, active=_active("42"))

    row = pick_history.finalize_from_prediction({
        "id": " 42 ", "horizon_type": "hour", "netuid": 7, "correct": True, "outcome": "hit",
    })

    assert row is not None and row["finalized"] is True
    assert _store(history)["active"] is None


def test_legacy_row_without_prediction_id_does_not_block_new_pick(history):
    legacy = dict(_active(None, netuid=3), finalized=True)
    _seed(history, rows=[legacy])

    row = _record("c-1")

    store = _store(history)
    assert row["prediction_id"] == "c-1"
    assert store["active"]["prediction_id"] == "c-1"
    assert len(store["history"]) == 1


def test_legacy_row_without_prediction_id_does_not_match_string_none(history):
    legacy = dict(_active(None, netuid=3), finalized=True)
    _seed(history, rows=[legacy])

    row = _record("None")

    store = _store(history)
    assert row["prediction_id"] == "None"
    assert store["active"]["prediction_id"] == "None"
    assert not pick_history.has_prediction(None)


def test_has_prediction_agrees_across_id_forms(history):
    _seed(history, active=_active("42"), rows=[dict(_active(7), finalized=True)])

    assert pick_history.has_prediction("42") is True
    assert pick_history.has_prediction(42) is True
    assert pick_history.has_prediction("7") is True
    assert pick_history.has_prediction(7) is True
    assert pick_history.has_prediction("43") is False


def test_duplicate_for_pending_id_zero_already_in_history_is_not_indeterminate(history):
    _seed(history, active=_active(0))
    stored = {"id": 0, "netuid": 7, "name": "SN7", "direction": "up", "pick_confidence": 0.4,
              "reference_price": 2.0}

    outcome = pick_history.settle_hour_pick_history(
        _duplicate(stored), {"netuid": 7}, {"netuid": 7, "price": 2.0}
    )

    assert outcome == "skipped"
    assert _store(history)["active"]["prediction_id"] == 0


@pytest.mark.parametrize("unusable", [True, "", "  "])
def test_finalize_with_unusable_id_never_falls_back_to_netuid(history, unusable):
    """Guard against this round's own change: pre-existing behavior, passes on ab84d313 too."""
    _seed(history, active=_active("999", netuid=5))

    row = pick_history.finalize_from_prediction({
        "id": unusable, "horizon_type": "hour", "netuid": 5, "correct": True, "outcome": "hit",
    })

    assert row is None
    store = _store(history)
    assert store["active"]["prediction_id"] == "999" and store["active"]["finalized"] is False
    assert store["history"] == []


def test_duplicate_id_zero_vanishing_between_reads_is_indeterminate(history, monkeypatch):
    stored = {"id": 0, "netuid": 7, "name": "SN7", "direction": "up", "pick_confidence": 0.4,
              "reference_price": 2.0}
    reads = iter([True, False])
    monkeypatch.setattr(pick_history, "has_prediction", lambda _pid: next(reads))
    monkeypatch.setattr(
        pick_history, "record_hour_pick",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("must not rewrite on present first read")),
    )

    outcome = pick_history.settle_hour_pick_history(
        _duplicate(stored), {"netuid": 7}, {"netuid": 7, "price": 2.0}
    )

    assert outcome == "indeterminate"


def test_finalize_with_none_id_does_not_steal_identified_active_pick(history):
    _seed(history, active=_active("999", netuid=5))

    row = pick_history.finalize_from_prediction({
        "id": None, "horizon_type": "hour", "netuid": 5, "correct": True, "outcome": "hit",
    })

    assert row is None
    store = _store(history)
    assert store["active"]["prediction_id"] == "999" and store["active"]["finalized"] is False
    assert store["history"] == []


def test_finalize_legacy_idless_prediction_matches_idless_active_by_netuid(history):
    """Guard: legacy both-idless netuid fallback keeps working (passes on c4e399b7 too)."""
    _seed(history, active=_active(None, netuid=5))

    row = pick_history.finalize_from_prediction({
        "id": None, "horizon_type": "hour", "netuid": 5, "correct": True, "outcome": "hit",
    })

    assert row is not None and row["finalized"] is True and row["netuid"] == 5
    assert _store(history)["active"] is None
    assert len(_store(history)["history"]) == 1
