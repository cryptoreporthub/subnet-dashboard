"""#1797: expired prices never show as live, and live prices are never dropped as expired."""

import json
import sqlite3
from datetime import datetime, timezone

import fetchers.merged_data as merged_data
import fetchers.taomarketcap as tmc
import internal.chain_client as chain_client
import pytest
from fetchers._sqlite import db_conn
from internal.message_intel import summary_bot
from internal.pump import taostats_overlay
from internal.simivision import caution_cells
from internal.subnet_universe import SubnetUniverseProvider, UniverseSnapshot, get_provider
from internal.subnets.feed import get_council_subnet_feed

EXPIRED = {"netuid": 1, "name": "SN1", "price": 0.99, "volume": 9.0, "price_change_24h": 50.0,
           "source": "taomarketcap", "sources": ["taomarketcap"]}


class _Chain:
    def is_healthy(self):
        return True

    def get_all_subnet_data(self):
        return [{"netuid": 1, "price": 0.02}]


@pytest.fixture
def old_cache(monkeypatch, tmp_path):
    """The row the previous release left on the volume: expired values, no stale flag."""
    monkeypatch.setattr(merged_data, "MERGED_DB_PATH", str(tmp_path / "merged.db"))
    merged_data._init_db()
    with db_conn(merged_data.MERGED_DB_PATH) as conn:
        conn.execute("INSERT INTO merged_cache VALUES (?, ?, ?)",
                     ("all_merged", json.dumps({"subnets": [EXPIRED]}), datetime.now().isoformat()))
        conn.commit()
    monkeypatch.setattr(tmc, "get_all_subnets", lambda: [{**EXPIRED, "stale": True}])
    monkeypatch.setattr(tmc, "_get_all_subnets_tao", lambda: [{**EXPIRED, "stale": True}])
    monkeypatch.setattr(chain_client, "get_default_client", _Chain)
    monkeypatch.setattr("fetchers.taostats_client.is_available", lambda: False)
    monkeypatch.setattr("fetchers.taostats_client.get_cached_metrics", lambda netuid: None)
    monkeypatch.setattr(taostats_overlay, "warm_taostats_metrics", lambda *a, **k: {})


def _publish(monkeypatch, rows, status="ok", degraded=False):
    provider = get_provider()
    monkeypatch.setattr(provider, "_snapshot", UniverseSnapshot(
        netuids=tuple(r["netuid"] for r in rows), rows=tuple(rows),
        resolved_at=datetime.now(timezone.utc).isoformat(), status=status, degraded=degraded))


def test_merged_data_ignores_the_cache_saved_before_the_fix(old_cache):
    rows = merged_data.get_merged_subnet_data()
    assert [(r["netuid"], r["price"], r["price_change_24h"]) for r in rows] == [(1, 0.02, None)]


def test_merged_data_still_serves_its_own_cache(old_cache, monkeypatch):
    first = merged_data.get_merged_subnet_data()
    monkeypatch.setattr(chain_client, "get_default_client", lambda: 1 / 0)
    assert merged_data.get_merged_subnet_data() == first


def test_pump_signals_ignore_the_cache_saved_before_the_fix(old_cache, monkeypatch):
    monkeypatch.setattr("internal.subnet_universe.get_pump_membership_rows", lambda: [])
    rows = taostats_overlay.load_subnets_for_pump_signals()
    assert [r["price"] for r in rows] == [0.02]


def test_gainers_is_empty_when_only_expired_rows_exist(old_cache, monkeypatch):
    _publish(monkeypatch, [{**EXPIRED, "source": "stale_cache", "stale": True}])
    assert "50.00%" not in summary_bot.handle_command("/gainers")


def test_gainers_lists_live_rows_only(old_cache, monkeypatch):
    _publish(monkeypatch, [{**EXPIRED, "source": "stale_cache", "stale": True},
                           {**EXPIRED, "netuid": 2, "price": 0.01025563661539936, "price_change_24h": 4.0}])
    out = summary_bot.handle_command("/gainers")
    assert "+4.00% · 0.01025564τ" in out and "50.00%" not in out


def test_gainers_is_empty_while_the_snapshot_is_held_back(old_cache, monkeypatch):
    _publish(monkeypatch, [EXPIRED], status="degraded", degraded=True)
    assert "50.00%" not in summary_bot.handle_command("/gainers")


def test_a_live_chain_price_survives_an_expired_tmc_row(monkeypatch):
    class _Down:
        def is_healthy(self):
            return False

    monkeypatch.setattr(merged_data, "_get_cached", lambda key: None)
    monkeypatch.setattr(merged_data, "_set_cache", lambda key, data: None)
    monkeypatch.setattr(chain_client, "get_default_client", _Down)
    monkeypatch.setattr("fetchers.taostats_client.is_available", lambda: False)
    monkeypatch.setattr("fetchers.taostats_client.get_cached_metrics", lambda netuid: None)
    monkeypatch.setattr("internal.live_subnets.get_live_subnets",
                        lambda: [{"netuid": 1, "name": "SN1", "price": 0.02, "source": "blockmachine"}])
    monkeypatch.setattr(tmc, "_get_all_subnets_tao", lambda: [{**EXPIRED, "stale": True}])
    rows = merged_data.get_merged_subnet_data()
    assert [(r["netuid"], r["price"], r["price_change_24h"]) for r in rows] == [(1, 0.02, None)]


