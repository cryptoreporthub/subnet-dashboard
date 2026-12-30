"""Regression tests for TaoMarketCap null-field and per-row fault tolerance hotfix."""
from __future__ import annotations


class _FakeResp:
    def __init__(self, status_code: int, payload):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


def test_parse_subnet_row_preserves_null_price_and_changes_as_none():
    from fetchers.taomarketcap import _parse_subnet_row

    raw = {
        "subnet": 0,
        "name": "Unknown",
        "symbol": None,
        "price": None,
        "emission": None,
        "volume": 243634.7436,
        "marketcap": 11871846.2637,
        "price_difference_day": None,
        "price_difference_week": None,
        "price_difference_month": None,
        "total_stake": None,
        "cost": None,
        "marketcap_rank": None,
        "delegation_count": None,
        "owner_count": None,
        "age_blocks": None,
    }
    parsed = _parse_subnet_row(raw)
    assert parsed["netuid"] == 0
    assert parsed["name"] == "SN0"
    assert parsed["symbol"] == ""
    assert parsed["price"] is None
    assert parsed["price_change_24h"] is None
    assert parsed["price_change_7d"] is None
    assert parsed["price_change_30d"] is None
    assert parsed["volume"] == 243634.74
    assert parsed["market_cap"] == 11871846.26
    assert parsed["emission"] == 0.0
    assert parsed["marketcap_rank"] == 0


def test_fetch_all_subnets_skips_bad_row_without_emptying_feed(monkeypatch):
    from fetchers import taomarketcap as tmc

    payload = [
        {
            "subnet": 0,
            "name": "Unknown",
            "price": 1.0,
            "price_difference_day": None,
            "price_difference_week": None,
            "price_difference_month": None,
        },
        "not-a-dict",
        {"subnet": None, "name": "BadNetuid", "price": 2.0},
        {
            "subnet": 1,
            "name": "Apex",
            "price": 0.05,
            "volume": 50000,
            "marketcap": 1000000,
            "price_difference_day": 3.5,
            "price_difference_week": None,
            "price_difference_month": None,
        },
    ]
    monkeypatch.setattr(
        "internal.http_client.sync_get",
        lambda url, timeout=15: _FakeResp(200, payload),
    )
    monkeypatch.setattr(tmc.time, "sleep", lambda _s: None)
    rows = tmc.fetch_all_subnets_from_api()
    assert rows is not None
    by_id = {r["netuid"]: r for r in rows}
    assert set(by_id) == {0, 1}
    assert by_id[0]["price_change_24h"] is None
    assert by_id[1]["price_change_24h"] == 3.5
    assert by_id[1]["price_change_7d"] is None


def test_tie_break_does_not_let_missing_price_change_beat_real_leader():
    from internal.council.hourly_pick import _apply_tie_break as hourly_tie_break
    from internal.council_ledger.scorer import apply_tie_break_pure as ledger_tie_break

    leader = {
        "subnet": {
            "netuid": 1,
            "name": "Apex",
            "price_change_24h": 2.5,
            "volume": 1000,
            "market_cap": 100000,
        },
        "score": {"confidence": 0.70, "expert_contributions": {"quant": 0.25, "technical": 0.25}},
    }
    runner_missing = {
        "subnet": {
            "netuid": 2,
            "name": "NewSN",
            "price_change_24h": None,
            "volume": 1000,
            "market_cap": 100000,
        },
        "score": {"confidence": 0.70, "expert_contributions": {"quant": 0.25, "technical": 0.25}},
    }
    runner_flat = {
        "subnet": {
            "netuid": 3,
            "name": "FlatSN",
            "price_change_24h": 0.0,
            "volume": 1000,
            "market_cap": 100000,
        },
        "score": {"confidence": 0.70, "expert_contributions": {"quant": 0.25, "technical": 0.25}},
    }
    for fn in (hourly_tie_break, ledger_tie_break):
        out_missing = fn(leader, runner_missing)
        assert out_missing["winner_changed"] is False
        out_flat = fn(leader, runner_flat)
        assert out_flat["winner_changed"] is True


def test_merged_taostats_zero_placeholder_defers_to_tmc_24h():
    """Taostats client uses 0.0 for missing 1d change; must not override TMC's real value."""
    from fetchers.merged_data import _merge_subnet

    ts_row = {"netuid": 1, "name": "Apex", "price_change_1d": 0.0}
    tmc_row = {
        "netuid": 1,
        "name": "Apex",
        "symbol": "APX",
        "price": 0.05,
        "price_change_24h": 4.2,
        "volume": 1000.0,
        "market_cap": 50000.0,
    }
    merged = _merge_subnet(None, ts_row, tmc_row)
    assert merged["price_change_24h"] == 4.2


def test_merged_data_handles_none_price_changes():
    from fetchers.merged_data import _merge_subnet

    tmc_row = {
        "netuid": 1,
        "name": "Apex",
        "symbol": "APX",
        "price": 0.05,
        "price_change_24h": None,
        "price_change_7d": None,
        "price_change_30d": None,
        "volume": 1000.0,
        "market_cap": 50000.0,
    }
    merged = _merge_subnet(None, None, tmc_row)
    assert merged["price_change_24h"] is None
    assert merged["price_change_7d"] is None
    assert merged["price_change_30d"] is None


def _subnets_sort_netuids(sort_field: str, order: str) -> list[int]:
    from starlette.requests import Request

    import server as srv

    base = {
        "items": [
            {"id": 0, "netuid": 0, "price_change_24h": None},
            {"id": 1, "netuid": 1, "price_change_24h": -1.0},
            {"id": 2, "netuid": 2, "price_change_24h": 4.2},
        ],
        "feed_meta": {"source": "test", "sources": ["test"], "universe_status": "ok"},
    }
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/subnets",
        "headers": [],
        "query_string": f"sort={sort_field}&order={order}".encode(),
    }
    out = srv._apply_subnets_query(base, Request(scope))
    return [row["netuid"] for row in out["subnets"]]


def test_subnets_sort_unknown_price_change_24h_last_on_desc():
    assert _subnets_sort_netuids("price_change_24h", "desc") == [2, 1, 0]


def test_subnets_sort_unknown_price_change_24h_last_on_asc():
    assert _subnets_sort_netuids("price_change_24h", "asc") == [1, 2, 0]


def test_homepage_ssr_renders_when_subnet_has_none_price_change_24h(monkeypatch):
    import server as srv

    def _boom(*_a, **_k):
        raise AssertionError("TaoMarketCap sync_get must not run in homepage SSR hotfix test")

    monkeypatch.setattr(srv, "_registry_shell_subnets", lambda: [])
    monkeypatch.setattr("internal.http_client.sync_get", _boom)

    ctx = srv._minimal_index_context(srv._HomepageStubRequest())
    ctx["subnets"] = [
        {"netuid": 0, "id": 0, "name": "Root", "price": 1.0, "price_change_24h": None, "emission": 0.0},
        {"netuid": 1, "id": 1, "name": "Apex", "price": 0.05, "price_change_24h": 4.2, "emission": 1.5},
    ]
    html = srv.templates.get_template("index.html").render(ctx)
    assert "Apex" in html
    assert "+4.20%" in html


def test_market_mood_proxy_skips_missing_price_change():
    import server as srv

    mood = srv._market_mood_proxy([
        {"netuid": 0, "price_change_24h": None},
        {"netuid": 1, "price_change_24h": 4.0},
    ])
    assert mood == 4.0
