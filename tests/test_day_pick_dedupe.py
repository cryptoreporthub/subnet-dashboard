"""LEDGER-0 day pick dedupe: a pending older day row must not hide a published pick's row.

Pin: bcea3084 (#1731). Tests are failing-first: red on the pin, green after LEDGER-0.

Owned by LEDGER-0 (issue-ledger-0-draft). Allowed files: prediction_loop.py, predictions_store.py,
loop_health.py, ledger_heal.py, daily_pick_engine.py, resolver.py, state_vector.py, deduplication.py.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from internal.learning import prediction_loop
from internal.learning import predictions_store
from internal.learning.predictions_store import load_predictions
from internal.council.deduplication import dedupe_predictions

ROW = {
    "id": "day-pick-0e-fixture",
    "netuid": 135,
    "name": "SN135",
    "horizon_type": "day",
    "status": "pending",
    "action": "long",
    "predicted_pct": 6.0,
    "pick_date": "2026-12-13",
    "confidence": 0.61,
    "final_confidence": 0.61,
    "created_at": "2026-12-13T07:00:00Z",
}


def _older_pending_day_row(day: str = "2026-12-13") -> dict:
    row = dict(ROW)
    row["pick_date"] = day
    row["created_at"] = f"{day}T07:00:00Z"
    return row


def _seed_pending(predictions_path, rows, dst_bucket="predictions"):
    def _append(data, raw):
        data = dict(data)
        bucket = list(data.get(dst_bucket, []))
        bucket.extend(rows)
        data[dst_bucket] = bucket
        return data, [r.get("id") for r in rows], []
    predictions_store.mutate_predictions(
        _append, path=predictions_path, caller="test-0e", trigger="seed"
    )


def test_0e_day_pick_recorded_when_older_day_row_pending(tmp_path, monkeypatch):
    """A pending day row for netuid N from an older date does not stop the published
    day pick (same netuid, same day) from getting its row end-to-end through record_pick."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    ledger = tmp_path / "data" / "predictions.json"
    ledger.write_text('{"predictions": [], "resolved": []}')

    older = _older_pending_day_row("2026-12-13")
    _seed_pending(str(ledger), [older])

    pick = {
        "subnet": {"netuid": 135, "name": "SN135"},
        "confidence": 0.62,
        "expert_contributions": {"quant": 0.55},
        "action": "long",
    }
    subnet = {"netuid": 135, "name": "SN135", "price": 8.0}

    recorded = prediction_loop.record_pick(
        pick, subnet, horizon_type="day", predictions_path=str(ledger),
        pick_date="2026-12-16",
    )
    # The published pick must NOT be skipped just because an older day row is pending.
    assert recorded.kind is not prediction_loop.PickRecordKind.SKIPPED, recorded.reason
    assert recorded.prediction is not None
    assert recorded.prediction.get("horizon_type") == "day"
    assert recorded.prediction.get("netuid") == 135
    assert recorded.prediction.get("pick_date") == "2026-12-16"

    stored = load_predictions(path=str(ledger)).get("predictions") or []
    same_day_new_rows = [
        r for r in stored
        if r.get("netuid") == 135 and r.get("horizon_type") == "day"
        and r.get("id") == recorded.prediction["id"]
        and r.get("status") == "pending"
    ]
    assert same_day_new_rows, "the published pick row must be present and pending"


def test_0f_same_day_day_pick_still_deduped(tmp_path, monkeypatch):
    """A second day write for the same subnet on the SAME pick date is still skipped."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    ledger = tmp_path / "data" / "predictions.json"
    ledger.write_text('{"predictions": [], "resolved": []}')

    older = _older_pending_day_row("2026-12-16")
    _seed_pending(str(ledger), [older])

    pick = {
        "subnet": {"netuid": 135, "name": "SN135"},
        "confidence": 0.62,
        "expert_contributions": {"quant": 0.55},
        "action": "long",
    }
    subnet = {"netuid": 135, "name": "SN135", "price": 8.0}

    recorded = prediction_loop.record_pick(
        pick, subnet, horizon_type="day", predictions_path=str(ledger)
    )
    # The first write above should already exist (older pending row for the SAME pick
    # date). We record a second same-day pick: it must be a duplicate skip.
    recorded2 = prediction_loop.record_pick(
        pick, subnet, horizon_type="day", predictions_path=str(ledger)
    )
    assert recorded2.kind is prediction_loop.PickRecordKind.SKIPPED
    assert recorded2.reason == "duplicate"


def test_0h_append_prediction_result_day_key_in_lock(tmp_path, monkeypatch):
    """append_prediction_result directly with an older pending day row commits the
    new row (proves the in-lock check, not only the pre-check)."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    ledger = tmp_path / "data" / "predictions.json"
    ledger.write_text('{"predictions": [], "resolved": []}')

    older = _older_pending_day_row("2026-12-13")
    _seed_pending(str(ledger), [older])

    new_row = {
        "id": "day-pick-0h-new",
        "netuid": 135,
        "name": "SN135",
        "horizon_type": "day",
        "status": "pending",
        "action": "long",
        "predicted_pct": 6.5,
        "pick_date": "2026-12-16",
        "confidence": 0.62,
        "final_confidence": 0.62,
        "created_at": "2026-12-16T08:00:00Z",
    }
    result = predictions_store.append_prediction_result(
        new_row, path=str(ledger)
    )
    assert result.outcome.name == "APPLIED", result.reason
    assert result.committed_keys, "the in-lock day-key check must NOT treat the older row as a duplicate"


