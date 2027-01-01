"""#1797: expired TaoMarketCap prices never reach a pump, judge, message or grading input."""

import fetchers.merged_data as merged_data
import fetchers.taomarketcap as tmc
import internal.chain_client as chain_client
import pytest
from internal.council import resolver
from internal.judges import council_routes, subnet_judges
from internal.pump import taostats_overlay
from internal.pump_tracker import adapter
from message_intel import price_tracker

pytestmark = pytest.mark.usefixtures("expired_tmc_cache")


class _Chain:
    def is_healthy(self):
        return True

    def get_all_subnet_data(self):
        return [{"netuid": 1, "price": 0.02}]


def _empty_universe(monkeypatch, market):
    monkeypatch.setattr("internal.subnet_universe.get_pump_membership_rows", lambda: [])
    monkeypatch.setattr(merged_data, "_get_cached", lambda key: None)
    monkeypatch.setattr(merged_data, "get_merged_subnet_data", lambda: market)
    monkeypatch.setattr(taostats_overlay, "warm_taostats_metrics", lambda *a, **k: {})


def test_the_reader_never_returns_expired_rows():
    assert tmc.get_all_subnets() == []
    assert tmc.get_subnet_data(1) is None


def test_pump_signals_skip_expired_rows_without_a_universe(monkeypatch):
    _empty_universe(monkeypatch, [])
    assert not [r for r in taostats_overlay.load_subnets_for_pump_signals() if r.get("price")]


def test_pump_signals_fall_through_to_live_rows(monkeypatch):
    _empty_universe(monkeypatch, [{"netuid": 3, "price": 0.02, "volume": 1.0, "price_change_24h": 1.0}])
    rows = taostats_overlay.load_subnets_for_pump_signals()
    assert [r["netuid"] for r in rows if r.get("price")] == [3]


def test_merged_data_ignores_expired_tmc_values(monkeypatch):
    monkeypatch.setattr(chain_client, "get_default_client", _Chain)
    monkeypatch.setattr(merged_data, "_get_cached", lambda key: None)
    monkeypatch.setattr(merged_data, "_set_cache", lambda key, data: None)
    monkeypatch.setattr("fetchers.taostats_client.is_available", lambda: False)
    monkeypatch.setattr("fetchers.taostats_client.get_cached_metrics", lambda netuid: None)
    rows = merged_data.get_merged_subnet_data()
    assert [r["netuid"] for r in rows] == [1]
    assert rows[0]["price"] == 0.02
    assert rows[0]["price_change_24h"] is None
    assert not rows[0]["volume"]
    assert "taomarketcap" not in rows[0]["sources"]


def test_judge_fallback_never_scores_expired_rows(monkeypatch):
    monkeypatch.setattr(merged_data, "get_merged_subnet_data", lambda: [])
    assert subnet_judges.score_all_subnets() == []


def test_council_sync_fallback_never_scores_expired_rows(monkeypatch):
    monkeypatch.setattr(council_routes, "_get_subnets_for_scoring", lambda: ([], "none"))
    assert council_routes._api_council_sync_inner()["subnets"] == []


def test_pump_ladder_input_skips_expired_rows():
    assert not [r for r in adapter._load_subnets() if r.get("price")]


def test_grading_never_uses_expired_prices(monkeypatch, tmp_path):
    monkeypatch.setattr(resolver, "PRICE_CACHE_PATH", str(tmp_path / "price_cache.json"))
    assert resolver.fetch_prices().get(1) != 0.99


def test_message_prices_never_use_expired_rows(monkeypatch):
    """The shared universe snapshot keeps the last known price for the dashboard, marked stale."""
    from types import SimpleNamespace

    rows = ({"netuid": 1, "price": 0.99, "stale": True}, {"netuid": 2, "price": 0.02, "source": "taomarketcap"})
    monkeypatch.setattr(
        "internal.subnet_universe.get_snapshot",
        lambda: SimpleNamespace(status="ok", degraded=False, rows=rows),
    )
    monkeypatch.setattr(price_tracker, "_SUBNET_PRICE_CACHE", {})
    monkeypatch.setattr(price_tracker, "_ALL_SUBNET_PRICE_CACHE", {"data": None, "cached_at": 0})
    assert {n: p["price"] for n, p in price_tracker.fetch_all_subnet_prices().items()} == {2: 0.02}
    assert price_tracker.fetch_subnet_price(1) is None
