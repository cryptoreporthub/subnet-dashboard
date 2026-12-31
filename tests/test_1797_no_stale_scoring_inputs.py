"""#1797: rows from an expired TaoMarketCap cache never reach pump or judge inputs."""

import fetchers.merged_data as merged_data
import fetchers.taomarketcap as tmc
import internal.chain_client as chain_client
from internal.judges import council_routes, subnet_judges
from internal.pump import taostats_overlay
from internal.pump_tracker import adapter


def _stale(netuid, **extra):
    return {"netuid": netuid, "name": f"SN{netuid}", "price": 0.99, "volume": 9.0,
            "emission": 5.0, "price_change_24h": 50.0, "stale": True, **extra}


class _Chain:
    def is_healthy(self):
        return True

    def get_all_subnet_data(self):
        return [{"netuid": 1, "price": 0.02}]


def _empty_universe(monkeypatch, market):
    monkeypatch.setattr("internal.subnet_universe.get_pump_membership_rows", lambda: [])
    monkeypatch.setattr(merged_data, "_get_cached", lambda key: None)
    monkeypatch.setattr(merged_data, "get_merged_subnet_data", lambda: market)
    monkeypatch.setattr(tmc, "get_all_subnets", lambda: [_stale(1), _stale(2)])
    monkeypatch.setattr(tmc, "_get_all_subnets_tao", lambda: [_stale(1), _stale(2)])
    monkeypatch.setattr(taostats_overlay, "warm_taostats_metrics", lambda *a, **k: {})


def test_pump_signals_skip_stale_rows_without_a_universe(monkeypatch):
    _empty_universe(monkeypatch, [])
    rows = taostats_overlay.load_subnets_for_pump_signals()
    assert not [r for r in rows if r.get("stale") or r.get("price") == 0.99]


def test_pump_signals_fall_through_to_fresh_rows(monkeypatch):
    _empty_universe(monkeypatch, [{"netuid": 3, "price": 0.02, "volume": 1.0, "price_change_24h": 1.0}])
    rows = taostats_overlay.load_subnets_for_pump_signals()
    assert [r["netuid"] for r in rows if r.get("price")] == [3]


def test_merged_data_ignores_stale_tmc_values(monkeypatch, tmp_path):
    monkeypatch.setattr(tmc, "get_all_subnets", lambda: [_stale(1), _stale(2)])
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


def test_judge_fallback_never_scores_stale_rows(monkeypatch):
    monkeypatch.setattr(merged_data, "get_merged_subnet_data", lambda: [])
    monkeypatch.setattr(tmc, "get_all_subnets", lambda: [_stale(1)])
    assert subnet_judges.score_all_subnets() == []


def test_council_sync_fallback_never_scores_stale_rows(monkeypatch):
    monkeypatch.setattr(council_routes, "_get_subnets_for_scoring", lambda: ([], "none"))
    monkeypatch.setattr(tmc, "get_all_subnets", lambda: [_stale(1)])
    assert council_routes._api_council_sync_inner()["subnets"] == []


def test_pump_ladder_input_skips_stale_rows(monkeypatch):
    monkeypatch.setattr(tmc, "get_all_subnets", lambda: [_stale(1), {"netuid": 2, "price": 0.1}])
    assert [r["netuid"] for r in adapter._load_subnets() if r.get("price")] == [2]
