"""#1729 extra serve paths: chat context, hourly HOLD shadow, and the board's last-good cache."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import server as srv
from internal.simivision import chat_service
from tests.fail_closed_testutil import (
    SUBNETS,
    install_daily_picks,
    is_long,
    published_row,
    stub_ok_council_publish_feed,
    valid_pick,
)


def _yesterday() -> str:
    return (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()


def _unapproved_pick():
    return valid_pick(audit={"approved": False, "concerns": ["x"], "adjusted_confidence": 0.0})


# ---- chat: today's pick only, through the gated read ------------------------------

def _chat_daily_pick(tmp_path, monkeypatch, rows):
    install_daily_picks(tmp_path, monkeypatch, rows)
    monkeypatch.setitem(chat_service._CHAT_CONTEXT_CACHE, "ctx", None)
    return chat_service.build_chat_context()["daily_pick"]


def test_chat_never_falls_back_to_a_previous_days_long(tmp_path, monkeypatch):
    daily = _chat_daily_pick(tmp_path, monkeypatch, [published_row(date=_yesterday())])
    assert not is_long(daily)
    assert str(daily.get("action")).upper() == "HOLD"


def test_chat_serves_hold_for_an_unapproved_long_today(tmp_path, monkeypatch):
    daily = _chat_daily_pick(tmp_path, monkeypatch, [published_row(_unapproved_pick())])
    assert not is_long(daily)
    assert str(daily.get("action")).upper() == "HOLD"


def test_chat_still_serves_a_valid_long_today(tmp_path, monkeypatch):
    stub_ok_council_publish_feed(monkeypatch)
    daily = _chat_daily_pick(tmp_path, monkeypatch, [published_row()])
    assert is_long(daily)


# ---- hourly HOLD shadow: a data hold writes no counterfactual ---------------------

def _hold_kwargs(monkeypatch, pick):
    calls = []
    monkeypatch.setattr(
        "internal.learning.prediction_loop.record_hold_decision",
        lambda **k: calls.append(k),
    )
    srv._record_pick_in_learning_loop(pick, SUBNETS, {}, "hour")
    assert len(calls) == 1
    return calls[0]


def test_hourly_data_hold_records_no_shadow(monkeypatch):
    pick = {"action": "HOLD", "hold_kind": "data", "hold_reason": "feed", "subnet": {"netuid": 7}}
    assert _hold_kwargs(monkeypatch, pick).get("record_shadow") is False


def test_hourly_model_hold_keeps_its_shadow(monkeypatch):
    pick = {"action": "HOLD", "hold_kind": "model", "hold_reason": "conf", "subnet": {"netuid": 7}}
    assert _hold_kwargs(monkeypatch, pick).get("record_shadow", True) is True


def test_highest_emission_fallback_hold_records_no_shadow(monkeypatch):
    pick = srv._highest_emission_pick(SUBNETS)
    assert _hold_kwargs(monkeypatch, pick).get("record_shadow") is False


# ---- board: the last-good worker cache goes through the same gate -----------------

def _board_with_cache(tmp_path, monkeypatch, cached):
    install_daily_picks(tmp_path, monkeypatch, [])
    monkeypatch.setattr(
        "internal.worker_proxy.get_last_good_payload", lambda path: dict(cached)
    )
    return srv._today_daily_pick_for_board()


def test_board_does_not_serve_a_cached_ungated_long(tmp_path, monkeypatch):
    board = _board_with_cache(tmp_path, monkeypatch, published_row(_unapproved_pick()))
    assert not is_long(board)


def test_board_does_not_serve_a_cached_long_from_a_previous_day(tmp_path, monkeypatch):
    board = _board_with_cache(tmp_path, monkeypatch, published_row(date=_yesterday()))
    assert not is_long(board)


def test_board_still_serves_a_cached_valid_long_today(tmp_path, monkeypatch):
    stub_ok_council_publish_feed(monkeypatch)
    board = _board_with_cache(tmp_path, monkeypatch, published_row())
    assert is_long(board)


# The same contract through the real store and read: what the proxy stores is what the board serves.

def _store_then_read_board(tmp_path, monkeypatch, payload):
    from collections import OrderedDict

    import internal.worker_proxy as worker_proxy

    install_daily_picks(tmp_path, monkeypatch, [])
    monkeypatch.setattr(worker_proxy, "_LAST_GOOD_PAYLOADS", OrderedDict())
    worker_proxy._store_payload_cache("/api/daily-pick", "", payload)
    return srv._today_daily_pick_for_board()


def test_stored_ungated_daily_pick_is_not_served_by_board(tmp_path, monkeypatch):
    board = _store_then_read_board(tmp_path, monkeypatch, published_row(_unapproved_pick()))
    assert not is_long(board)


def test_stored_valid_daily_pick_is_served_by_board(tmp_path, monkeypatch):
    stub_ok_council_publish_feed(monkeypatch)
    board = _store_then_read_board(tmp_path, monkeypatch, published_row())
    assert is_long(board)
