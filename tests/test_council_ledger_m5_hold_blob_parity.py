"""M5: a live scheduler_hold display blob carries the same fields as the backfill."""

from __future__ import annotations

import contextlib
import json
import sqlite3
from datetime import datetime, timezone

import internal.owner_guard as og
from internal.council import daily_pick_engine as dpe
from internal.council_ledger import store as store_mod
from internal.council_ledger.store import CouncilLedgerWriter
from tests.test_council_ledger_r4_1751 import _arm_ledger


def test_live_scheduler_hold_blob_matches_backfill_fields(tmp_path, monkeypatch):
    try:
        _, db = _arm_ledger(tmp_path, monkeypatch)
        now = datetime.now(timezone.utc)
        row = dpe._scheduler_hold_row("tick timed out", now.date().isoformat(), now.isoformat().replace("+00:00", "Z"))
        with CouncilLedgerWriter(db) as writer:
            result = writer.record_scheduler_hold(pick_date_utc=row["date"], reason="tick timed out", outbox_decision_row=row)
        assert result.recorded is True
        with contextlib.closing(sqlite3.connect(db)) as conn:
            raw = conn.execute(
                "SELECT payload_json FROM decision_display_blobs WHERE pick_date_utc = ? ORDER BY seq DESC LIMIT 1",
                (row["date"],),
            ).fetchone()[0]
        backfill = store_mod._sanitize_json_dumps(store_mod._finite_or_none(store_mod._blob_extras(row)))
        assert json.loads(raw) == json.loads(backfill)
    finally:
        og.reset_owner_guard_for_tests()
