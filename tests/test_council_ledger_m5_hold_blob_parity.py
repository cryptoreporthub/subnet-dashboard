"""M5: a live scheduler_hold display blob carries the same fields as the backfill."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

import internal.owner_guard as og
from internal.council import daily_pick_engine as dpe
from internal.council_ledger import store as store_mod
from internal.council_ledger.store import CouncilLedgerWriter
from tests.test_council_ledger_r4_1751 import _arm_ledger


@pytest.fixture(autouse=True)
def _release_owner():
    yield
    og.reset_owner_guard_for_tests()


def _blob(db: str, pick_date: str) -> dict:
    import sqlite3

    conn = sqlite3.connect(db)
    try:
        row = conn.execute(
            "SELECT payload_json FROM decision_display_blobs WHERE pick_date_utc = ? ORDER BY seq DESC LIMIT 1",
            (pick_date,),
        ).fetchone()
    finally:
        conn.close()
    return json.loads(row[0])


def test_live_scheduler_hold_blob_matches_backfill_fields(tmp_path, monkeypatch):
    _, db = _arm_ledger(tmp_path, monkeypatch)
    today = datetime.now(timezone.utc).date().isoformat()
    started = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    row = dpe._scheduler_hold_row("tick timed out", today, started)

    with CouncilLedgerWriter(db) as writer:
        result = writer.record_scheduler_hold(
            pick_date_utc=today, reason="tick timed out", outbox_decision_row=row
        )
    assert result.recorded is True

    live = _blob(db, today)
    backfill = store_mod._sanitize_json_dumps(store_mod._finite_or_none(store_mod._blob_extras(row)))
    assert live == json.loads(backfill)