def test_0i_two_pending_day_rows_resolve_independently():
    """Two pending day rows for the same netuid (different pick dates) are NOT
    collapsed by dedupe_predictions — a day row is keyed by pick date, not the
    5-minute near-duplicate bucket."""
    older = {
        "id": "day-a",
        "netuid": 135,
        "horizon_type": "day",
        "status": "pending",
        "predicted_pct": 6.0,
        "pick_date": "2026-12-13",
        "created_at": "2026-12-13T07:00:00Z",
    }
    newer = dict(older)
    newer.update({
        "id": "day-b",
        "pick_date": "2026-12-16",
        "created_at": "2026-12-16T08:00:00Z",
    })
    kept, duplicates = dedupe_predictions([older, newer])
    assert duplicates == []
    assert {r["id"] for r in kept} == {"day-a", "day-b"}
    # Independent resolution requires both to reach the resolver as pending rows.
    assert all(r.get("status") == "pending" for r in kept)


def test_0j_hour_duplicate_key_unchanged():
    """Two hour rows in the same 5-min bucket with same netuid+pct still dedupe."""
    now = "2026-12-16T08:00:00Z"
    hour_a = {
        "id": "hour-a", "netuid": 7, "horizon_type": "hour", "status": "pending",
        "predicted_pct": 2.0, "created_at": now,
    }
    hour_b = dict(hour_a)
    hour_b.update({"id": "hour-b", "created_at": "2026-12-16T08:03:00Z"})
    kept, duplicates = dedupe_predictions([hour_a, hour_b])
    assert len(kept) == 1
    assert len(duplicates) == 1
    assert duplicates[0]["outcome"] == "duplicate"


def test_0e2_production_call_without_pick_date_still_commits(tmp_path, monkeypatch):
    """Production call shape: record_pick(horizon_type='day') WITHOUT pick_date,
    with an older pending day row present, must COMMIT — the F1 machinery must
    not rely on the caller supplying pick_date (daily engine/heal omit it)."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    ledger = tmp_path / "data" / "predictions.json"
    ledger.write_text('{"predictions": [], "resolved": []}')

    older = _older_pending_day_row("2026-12-13")
    _seed_pending(str(ledger), [older])

    pick = {
        "subnet": {"netuid": 135, "name": "SN135"},
        "confidence": 0.62,
        "expert_contributions": {"quant": 0.55},
        "action": "long",
    }
    subnet = {"netuid": 135, "name": "SN135", "price": 8.0}

    recorded = prediction_loop.record_pick(
        pick, subnet, horizon_type="day", predictions_path=str(ledger),
    )  # NOTE: no pick_date — production daily_pick_engine/ledger_heal shape.
    assert recorded.kind is not prediction_loop.PickRecordKind.SKIPPED, recorded.reason
    assert recorded.prediction is not None
    assert recorded.prediction.get("horizon_type") == "day"
    today = datetime.now(timezone.utc).date().isoformat()
    assert recorded.prediction.get("pick_date") == today, recorded.prediction.get("pick_date")

    stored = load_predictions(path=str(ledger)).get("predictions") or []
    same_day_new_rows = [
        r for r in stored
        if r.get("netuid") == 135 and r.get("horizon_type") == "day"
        and r.get("id") == recorded.prediction["id"] and r.get("status") == "pending"
    ]
    assert same_day_new_rows, "the published pick row must be present and pending"
