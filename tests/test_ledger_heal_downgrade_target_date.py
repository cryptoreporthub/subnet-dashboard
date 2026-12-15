"""SB-7: the epoch reset downgrades the day it captured, not the day after a lock wait."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

import internal.learning.ledger_heal as ledger_heal

DAY1 = "2026-06-10"
DAY2 = "2026-06-11"


def _long_row(day: str, netuid: int) -> dict:
    return {"date": day, "action": "LONG", "pick": {"subnet": {"netuid": netuid}}}


@pytest.fixture
def picks(tmp_path, monkeypatch):
    path = tmp_path / "daily_picks.json"
    path.write_text(json.dumps([_long_row(DAY1, 7), _long_row(DAY2, 8)]), encoding="utf-8")
    monkeypatch.setattr(
        ledger_heal, "_utcnow", lambda: datetime(2026, 6, 11, 0, 0, 5, tzinfo=timezone.utc)
    )
    return path


def _rows(path) -> dict:
    return {row["date"]: row for row in json.loads(path.read_text(encoding="utf-8"))}


def test_target_date_downgrades_only_that_day_after_midnight(picks):
    assert ledger_heal._downgrade_today_to_hold(
        reason="x", daily_picks_path=str(picks), target_date=DAY1
    ) is True

    rows = _rows(picks)
    assert rows[DAY1]["action"] == "HOLD"
    assert rows[DAY1]["pick"] is None
    assert rows[DAY2] == _long_row(DAY2, 8)


def test_without_target_date_the_current_day_is_downgraded(picks):
    assert ledger_heal._downgrade_today_to_hold(reason="x", daily_picks_path=str(picks)) is True

    rows = _rows(picks)
    assert rows[DAY2]["action"] == "HOLD"
    assert rows[DAY2]["pick"] is None
    assert rows[DAY1] == _long_row(DAY1, 7)
