"""A label-only backfill must leave the stored stats block as it was.

Base wrote the ledger without touching stats. Head's merge recomputed stats from the
default function, which dropped the expired, council_pending and pump_pending keys
and counted pump rows as council pending.
"""

from __future__ import annotations

import json

from internal.learning import expert_backfill, predictions_store


def test_backfill_keeps_stored_stats(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    stored_stats = {
        "correct": 0, "wrong": 0, "expired": 1, "pending": 0,
        "council_pending": 0, "pump_pending": 1, "total": 1, "accuracy": 0.0,
    }
    path = tmp_path / "predictions.json"
    path.write_text(json.dumps({
        "predictions": [{"id": "p1", "netuid": 1, "status": "pending", "horizon_type": "hour",
                         "created_at": "2026-01-01T00:00:00Z"}],
        "resolved": [{"id": "e1", "netuid": 2, "status": "expired", "outcome": "expired",
                      "horizon_type": "hour", "created_at": "2026-01-01T00:00:00Z"}],
        "stats": stored_stats,
    }))
    monkeypatch.setattr(predictions_store, "PREDICTIONS_PATH", str(path))
    monkeypatch.setattr(expert_backfill, "resolve_expert_attribution", lambda row: ("quant", "existing"))

    out = expert_backfill.backfill_expert_attribution(dry_run=False)

    assert out.get("ok") is not False, out
    assert json.loads(path.read_text())["stats"] == stored_stats


def test_backfill_relabel_keeps_row_order(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    resolved = [
        {"id": f"r{i}", "netuid": i, "status": "correct", "outcome": "correct",
         "horizon_type": "hour", "created_at": "2026-01-01T00:00:00Z",
         "expert": "" if i <= 2 else "quant"}
        for i in range(1, 6)
    ]
    path = tmp_path / "predictions.json"
    path.write_text(json.dumps({"predictions": [], "resolved": resolved, "stats": {}}))
    monkeypatch.setattr(predictions_store, "PREDICTIONS_PATH", str(path))
    monkeypatch.setattr(expert_backfill, "resolve_expert_attribution", lambda row: ("quant", "existing"))

    out = expert_backfill.backfill_expert_attribution(dry_run=False)

    assert out["updated"] == 2, out
    rows = json.loads(path.read_text())["resolved"]
    assert [r["id"] for r in rows] == ["r1", "r2", "r3", "r4", "r5"]
    assert [r["expert"] for r in rows[:2]] == ["quant", "quant"]



def test_backfill_reports_rows_skipped_by_a_concurrent_edit(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    resolved = [
        {"id": f"r{i}", "netuid": i, "status": "correct", "outcome": "correct",
         "horizon_type": "hour", "created_at": "2026-01-01T00:00:00Z", "expert": ""}
        for i in (1, 2)
    ]
    path = tmp_path / "predictions.json"
    path.write_text(json.dumps({"predictions": [], "resolved": resolved, "stats": {}}))
    monkeypatch.setattr(predictions_store, "PREDICTIONS_PATH", str(path))

    def resolve(row):
        if row["id"] == "r2":
            edited = json.loads(path.read_text())
            edited["resolved"][1]["note"] = "edited by another writer"
            path.write_text(json.dumps(edited))
        return "quant", "existing"

    monkeypatch.setattr(expert_backfill, "resolve_expert_attribution", resolve)

    out = expert_backfill.backfill_expert_attribution(dry_run=False)

    assert out.get("ok") is not False, out
    assert out["updated"] == 1, out
    assert out["skipped_conflicts"] > 0, out
    rows = {r["id"]: r for r in json.loads(path.read_text())["resolved"]}
    assert rows["r1"]["expert"] == "quant"
    assert rows["r2"]["expert"] == ""
