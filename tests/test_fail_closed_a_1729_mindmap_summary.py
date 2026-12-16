"""#1729: the mindmap pick narrative must not call a held hourly pick a lead."""

from __future__ import annotations


import internal.subnets.feed as feed
from internal.council import daily_pick_engine
from internal.learning import panel_summaries
from tests.fail_closed_testutil import (
    LIVE_SOURCE,
    SUBNETS,
    hold_row,
    install_daily_picks,
    stub_hourly_scoring,
)


def _summary(monkeypatch, tmp_path, source):
    install_daily_picks(tmp_path, monkeypatch, [hold_row()])
    stub_hourly_scoring(monkeypatch)
    monkeypatch.setattr(feed, "get_council_subnet_feed", lambda: (list(SUBNETS), source))
    monkeypatch.setattr(daily_pick_engine, "get_today_pick_readonly", lambda: {"action": "HOLD", "pick": None})
    return panel_summaries.summarize_picks()["text"]


def test_registry_rows_are_narrated_as_hold_not_lead(monkeypatch, tmp_path):
    text = _summary(monkeypatch, tmp_path, "registry")
    assert "leads with" not in text
    assert "hold" in text.lower()
    assert "TaoMarketCap" not in text
    assert "registry fallback" in text


def test_live_valid_pick_keeps_lead_wording(monkeypatch, tmp_path):
    text = _summary(monkeypatch, tmp_path, LIVE_SOURCE)
    assert "Hour pick leads with Seven at 80% confidence" in text


def test_live_valid_pick_names_the_real_source(monkeypatch, tmp_path):
    text = _summary(monkeypatch, tmp_path, "blockmachine")
    assert "from the blockmachine subnet feed" in text
    assert "TaoMarketCap" not in text
