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
        "none",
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

    monkeypatch.setattr(
        daily_pick_engine, "DAILY_PICKS_PATH", str(tmp_path / "daily_picks.json")
    )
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


def test_empty_daily_hold_passes_record_shadow_false(monkeypatch, tmp_path):
    from internal.council import daily_pick_engine

    monkeypatch.setattr(
        daily_pick_engine, "DAILY_PICKS_PATH", str(tmp_path / "daily_picks.json")
    )
    called = {}

    def _fake_hold(**kwargs):
        called.update(kwargs)

    monkeypatch.setattr(
        "internal.learning.prediction_loop.record_hold_decision", _fake_hold
    )
    out = daily_pick_engine.get_or_create_today_pick([], {}, feed_source="taomarketcap")
    assert out["action"] == "HOLD"
    assert out.get("hold_kind") == "data"
    assert called.get("record_shadow") is False


def test_empty_hourly_hold_kind_is_data():
    from internal.council.hourly_pick import clear_hourly_pick_cache, select_hourly_pick

    clear_hourly_pick_cache()
    out = select_hourly_pick([])
    assert out["action"] == "HOLD"
    assert out.get("hold_kind") == "data"


def test_empty_hourly_hold_record_shadow_false(monkeypatch):
    from internal.council.hourly_pick import clear_hourly_pick_cache, select_hourly_pick
    from internal.council.pick_scheduler import _record_hour_pick

    called = {}

    def _fake_hold(**kwargs):
        called.update(kwargs)

    monkeypatch.setattr(
        "internal.learning.prediction_loop.record_hold_decision", _fake_hold
    )
    clear_hourly_pick_cache()
    pick = select_hourly_pick([])
    _record_hour_pick(pick, [], {})
    assert called.get("record_shadow") is False
    assert called.get("candidate") is None


def test_get_subnets_with_source_root_only_is_none(monkeypatch):
    monkeypatch.setattr(
        "internal.subnets.feed.get_council_subnet_feed",
        lambda timeout=None: (
            [{"netuid": 0, "name": "Root", "price": 1.0, "source": "taomarketcap"}],
            "taomarketcap",
        ),
    )
    from server import _get_subnets_with_source

    rows, source = _get_subnets_with_source()
    assert rows == []
    assert source == "none"


def test_display_timeout_zero_falls_back_when_source_raises(monkeypatch):
    from internal.subnets import feed as feed_mod
    from internal.subnets.feed import load_pick_subnets, load_subnets_for_display

    def _boom(timeout=None):
        raise RuntimeError("live failed")

    monkeypatch.setattr(feed_mod, "load_subnets_source", _boom)
    monkeypatch.setattr(
        feed_mod,
        "registry_subnet_rows",
        lambda: [{"netuid": 8, "name": "Reg", "source": "registry"}],
    )
    monkeypatch.setattr("internal.subnet_names.enrich_subnet_rows", lambda rows: list(rows))
    display = load_subnets_for_display(timeout=0)
    assert display and display[0]["netuid"] == 8
    assert display[0]["source"] == "registry"
    pick_rows = load_pick_subnets()
    assert pick_rows and pick_rows[0]["netuid"] == 8
    assert pick_rows[0]["source"] == "registry"


def test_load_subnets_source_timeout_zero_inner_error_uses_registry(monkeypatch):
    from internal.subnets import feed as feed_mod

    monkeypatch.setattr(feed_mod, "load_subnets_snapshot_rows", lambda: [])

    def _boom():
        raise RuntimeError("live failed")

    monkeypatch.setattr(feed_mod, "_load_subnets_inner", _boom)
    monkeypatch.setattr(
        feed_mod,
        "_registry_fallback_rows",
        lambda: [{"netuid": 8, "source": "registry"}],
    )
    rows = feed_mod.load_subnets_source(timeout=0)
    assert rows and rows[0]["netuid"] == 8
    assert rows[0]["source"] == "registry"
