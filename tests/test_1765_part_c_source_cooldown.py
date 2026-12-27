"""Issue #1771 / #1765 Part C — process-wide provider cooldown across netuids."""

from __future__ import annotations

import json
import math
import time
from datetime import datetime, timedelta, timezone

import requests

import internal.council.price_reference as pr
import internal.indicators.price_cache_refresher as pcr
import internal.indicators.price_fetcher as pf
from tests.test_price_fetcher_concurrency import (
    _hourly_candles,
    _raise_429,
    _read_row,
    _write_cache,
)


def _write_pairs_map(path, pairs_dict: dict) -> str:
    path.write_text(json.dumps(pairs_dict), encoding="utf-8")
    return str(path)


def _raise_http_status(code: int):
    def _boom(*_args, **_kwargs):
        resp = requests.Response()
        resp.status_code = code
        raise requests.HTTPError(f"{code} error", response=resp)

    return _boom


def _gecko_pair(pool: str) -> dict:
    return {
        "geckoterminal": {
            "network": "bittensor",
            "pool": pool,
            "base_is_alpha": True,
            "price_token": "base",
        }
    }


def _tmc_only_pairs(tmp_path, *netuids):
    path = tmp_path / "price_pairs.json"
    path.write_text(json.dumps({n: {"taomarketcap_netuid": n} for n in netuids}))
    return str(path)


def _stale_native_gecko_row(candles: list) -> dict:
    return {
        "source": "geckoterminal",
        "unit": "tao",
        "cached_at": time.time() - 7200,
        "fetched_at": pf._now_iso(),
        "candles": candles,
    }


def test_gecko_429_pauses_other_netuid_without_sleep_or_row_copy(tmp_path, monkeypatch):
    """1: Gecko 429 on netuid 1 pauses Gecko for netuid 2 without pace sleep or row cooldown copy."""
    cache = tmp_path / "price_cache.json"
    pairs = tmp_path / "price_pairs.json"
    _write_cache(cache, {})
    _write_pairs_map(pairs, {"1": _gecko_pair("pool-1"), "2": _gecko_pair("pool-2")})

    gecko_calls: list[str] = []
    tmc_candles = _hourly_candles(48)

    def _gecko(network, pool, days=7, gecko_cfg=None):
        gecko_calls.append(pool)
        _raise_429(retry_after="120")()

    def _tmc(netuid, days=7):
        if str(netuid) == "2":
            return tmc_candles
        return []

    sleeps: list[float] = []
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "_fetch_geckoterminal_ohlcv", _gecko)
    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", _tmc)
    monkeypatch.setattr(pf, "_fetch_rpc_subnet_candles", lambda *_a, **_k: [])
    monkeypatch.setattr(pcr.time, "sleep", lambda sec: sleeps.append(sec))

    summary = pcr.run_refresh_cycle(
        cache_path=str(cache), pairs_path=str(pairs), netuids=["1", "2"]
    )
    assert summary["ok"] is True
    assert gecko_calls == ["pool-1"]
    assert len(sleeps) == 1

    row1 = _read_row(cache, "1")
    row2 = _read_row(cache, "2")
    assert row1 is not None and "geckoterminal" in (row1.get("source_retry_after") or {})
    assert row2 is not None and row2.get("source") == "taomarketcap_derived"
    assert not row2.get("source_retry_after")


def test_non_429_error_sets_no_cross_netuid_cooldown(tmp_path, monkeypatch):
    """2: Non-429 errors set no cross-netuid cooldown."""
    cache = tmp_path / "price_cache.json"
    pairs = tmp_path / "price_pairs.json"
    _write_cache(cache, {})
    _write_pairs_map(
        pairs,
        {
            "1": _gecko_pair("pool-1"),
            "2": _gecko_pair("pool-2"),
            "3": _gecko_pair("pool-3"),
        },
    )

    gecko_calls: list[str] = []
    ok_candles = _hourly_candles(48)

    def _gecko(network, pool, days=7, gecko_cfg=None):
        gecko_calls.append(pool)
        if pool == "pool-1":
            _raise_http_status(502)()
        if pool == "pool-2":
            raise RuntimeError("transient socket timeout")
        return ok_candles

    sleeps: list[float] = []
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "_fetch_geckoterminal_ohlcv", _gecko)
    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", lambda *_a, **_k: [])
    monkeypatch.setattr(pf, "_fetch_rpc_subnet_candles", lambda *_a, **_k: [])
    monkeypatch.setattr(pcr.time, "sleep", lambda sec: sleeps.append(sec))

    pcr.run_refresh_cycle(
        cache_path=str(cache), pairs_path=str(pairs), netuids=["1", "2", "3"]
    )

    assert gecko_calls == ["pool-1", "pool-2", "pool-3"]
    assert len(sleeps) == 3
    row1 = _read_row(cache, "1")
    row3 = _read_row(cache, "3")
    assert not (row1 or {}).get("source_retry_after")
    assert row3 is not None and row3.get("source") == "geckoterminal"


