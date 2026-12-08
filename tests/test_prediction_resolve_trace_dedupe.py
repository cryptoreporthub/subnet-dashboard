"""A replayed resolution never adds a second prediction_resolve trace row, even past the 500-row window."""

from __future__ import annotations

import internal.store.db as store_db
import internal.trace.store as trace_store
from internal.council.prediction_trace import record_prediction_resolved
from internal.store import get_trail_rows
from internal.trace.engine import record_lineage

PREDICTION = {"id": 101, "netuid": 7, "name": "SN7", "outcome": "hit", "correct": True, "actual_pct": 3.0}


def _resolve_rows():
    return [
        r
        for r in get_trail_rows(limit=5000)
        if r.get("decision_type") == "prediction_resolve" and (r.get("decision") or {}).get("prediction_id") == 101
    ]


def test_replay_past_the_window_keeps_one_row_with_its_original_timestamp(tmp_path, monkeypatch):
    json_path = str(tmp_path / "trace.json")
    monkeypatch.setattr(store_db, "STORE_DB_PATH", str(tmp_path / "store.db"))
    monkeypatch.setattr(trace_store, "TRACE_STORE_PATH", json_path)
    monkeypatch.setattr(trace_store, "_CANONICAL_TRACE_PATH", json_path)

    record_prediction_resolved(PREDICTION)
    first = _resolve_rows()
    assert len(first) == 1
    for i in range(505):
        record_lineage(decision_type="noise", decision={"i": i}, signals=[], emit_trail=False, update_soul_map=False)

    record_prediction_resolved(PREDICTION)

    after = _resolve_rows()
    assert len(after) == 1
    assert after[0]["created_at"] == first[0]["created_at"]