def test_pump_overlay_never_adds_expired_rows_without_a_universe(old_cache, monkeypatch):
    monkeypatch.setattr("internal.subnet_universe.get_pump_membership_rows", lambda: [])
    monkeypatch.setattr(tmc, "_get_all_subnets_tao",
                        lambda: [{**EXPIRED, "stale": True}, {**EXPIRED, "netuid": 2, "stale": True}])
    rows = taostats_overlay.load_subnets_for_pump_signals()
    assert [(r["netuid"], r["price"], bool(r.get("stale"))) for r in rows] == [(1, 0.02, False)]


def test_pump_signals_leave_out_a_subnet_without_market_data(old_cache, monkeypatch):
    monkeypatch.setattr("internal.subnet_universe.get_pump_membership_rows", lambda: [
        {**EXPIRED, "netuid": 2}, {"netuid": 1, "source": "registry"}])
    assert [r["netuid"] for r in taostats_overlay.load_subnets_for_pump_signals()] == [2]


def test_market_mood_ignores_expired_moves():
    import server

    rows = [{**EXPIRED, "stale": True}, {**EXPIRED, "netuid": 2, "price_change_24h": -4.0}]
    live = [rows[1]]
    assert server._market_context_with_weights(rows) == server._market_context_with_weights(live)
    assert server._market_context_with_weights(rows)["tao_change_24h"] == -4.0


def test_timeout_fallback_sees_the_newest_published_list(monkeypatch, tmp_path):
    path = str(tmp_path / "subnet_universe.json")
    worker, web, web2 = (SubnetUniverseProvider(persist_file=path) for _ in range(3))
    worker._publish(UniverseSnapshot(netuids=(1, 2), rows=({"netuid": 1}, {"netuid": 2}),
                                     resolved_at="2026-12-31T00:00:00+00:00", status="ok", degraded=False))
    monkeypatch.setattr("internal.subnet_universe.is_universe_refresh_writer", lambda: False)
    assert web.get_lkg_or_emergency().netuids == (1, 2)
    assert web2.get_netuids() == [1, 2]


def test_pump_signals_use_the_live_feed_when_the_merged_cache_is_locked(old_cache, monkeypatch):
    def _locked(key):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr("internal.subnet_universe.get_pump_membership_rows", lambda: [])
    monkeypatch.setattr(merged_data, "_get_cached", _locked)
    monkeypatch.setattr(tmc, "get_all_subnets", lambda: [EXPIRED | {"netuid": 3, "price": 0.05}])
    assert [r["netuid"] for r in taostats_overlay.load_subnets_for_pump_signals()] == [3]


def test_caution_cells_ignore_expired_drops(monkeypatch):
    monkeypatch.setattr("internal.learning.trail_bus.emit_signal_triggered", lambda **kw: None)
    monkeypatch.setattr(caution_cells, "_mark_flagged", lambda netuid: None)
    drop = {**EXPIRED, "price_change_24h": -25.0, "price_change_7d": -40.0}
    rows = [{**drop, "stale": True}, {**drop, "netuid": 2}]
    assert [c["netuid"] for c in caution_cells.build_caution_cells(rows, market_context={})] == [2]


def test_council_feed_leaves_out_rows_without_market_data(monkeypatch):
    _publish(monkeypatch, [EXPIRED, {"netuid": 2, "source": "registry"}, {"netuid": 3, "source": "none"}])
    assert [r["netuid"] for r in get_council_subnet_feed()[0]] == [1]


def test_weighed_shortlist_needs_the_live_feed(monkeypatch):
    import server

    monkeypatch.setattr(server, "_get_subnets_with_source", lambda timeout=None: ([], "none"))
    monkeypatch.setattr(server, "_get_subnets_hydrate", lambda: ([{**EXPIRED, "source": "registry"}], "registry-fallback"))
    monkeypatch.setattr("internal.council.shortlist_cache.cached_shortlist", lambda pick, build: build())
    monkeypatch.setattr("internal.learning.dpick_shortlist.attach_shortlist_to_daily_pick",
                        lambda pick, subnets, context: {"shortlist": [s["netuid"] for s in subnets]})
    assert server._daily_pick_weighed_shortlist({"netuid": 1}) == []


def test_built_in_example_rows_are_never_live(monkeypatch):
    import server
    from internal.council.snapshot_coverage import membership_scoring_candidate_rows

    monkeypatch.setattr("internal.subnets.feed.load_subnets_for_display", lambda timeout=None: [])
    rows, source = server._get_subnets_hydrate()
    assert rows and source == "static-fallback"
    assert membership_scoring_candidate_rows([12, 19, 29], rows)[0] == []
    assert server._ordered_hour_picks(rows, {}, feed_source=source) == []


def test_a_failed_read_of_the_published_list_is_tried_again(monkeypatch, tmp_path):
    path = str(tmp_path / "subnet_universe.json")
    worker, web = SubnetUniverseProvider(persist_file=path), SubnetUniverseProvider(persist_file=path)
    worker._publish(UniverseSnapshot(netuids=(1, 2), rows=({"netuid": 1}, {"netuid": 2}),
                                     resolved_at="2026-12-31T00:00:00+00:00", status="ok", degraded=False))
    monkeypatch.setattr("internal.subnet_universe.is_universe_refresh_writer", lambda: False)
    with monkeypatch.context() as broken:
        broken.setattr("builtins.open", lambda *a, **k: (_ for _ in ()).throw(OSError("EIO")))
        web.get_snapshot()
    assert web.get_snapshot().netuids == (1, 2)