def test_tmc_429_blocks_blockmachine_when_cold_and_allows_when_fresh(tmp_path, monkeypatch):
    """3: TMC 429 blocks blockmachine when TMC candle cache is cold; allows when fresh."""
    cache = tmp_path / "price_cache.json"
    pairs = tmp_path / "price_pairs.json"
    _write_cache(cache, {})
    _write_pairs_map(pairs, {"10": {"taomarketcap_netuid": "10"}, "11": {"taomarketcap_netuid": "11"}})

    tmc_calls: list[str] = []
    rpc_calls: list[str] = []
    rpc_candles = _hourly_candles(48)

    def _tmc(netuid, days=7):
        tmc_calls.append(str(netuid))
        _raise_429(retry_after="180")()

    def _rpc(netuid, days=7):
        rpc_calls.append(str(netuid))
        return rpc_candles

    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", _tmc)
    monkeypatch.setattr(pf, "_fetch_rpc_subnet_candles", _rpc)
    monkeypatch.setitem(pf._tmc_candles_cache, "data", None)
    monkeypatch.setitem(pf._tmc_candles_cache, "cached_at", 0.0)

    out10 = pf._fetch_ohlcv_and_maybe_write(
        "10", days=7, cache_path=str(cache), pairs_path=str(pairs)
    )
    assert out10.source == "unavailable"
    assert tmc_calls == ["10"]
    assert rpc_calls == []

    out11_cold = pf._fetch_ohlcv_and_maybe_write(
        "11", days=7, cache_path=str(cache), pairs_path=str(pairs)
    )
    assert out11_cold.dispatched is False
    assert tmc_calls == ["10"]
    assert rpc_calls == []
    assert "11" not in json.loads(cache.read_text(encoding="utf-8"))

    monkeypatch.setitem(pf._tmc_candles_cache, "data", _hourly_candles(48))
    monkeypatch.setitem(pf._tmc_candles_cache, "cached_at", time.time())
    out11_fresh = pf._fetch_ohlcv_and_maybe_write(
        "11", days=7, cache_path=str(cache), pairs_path=str(pairs)
    )
    assert out11_fresh.source == "blockmachine_derived"
    assert tmc_calls == ["10"]
    assert rpc_calls == ["11"]
    row11 = _read_row(cache, "11")
    assert row11 is not None and not row11.get("source_retry_after")


def test_blockmachine_path_429_cools_taomarketcap(tmp_path, monkeypatch):
    """4: HTTP 429 inside the blockmachine path records taomarketcap cooldown (not blockmachine)."""
    cache = tmp_path / "price_cache.json"
    pairs = tmp_path / "price_pairs.json"
    _write_cache(cache, {})
    _write_pairs_map(pairs, {"30": {"taomarketcap_netuid": "30"}})
    pf.reset_source_cooldowns()
    pf._record_source_cooldown("taomarketcap", time.time() + 3600)

    class _FakeClient:
        def is_healthy(self):
            return True

        def get_alpha_price(self, _netuid):
            return 1.0

    tmc_subnet_calls: list[str] = []
    tmc_candle_calls = {"n": 0}

    def _tmc_candles_429(timeout=30):
        tmc_candle_calls["n"] += 1
        return _raise_429(retry_after="240")()

    def _tmc_subnet(*_a, **_k):
        tmc_subnet_calls.append("subnet")
        raise AssertionError("taomarketcap source should be skipped under module cooldown")

    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "_get_chain_client", lambda: _FakeClient())
    monkeypatch.setitem(pf._tmc_candles_cache, "data", _hourly_candles(48))
    monkeypatch.setitem(pf._tmc_candles_cache, "cached_at", time.time())
    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", _tmc_subnet)
    monkeypatch.setattr(pf, "_fetch_tmc_candles", _tmc_candles_429)

    before = time.time()
    out = pf._fetch_ohlcv_and_maybe_write(
        "30", days=7, cache_path=str(cache), pairs_path=str(pairs)
    )
    assert out.dispatched is True
    assert tmc_subnet_calls == []
    assert tmc_candle_calls["n"] == 1
    assert out.source == "unavailable"
    row = _read_row(cache, "30")
    assert row is not None
    src_cd = row.get("source_retry_after") or {}
    assert "taomarketcap" in src_cd
    assert "blockmachine" not in src_cd
    assert src_cd["taomarketcap"] >= before + 230
    assert src_cd["taomarketcap"] >= before + 230
    assert pf._effective_source_retry_after(None, "taomarketcap") is not None


