"""SB-7: a UTC midnight between building a daily pick and saving it must never wipe Day 2."""

from __future__ import annotations

import json

import pytest

import internal.council.daily_pick_engine as engine

DAY1 = "2026-06-10"
DAY2 = "2026-06-11"


def _day1_old() -> dict:
    return {
        "date": DAY1,
        "action": "HOLD",
        "reason": "old day-1 row",
        "pick": None,
        "build_started_at": f"{DAY1}T01:00:00.000000Z",
        "timestamp_utc": f"{DAY1}T01:00:00.000000Z",
    }


def _day1_late() -> dict:
    return {
        "date": DAY1,
        "action": "HOLD",
        "reason": "late day-1 row",
        "pick": None,
        "build_started_at": f"{DAY1}T23:59:30.000000Z",
        "timestamp_utc": f"{DAY1}T23:59:30.000000Z",
    }


def _day2_live() -> dict:
    return {
        "date": DAY2,
        "action": "LONG",
        "pick": {"subnet": {"netuid": 8}, "final_confidence": 0.9},
        "build_started_at": f"{DAY2}T00:05:00.000000Z",
        "timestamp_utc": f"{DAY2}T00:05:00.000000Z",
    }


@pytest.fixture
def clock(tmp_path, monkeypatch):
    path = tmp_path / "daily_picks.json"
    monkeypatch.setenv("DAILY_PICKS_PATH", str(path))
    monkeypatch.setattr(engine, "DAILY_PICKS_PATH", str(path))
    state = {"day": DAY1, "path": path}
    monkeypatch.setattr(engine, "_today_str", lambda: state["day"])
    monkeypatch.setattr(engine, "_now_stamp", lambda: f"{state['day']}T12:00:00.000000Z")
    return state


def _flip_to_day2_on_first_save(monkeypatch, clock) -> None:
    """Midnight passes, and another worker publishes Day 2, just as the Day-1 save begins."""
    real_save = engine._save
    calls = {"n": 0}

    def flipping_save(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            clock["day"] = DAY2
            clock["path"].write_text(json.dumps([_day1_old(), _day2_live()]), encoding="utf-8")
        return real_save(*args, **kwargs)

    monkeypatch.setattr(engine, "_save", flipping_save)


def _disk(clock) -> list:
    return json.loads(clock["path"].read_text(encoding="utf-8"))


def _assert_no_duplicate_dates(rows: list) -> None:
    dates = [row["date"] for row in rows]
    assert len(dates) == len(set(dates)), dates


def test_save_of_day1_row_after_midnight_keeps_day2_on_disk(clock):
    clock["path"].write_text(json.dumps([_day1_old(), _day2_live()]), encoding="utf-8")
    clock["day"] = DAY2

    wrote = engine._save([_day1_late()])

    assert wrote is False
    rows = _disk(clock)
    assert _day2_live() in rows
    _assert_no_duplicate_dates(rows)


def test_upsert_replaces_only_the_payload_date(clock):
    clock["day"] = DAY2

    out = engine._upsert_today([_day1_old(), _day2_live()], _day1_late())

    assert [row["date"] for row in out].count(DAY1) == 1
    assert _day1_late() in out
    assert _day2_live() in out


def test_scheduler_hold_straddling_midnight_keeps_day2(clock, monkeypatch):
    clock["path"].write_text(json.dumps([_day1_old()]), encoding="utf-8")
    _flip_to_day2_on_first_save(monkeypatch, clock)

    out = engine.write_scheduler_hold("tick timed out")

    rows = _disk(clock)
    assert _day2_live() in rows
    _assert_no_duplicate_dates(rows)
    assert out["date"] == DAY2
    assert out["action"] == "LONG"


def _record_holds(monkeypatch) -> list:
    holds: list = []
    monkeypatch.setattr(
        "internal.learning.prediction_loop.record_hold_decision",
        lambda *_a, **_k: holds.append("hold"),
    )
    return holds


def test_no_subnets_hold_records_prediction_when_the_day_has_not_changed(clock, monkeypatch):
    clock["path"].write_text(json.dumps([_day1_old()]), encoding="utf-8")
    holds = _record_holds(monkeypatch)

    out = engine.get_or_create_today_pick([], {}, force=True)

    assert out["date"] == DAY1
    assert holds == ["hold"]
    assert [row["date"] for row in _disk(clock)] == [DAY1]


def test_no_subnets_hold_straddling_midnight_records_no_day1_prediction(clock, monkeypatch):
    clock["path"].write_text(json.dumps([_day1_old()]), encoding="utf-8")
    holds = _record_holds(monkeypatch)
    _flip_to_day2_on_first_save(monkeypatch, clock)

    out = engine.get_or_create_today_pick([], {}, force=True)

    assert holds == []
    rows = _disk(clock)
    assert _day2_live() in rows
    _assert_no_duplicate_dates(rows)
    assert out["date"] == DAY2


def _refusal_warnings(caplog) -> list:
    return [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]


def test_refused_scheduler_hold_warns_with_both_dates_and_source(clock, monkeypatch, caplog):
    clock["path"].write_text(json.dumps([_day1_old()]), encoding="utf-8")
    _flip_to_day2_on_first_save(monkeypatch, clock)

    with caplog.at_level("WARNING", logger=engine.logger.name):
        engine.write_scheduler_hold("tick timed out")

    [msg] = [m for m in _refusal_warnings(caplog) if DAY1 in m]
    assert DAY2 in msg
    assert "scheduler_hold" in msg


def test_refused_no_subnets_hold_warns_with_both_dates_and_source(clock, monkeypatch, caplog):
    clock["path"].write_text(json.dumps([_day1_old()]), encoding="utf-8")
    _record_holds(monkeypatch)
    _flip_to_day2_on_first_save(monkeypatch, clock)

    with caplog.at_level("WARNING", logger=engine.logger.name):
        engine.get_or_create_today_pick([], {}, force=True)

    [msg] = [m for m in _refusal_warnings(caplog) if DAY1 in m]
    assert DAY2 in msg
    assert "no_subnets_hold" in msg
