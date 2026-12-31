"""#1797: pump signals must not treat a carried or chain-only universe row as live."""

import fetchers.merged_data as merged_data
import internal.subnet_universe as universe
from internal.pump import taostats_overlay


def _row(netuid, **extra):
    row = {"netuid": netuid, "price": 1.0, "volume": 5.0, "price_change_24h": 0.1,
           "buy_volume_24h": 1.0, "sell_volume_24h": 1.0}
    row.update(extra)
    return row


def _load(monkeypatch, universe_rows, cached_rows):
    monkeypatch.setattr(universe, "get_pump_membership_rows", lambda: universe_rows)
    monkeypatch.setattr(merged_data, "_get_cached", lambda key: {"subnets": cached_rows})
    monkeypatch.setattr(taostats_overlay, "_rows_lack_pump_flow_fields", lambda rows: False)
    return taostats_overlay.load_subnets_for_pump_signals()


def test_stale_universe_rows_are_left_out_even_with_cached_market_rows(monkeypatch):
    rows = _load(
        monkeypatch,
        [_row(1), _row(2, stale=True, source="stale_cache"), _row(3, stale=True, source="chain_only")],
        [_row(1), _row(2), _row(3)],
    )
    assert [r["netuid"] for r in rows] == [1]


def test_all_stale_gives_no_signal_rows(monkeypatch):
    assert _load(monkeypatch, [_row(2, stale=True)], [_row(2)]) == []