def test_all_sources_cooling_hydrate_false_restores_budget(tmp_path, monkeypatch):
    """5: Module-wide cooldowns with no dispatch → hydrate False and hydration budget restored."""
    netuid = "31"
    pr._hydrate_memo.clear()
    cache = tmp_path / "price_cache.json"
    pairs = _tmc_only_pairs(tmp_path, netuid)
    _write_cache(
        cache,
        {
            netuid: {
                "source": "taomarketcap_derived",
                "cached_at": time.time() - 9999,
                "fetched_at": pf._now_iso(),
                "candles": _hourly_candles(35),
            }
        },
    )
    future = time.time() + 3600
    pf._record_source_cooldown("taomarketcap", future)
    pf._record_source_cooldown("geckoterminal", future)
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "PRICE_PAIRS_PATH", pairs)
    fetch_calls: list[str] = []

    def _boom(*_a, **_k):
        fetch_calls.append("fetch")
        raise AssertionError("must not fetch when all sources are cooling")

    monkeypatch.setattr(pf, "_fetch_geckoterminal_ohlcv", _boom)
    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", _boom)
    monkeypatch.setattr(pf, "_fetch_rpc_subnet_candles", _boom)

    with pr.resolver_hydration_budget(1):
        ok = pr.hydrate_candles_for_netuid(netuid, cache_path=str(cache))
        assert ok is False
        assert pr._resolver_hydration_budget.get() == 1
    assert fetch_calls == []


def test_effective_source_retry_after_later_deadline_wins_and_ignores_non_finite():
    """6: Row vs module deadlines — later wins; non-finite ignored; shorter record does not overwrite."""
    now = time.time()
    pf.reset_source_cooldowns()
    assert pf._effective_source_retry_after(None, "geckoterminal") is None
    assert pf._effective_source_retry_after({}, "geckoterminal") is None

    pf._record_source_cooldown("geckoterminal", float("inf"))
    pf._record_source_cooldown("geckoterminal", float("-inf"))
    pf._record_source_cooldown("geckoterminal", float("nan"))
    assert pf._effective_source_retry_after(None, "geckoterminal") is None

    pf._record_source_cooldown("geckoterminal", now + 600.0)
    row = {"source_retry_after": {"geckoterminal": now + 100.0}}
    eff = pf._effective_source_retry_after(row, "geckoterminal")
    assert eff == (now + 600.0)
    assert row["source_retry_after"]["geckoterminal"] == (now + 100.0)

    pf._record_source_cooldown("geckoterminal", now + 120.0)
    assert pf._effective_source_retry_after(None, "geckoterminal") == (now + 600.0)

    later_row = {"source_retry_after": {"geckoterminal": now + 900.0}}
    assert pf._effective_source_retry_after(later_row, "geckoterminal") == (now + 900.0)

    nan_row = {"source_retry_after": {"geckoterminal": math.nan}}
    assert pf._effective_source_retry_after(nan_row, "geckoterminal") == (now + 600.0)


