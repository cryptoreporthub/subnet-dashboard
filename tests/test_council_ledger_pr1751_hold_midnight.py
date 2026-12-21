"""PR #1751: ledger drain across UTC midnight, and scheduler_hold visibility on web."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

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


def _picks(paths: dict) -> list:
    return json.loads(Path(paths["picks"]).read_text(encoding="utf-8"))


def test_scheduler_hold_reaches_the_web_read(tmp_path, monkeypatch):
    paths, db = _arm_ledger(tmp_path, monkeypatch)
    _pin_clock(monkeypatch, _DAY)
    try:
        dpe.write_scheduler_hold("daily pick tick timed out after 90s")
        monkeypatch.setenv("COUNCIL_LEDGER_ENABLED", "off")  # web process
        served = dpe.get_today_pick_readonly()
        assert (served["action"], served["reason"], served.get("scheduler_hold")) == (
            "HOLD",
            "daily pick tick timed out after 90s",
            True,
        )
        assert served.get("pending") is not True
        assert _rows(db, "SELECT kind, last_error FROM outbox_events") == [
            ("mirror_decision", "done:decision_mirrored")
        ]
    finally:
        og.reset_owner_guard_for_tests()


def test_ledger_read_keeps_reason_when_hold_mirror_is_refused(tmp_path, monkeypatch):
    paths, _db = _arm_ledger(tmp_path, monkeypatch)
    _pin_clock(monkeypatch, _DAY)
    Path(paths["picks"]).write_text("{not json", encoding="utf-8")
    try:
        dpe.write_scheduler_hold("feed unreachable")
        assert dpe.get_today_pick_readonly()["reason"] == "feed unreachable"
    finally:
        og.reset_owner_guard_for_tests()


@pytest.mark.parametrize("model_hold", [False, True])
def test_later_tick_replaces_mirrored_hold(tmp_path, monkeypatch, model_hold):
    from internal.council.pick_scheduler import _today_pick_ready
    from internal.council_ledger.tick import run_daily_ledger_tick

    paths, _db = _arm_ledger(tmp_path, monkeypatch)
    _patch_long_tick(monkeypatch, _DAY, hold=model_hold)
    _pin_clock(monkeypatch, _DAY)
    try:
        dpe.write_scheduler_hold("tick failed")
        assert [r.get("scheduler_hold") for r in _picks(paths)] == [True]
        assert _today_pick_ready() is False  # scheduler keeps retrying
        run_daily_ledger_tick(
            [dict(_SN)],
            {"tao_change_24h": 0.0},
            feed_source="taomarketcap",
            as_of=f"{_DAY}T00:15:00Z",
        )
        assert [(r["action"], r.get("scheduler_hold")) for r in _picks(paths)] == [
            ("HOLD" if model_hold else "long", None)
        ]
        assert _today_pick_ready() is True
    finally:
        og.reset_owner_guard_for_tests()


@pytest.mark.parametrize(
    "real_row",
    [
        {"date": _DAY, "action": "LONG", "pick": {"netuid": 7}},
        {"date": _DAY, "action": "HOLD", "pick": None, "hold_kind": "model"},
    ],
    ids=["published_pick", "model_hold"],
)
def test_hold_mirror_leaves_a_real_row_alone(tmp_path, monkeypatch, real_row):
    paths, db = _arm_ledger(tmp_path, monkeypatch)
    _pin_clock(monkeypatch, _DAY)
    Path(paths["picks"]).write_text(json.dumps([real_row]), encoding="utf-8")
    try:
        dpe.write_scheduler_hold("tick failed")
        assert _picks(paths) == [real_row]
        assert _rows(db, "SELECT kind, last_error FROM outbox_events") == [
            ("mirror_decision", "done:hold_skipped_real_row")
        ]
    finally:
        og.reset_owner_guard_for_tests()
