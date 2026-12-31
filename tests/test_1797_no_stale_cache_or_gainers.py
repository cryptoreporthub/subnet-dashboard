"""#1797: a merged cache saved before the fix, and /gainers, never show expired prices as live."""

import json
from datetime import datetime, timezone

import fetchers.merged_data as merged_data
import fetchers.taomarketcap as tmc
import internal.chain_client as chain_client
import pytest
from fetchers._sqlite import db_conn
from internal.message_intel import summary_bot
from internal.pump import taostats_overlay
from internal.subnet_universe import UniverseSnapshot, get_provider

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