def test_provider_called_again_after_deadline_passes(tmp_path, monkeypatch):
    """7: After module cooldown expires, the provider is called again."""
    cache = tmp_path / "price_cache.json"
    pairs = tmp_path / "price_pairs.json"
    _write_cache(cache, {})
    _write_pairs_map(pairs, {"40": _gecko_pair("pool-40")})

    gecko_calls: list[int] = []
    clock = {"t": 1_000_000.0}

    def _gecko(*_a, **_k):
        gecko_calls.append(1)
        if len(gecko_calls) == 1:
            return _raise_429(retry_after="10")()
        return _hourly_candles(48)

    monkeypatch.setattr(time, "time", lambda: clock["t"])
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "_fetch_geckoterminal_ohlcv", _gecko)
    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", lambda *_a, **_k: [])
    monkeypatch.setattr(pf, "_fetch_rpc_subnet_candles", lambda *_a, **_k: [])

    pf._fetch_ohlcv_and_maybe_write(
        "40", days=7, cache_path=str(cache), pairs_path=str(pairs)
    )
    assert len(gecko_calls) == 1

    row = _read_row(cache, "40")
    row["cached_at"] = clock["t"] - 9999
    row.pop("retry_after", None)
    _write_cache(cache, {"40": row})
    clock["t"] += 11.0
    pf._fetch_ohlcv_and_maybe_write(
        "40", days=7, cache_path=str(cache), pairs_path=str(pairs), ignore_ttl=True
    )
    assert len(gecko_calls) == 2


def test_cold_cache_with_live_module_cooldown_no_false_row(tmp_path, monkeypatch):
    """8: Missing/corrupt cache row under module cooldown does not raise or write a false row."""
    cache = tmp_path / "price_cache.json"
    pairs = tmp_path / "price_pairs.json"
    cache.write_text("not-json{{{", encoding="utf-8")
    _write_pairs_map(pairs, {"50": _gecko_pair("pool-50")})

    future = time.time() + 3600
    pf._record_source_cooldown("geckoterminal", future)
    pf._record_source_cooldown("taomarketcap", future)
    monkeypatch.setitem(pf._tmc_candles_cache, "data", None)
    monkeypatch.setitem(pf._tmc_candles_cache, "cached_at", 0.0)
    gecko_calls: list[str] = []

    def _gecko(*_a, **_k):
        gecko_calls.append("gecko")
        return _hourly_candles(48)

    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "_fetch_geckoterminal_ohlcv", _gecko)
    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", lambda *_a, **_k: [])
    monkeypatch.setattr(pf, "_fetch_rpc_subnet_candles", lambda *_a, **_k: [])

    out = pf._fetch_ohlcv_work(
        "50",
        cache_path=str(cache),
        pairs_path=str(pairs),
        use_cache=True,
    )
    assert out.dispatched is False
    assert gecko_calls == []
    text = cache.read_text(encoding="utf-8")
    if text.strip().startswith("{"):
        assert "50" not in json.loads(text)


def test_refresher_netuids_none_visits_stalest_first(tmp_path, monkeypatch):
    """9: run_refresh_cycle(netuids=None) refreshes stalest cached_at first (single snapshot)."""
    cache = tmp_path / "price_cache.json"
    pairs = tmp_path / "price_pairs.json"
    now = time.time()
    _write_pairs_map(
        pairs,
        {
            "1": {"taomarketcap_netuid": "1"},
            "2": {"taomarketcap_netuid": "2"},
            "3": {"taomarketcap_netuid": "3"},
        },
    )
    _write_cache(
        cache,
        {
            "1": {
                "source": "taomarketcap_derived",
                "cached_at": now - 100,
                "fetched_at": pf._now_iso(),
                "candles": _hourly_candles(35),
            },
            "2": {
                "source": "taomarketcap_derived",
                "cached_at": now - 300,
                "fetched_at": pf._now_iso(),
                "candles": _hourly_candles(35),
            },
        },
    )

    visited: list[str] = []
    real_refresh = pcr._refresh_netuid_entry

    def _track(netuid, **kwargs):
        visited.append(str(netuid))
        return None

    monkeypatch.setattr(pcr, "_refresh_netuid_entry", _track)
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    stats = pcr.run_refresh_cycle(
        cache_path=str(cache), pairs_path=str(pairs), netuids=None, batch_size=10
    )
    assert stats["ok"] is True
    # missing key 3 is stalest (no row), then 2 (older cached_at), then 1
    assert visited[:3] == ["3", "2", "1"]