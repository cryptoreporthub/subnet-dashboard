"""#1737: empty/non-live publish feed must not store fake prices."""

from __future__ import annotations

from tests.fail_closed_testutil import stub_daily_engine, valid_pick


def test_ab_benchmark_skips_non_live_feed(monkeypatch):
    from internal.council.pick_scheduler import _record_ab_benchmark

    called = []
    monkeypatch.setattr(
        "internal.council.ab_benchmark.record_snapshot",
        lambda *a, **k: called.append((a, k)) or {"observation_slot": "x"},
    )
    monkeypatch.setattr("internal.council.ab_benchmark.settle_due_snapshots", lambda *_a: None)
    out = _record_ab_benchmark(
        [{"netuid": 29, "price": 28.50}],
        {},
        "daily-pick-scheduler",
        feed_source="none",
    )
    assert out is None
    assert called == []


def test_get_subnets_with_source_does_not_use_static_fallback(monkeypatch):
    monkeypatch.setattr(
        "internal.subnets.feed.get_council_subnet_feed",
        lambda timeout=None: ([], "none"),
    )
    from server import _get_subnets_with_source

    rows, source = _get_subnets_with_source()
    assert rows == []
    assert source == "none"


def test_hold_does_not_store_fake_candidate(monkeypatch, tmp_path):
    from internal.council import daily_pick_engine

    daily_pick_engine.DAILY_PICKS_PATH = str(tmp_path / "daily_picks.json")
    stub_daily_engine(monkeypatch, valid_pick())
    out = daily_pick_engine.get_or_create_today_pick(
        [{"netuid": 29, "name": "Coldint", "price": 28.50, "volume": 1}],
        {},
        feed_source="static-fallback",
    )
    assert out["action"] == "HOLD"
    assert out["candidate"] is None
    assert out.get("pick") is None


def test_data_hold_trail_gate_is_data_blocker(monkeypatch, tmp_path):
    import json

    from internal.learning import prediction_loop

    soul_map = tmp_path / "soul_map.json"
    soul_map.write_text(json.dumps({"soul_map_state": {}}))
    monkeypatch.setattr("internal.council.weights.SOUL_MAP_PATH", str(soul_map))
    events = []
    monkeypatch.setattr(
        "internal.learning.trail_events.emit_trail_event",
        lambda event_type, **kwargs: events.append({"event_type": event_type, **kwargs}),
    )
    prediction_loop.record_hold_decision(
        candidate=valid_pick(),
        reason="Data blocker: feed_not_live - no long call published",
        horizon_type="day",
        record_shadow=False,
    )
    assert events[0]["evidence"]["gate"] == "data_blocker"
