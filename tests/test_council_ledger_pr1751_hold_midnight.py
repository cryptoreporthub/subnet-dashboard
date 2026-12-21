"""PR #1751: ledger drain across UTC midnight, and scheduler_hold visibility on web."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import internal.owner_guard as og
from internal.council import daily_pick_engine as dpe
from tests.test_council_ledger_r4_1751 import _SN, _arm_ledger, _patch_long_tick

_DAY = "2026-12-20"
_NEXT = "2026-12-21"


def _pin_clock(monkeypatch, day: str) -> None:
    monkeypatch.setattr(dpe, "_today_str", lambda: day)
    monkeypatch.setattr("internal.council_ledger.outbox._utc_today", lambda: day)


def _rows(db: str, sql: str) -> list:
    conn = sqlite3.connect(db)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def test_tick_drained_after_midnight_does_not_publish_yesterday(tmp_path, monkeypatch):
    from internal.council_ledger.tick import run_daily_ledger_tick

    paths, db = _arm_ledger(tmp_path, monkeypatch)
    _patch_long_tick(monkeypatch, _DAY)
    _pin_clock(monkeypatch, _NEXT)  # build started 23:59, drain runs after midnight
    try:
        run_daily_ledger_tick(
            [dict(_SN)],
            {"tao_change_24h": 0.0},
            feed_source="taomarketcap",
            as_of=f"{_DAY}T23:59:00Z",
        )
        portfolios = json.loads(Path(paths["portfolios"]).read_text(encoding="utf-8"))
        assert {k: v["open_positions"] for k, v in portfolios.items()} == {
            "oracle": [],
            "echo": [],
            "pulse": [],
        }
        assert json.loads(Path(paths["picks"]).read_text(encoding="utf-8")) == []
        assert sorted(_rows(db, "SELECT kind, last_error FROM outbox_events")) == [
            ("mirror_decision", "done:past_date_mirror_skipped"),
            ("mirror_prediction_primary", "done:past_date_positions_skipped"),
        ]
        preds = json.loads(Path(paths["predictions"]).read_text(encoding="utf-8"))
        assert [p["netuid"] for p in preds["predictions"]] == [19]
    finally:
        og.reset_owner_guard_for_tests()


def test_tick_dates_its_build_from_one_clock_read(tmp_path, monkeypatch):
    from internal.council_ledger import tick as tick_mod

    _paths, db = _arm_ledger(tmp_path, monkeypatch)
    stamps = iter([f"{_DAY}T23:59:59Z"])
    monkeypatch.setattr(tick_mod, "_now_iso", lambda: next(stamps, f"{_NEXT}T00:00:01Z"))
    try:
        tick_mod.run_daily_ledger_tick([], {})
        assert _rows(db, "SELECT pick_date_utc, substr(as_of, 1, 10) FROM builds") == [
            (_DAY, _DAY)
        ]
    finally:
        og.reset_owner_guard_for_tests()
