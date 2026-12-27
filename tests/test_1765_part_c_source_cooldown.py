"""Issue #1771 / #1765 Part C - process-wide provider cooldown across netuids."""

from __future__ import annotations

import json
import math
import time

import requests

import internal.council.price_reference as pr
import internal.indicators.price_cache_refresher as pcr
import internal.indicators.price_fetcher as pf
from tests.test_price_fetcher_concurrency import (
    _hourly_candles,
    _raise_429,
    _read_row,
    _tmc_only_pairs,
    _write_cache,
)


def _gecko_pair(pool: str) -> dict:
    return {
        "geckoterminal": {
            "network": "bittensor",
            "pool": pool,
            "base_is_alpha": True,
            "price_token": "base",
        }
    }


def _setup(tmp_path, pairs_dict: dict, cache_dict: dict | None = None):
    cache = tmp_path / "price_cache.json"
    pairs = tmp_path / "price_pairs.json"
    _write_cache(cache, {} if cache_dict is None else cache_dict)
    pairs.write_text(json.dumps(pairs_dict), encoding="utf-8")
    return cache, str(pairs)


def _row(source: str, cached_at: float, n: int = 35) -> dict:
    return {
        "source": source,
        "cached_at": cached_at,
        "fetched_at": pf._now_iso(),
        "candles": _hourly_candles(n),
    }


def _patch_fetch(monkeypatch, *, gecko=None, tmc=None, rpc=None, sleeps=None, cold_tmc: bool = False):
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    if gecko is not None:
        monkeypatch.setattr(pf, "_fetch_geckoterminal_ohlcv", gecko)
    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", tmc or (lambda *_a, **_k: []))
    monkeypatch.setattr(pf, "_fetch_rpc_subnet_candles", rpc or (lambda *_a, **_k: []))
    if sleeps is not None:
        monkeypatch.setattr(pcr.time, "sleep", lambda sec: sleeps.append(sec))
    if cold_tmc:
        monkeypatch.setitem(pf._tmc_candles_cache, "data", None)
        monkeypatch.setitem(pf._tmc_candles_cache, "cached_at", 0.0)


def _raise_http_status(code: int):
    resp = requests.Response()
    resp.status_code = code
    raise requests.HTTPError(f"{code} error", response=resp)


def test_gecko_429_pauses_other_netuid_without_sleep_or_row_copy(tmp_path, monkeypatch):
    """1: Gecko 429 on netuid 1 pauses Gecko for netuid 2 without pace sleep or row cooldown copy."""
    cache, pairs = _setup(tmp_path, {"1": _gecko_pair("pool-1"), "2": _gecko_pair("pool-2")})
    gecko_calls, sleeps = [], []
    tmc_candles = _hourly_candles(48)

    def _gecko(_net, pool, days=7, gecko_cfg=None):
        gecko_calls.append(pool)
        _raise_429(retry_after="120")()

    _patch_fetch(
        monkeypatch,
        gecko=_gecko,
        tmc=lambda nid, days=7: tmc_candles if str(nid) == "2" else [],
        sleeps=sleeps,
    )
    summary = pcr.run_refresh_cycle(cache_path=str(cache), pairs_path=pairs, netuids=["1", "2"])
    assert summary["ok"] is True
    assert gecko_calls == ["pool-1"]
    assert len(sleeps) == 1
    assert "geckoterminal" in (_read_row(cache, "1").get("source_retry_after") or {})
    row2 = _read_row(cache, "2")
    assert row2.get("source") == "taomarketcap_derived" and not row2.get("source_retry_after")


def test_non_429_error_sets_no_cross_netuid_cooldown(tmp_path, monkeypatch):
    """2: Non-429 errors set no cross-netuid cooldown."""
    cache, pairs = _setup(tmp_path, {str(i): _gecko_pair(f"pool-{i}") for i in (1, 2, 3)})
    gecko_calls, sleeps = [], []
    ok_candles = _hourly_candles(48)

    def _gecko(_net, pool, days=7, gecko_cfg=None):
        gecko_calls.append(pool)
        if pool == "pool-1":
            _raise_http_status(502)
        if pool == "pool-2":
            raise RuntimeError("transient socket timeout")
        return ok_candles

    _patch_fetch(monkeypatch, gecko=_gecko, sleeps=sleeps)
    pcr.run_refresh_cycle(cache_path=str(cache), pairs_path=pairs, netuids=["1", "2", "3"])
    assert gecko_calls == ["pool-1", "pool-2", "pool-3"]
    assert len(sleeps) == 3
    assert not (_read_row(cache, "1") or {}).get("source_retry_after")
    assert _read_row(cache, "3").get("source") == "geckoterminal"


def test_tmc_429_blocks_blockmachine_when_cold_and_allows_when_fresh(tmp_path, monkeypatch):
    """3: TMC 429 blocks blockmachine when TMC candle cache is cold; allows when fresh."""
    cache = tmp_path / "price_cache.json"
    _write_cache(cache, {})
    pairs = _tmc_only_pairs(tmp_path, "10", "11")
    tmc_calls, rpc_calls = [], []
    rpc_candles = _hourly_candles(48)

    def _tmc(nid, days=7):
        tmc_calls.append(str(nid))
        _raise_429(retry_after="180")()

    def _rpc(nid, days=7):
        rpc_calls.append(str(nid))
        return rpc_candles

    _patch_fetch(monkeypatch, tmc=_tmc, rpc=_rpc, cold_tmc=True)
    out10 = pf._fetch_ohlcv_and_maybe_write("10", days=7, cache_path=str(cache), pairs_path=pairs)
    assert out10.source == "unavailable" and tmc_calls == ["10"] and rpc_calls == []

    out11_cold = pf._fetch_ohlcv_and_maybe_write("11", days=7, cache_path=str(cache), pairs_path=pairs)
    assert out11_cold.dispatched is False and tmc_calls == ["10"] and rpc_calls == []
    assert "11" not in json.loads(cache.read_text(encoding="utf-8"))

    monkeypatch.setitem(pf._tmc_candles_cache, "data", _hourly_candles(48))
    monkeypatch.setitem(pf._tmc_candles_cache, "cached_at", time.time())
    out11_fresh = pf._fetch_ohlcv_and_maybe_write("11", days=7, cache_path=str(cache), pairs_path=pairs)
    assert out11_fresh.source == "blockmachine_derived" and tmc_calls == ["10"] and rpc_calls == ["11"]
    assert not _read_row(cache, "11").get("source_retry_after")


def test_blockmachine_path_429_cools_taomarketcap(tmp_path, monkeypatch):
    """4: HTTP 429 inside the blockmachine path records taomarketcap cooldown (not blockmachine)."""
    cache = tmp_path / "price_cache.json"
    _write_cache(cache, {})
    pairs = _tmc_only_pairs(tmp_path, "30")
    pf._record_source_cooldown("taomarketcap", time.time() + 60)

    class _FakeClient:
        is_healthy = staticmethod(lambda: True)
        get_alpha_price = staticmethod(lambda _nid: 1.0)

    tmc_candle_calls = 0

    def _tmc_candles_429(timeout=30):
        nonlocal tmc_candle_calls
        tmc_candle_calls += 1
        return _raise_429(retry_after="240")()

    tmc_subnet_calls = []

    def _no_tmc(*_a, **_k):
        tmc_subnet_calls.append(1)
        raise AssertionError("taomarketcap source should be skipped under module cooldown")

    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "_get_chain_client", lambda: _FakeClient())
    monkeypatch.setitem(pf._tmc_candles_cache, "data", _hourly_candles(48))
    monkeypatch.setitem(pf._tmc_candles_cache, "cached_at", time.time())
    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", _no_tmc)
    monkeypatch.setattr(pf, "_fetch_tmc_candles", _tmc_candles_429)

    before = time.time()
    out = pf._fetch_ohlcv_and_maybe_write("30", days=7, cache_path=str(cache), pairs_path=pairs)
    assert out.dispatched is True and out.source == "unavailable" and tmc_subnet_calls == [] and tmc_candle_calls == 1
    src_cd = _read_row(cache, "30").get("source_retry_after") or {}
    assert "taomarketcap" in src_cd and "blockmachine" not in src_cd
    assert src_cd["taomarketcap"] >= before + 230
    assert pf._effective_source_retry_after(None, "taomarketcap") >= before + 230


def test_all_sources_cooling_hydrate_false_restores_budget(tmp_path, monkeypatch):
    """5: Module-wide cooldowns with no dispatch -> hydrate False and hydration budget restored."""
    pr._hydrate_memo.clear()
    cache = tmp_path / "price_cache.json"
    _write_cache(cache, {"31": _row("taomarketcap_derived", time.time() - 9999)})
    pairs = _tmc_only_pairs(tmp_path, "31")
    future = time.time() + 3600
    pf._record_source_cooldown("taomarketcap", future)
    pf._record_source_cooldown("geckoterminal", future)

    fetch_calls = []

    def _boom(*_a, **_k):
        fetch_calls.append(1)
        raise AssertionError("must not fetch when all sources are cooling")

    monkeypatch.setattr(pf, "PRICE_PAIRS_PATH", pairs)
    _patch_fetch(monkeypatch, gecko=_boom, tmc=_boom, rpc=_boom, cold_tmc=True)

    with pr.resolver_hydration_budget(1):
        assert pr.hydrate_candles_for_netuid("31", cache_path=str(cache)) is False
        assert pr._resolver_hydration_budget.get() == 1
    assert fetch_calls == []


def test_effective_source_retry_after_later_deadline_wins_and_ignores_non_finite():
    """6: Row vs module deadlines - later wins; non-finite ignored; shorter record does not overwrite."""
    now = time.time()
    assert pf._effective_source_retry_after(None, "geckoterminal") is None
    assert pf._effective_source_retry_after({}, "geckoterminal") is None

    for bad in (float("inf"), float("-inf"), float("nan")):
        pf._record_source_cooldown("geckoterminal", bad)
    assert pf._effective_source_retry_after(None, "geckoterminal") is None

    pf._record_source_cooldown("geckoterminal", now + 600.0)
    row = {"source_retry_after": {"geckoterminal": now + 100.0}}
    assert pf._effective_source_retry_after(row, "geckoterminal") == now + 600.0
    assert row["source_retry_after"]["geckoterminal"] == now + 100.0

    pf._record_source_cooldown("geckoterminal", now + 120.0)
    assert pf._effective_source_retry_after(None, "geckoterminal") == now + 600.0
    assert pf._effective_source_retry_after({"source_retry_after": {"geckoterminal": now + 900.0}}, "geckoterminal") == now + 900.0
    assert pf._effective_source_retry_after({"source_retry_after": {"geckoterminal": math.nan}}, "geckoterminal") == now + 600.0


def test_provider_called_again_after_deadline_passes(tmp_path, monkeypatch):
    """7: After module cooldown expires, the provider is called again."""
    cache, pairs = _setup(tmp_path, {"40": _gecko_pair("pool-40")})
    gecko_calls, clock = [], {"t": 1_000_000.0}

    def _gecko(*_a, **_k):
        gecko_calls.append(1)
        if len(gecko_calls) == 1:
            return _raise_429(retry_after="10")()
        return _hourly_candles(48)

    monkeypatch.setattr(time, "time", lambda: clock["t"])
    _patch_fetch(monkeypatch, gecko=_gecko)
    pf._fetch_ohlcv_and_maybe_write("40", days=7, cache_path=str(cache), pairs_path=pairs)
    assert len(gecko_calls) == 1

    row = _read_row(cache, "40")
    row["cached_at"] = clock["t"] - 9999
    row.pop("retry_after", None)
    _write_cache(cache, {"40": row})
    clock["t"] += 11.0
    pf._fetch_ohlcv_and_maybe_write("40", days=7, cache_path=str(cache), pairs_path=pairs, ignore_ttl=True)
    assert len(gecko_calls) == 2


def test_cold_cache_with_live_module_cooldown_no_false_row(tmp_path, monkeypatch):
    """8: Corrupt cache row under module cooldown does not raise or produce a cache entry."""
    cache, pairs = _setup(tmp_path, {"50": _gecko_pair("pool-50")})
    cache.write_text("not-json{{{", encoding="utf-8")
    future = time.time() + 3600
    pf._record_source_cooldown("geckoterminal", future)
    pf._record_source_cooldown("taomarketcap", future)
    gecko_calls = []
    _patch_fetch(monkeypatch, gecko=lambda *_a, **_k: gecko_calls.append("gecko") or _hourly_candles(48), cold_tmc=True)

    out = pf._fetch_ohlcv_work("50", cache_path=str(cache), pairs_path=pairs, use_cache=True)
    assert out.dispatched is False and out.entry is None and gecko_calls == []
    assert cache.read_text(encoding="utf-8") == "not-json{{{"


def test_refresher_netuids_none_visits_stalest_first(tmp_path, monkeypatch):
    """9: run_refresh_cycle(netuids=None) refreshes stalest cached_at first (single snapshot)."""
    now = time.time()
    cache = tmp_path / "price_cache.json"
    _write_cache(cache, {"1": _row("taomarketcap_derived", now - 100), "2": _row("taomarketcap_derived", now - 300)})
    pairs = _tmc_only_pairs(tmp_path, "1", "2", "3")
    visited = []
    monkeypatch.setattr(pcr, "_refresh_netuid_entry", lambda nid, **_k: visited.append(str(nid)) and None)
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr("internal.subnet_universe.get_netuids", lambda: [])
    stats = pcr.run_refresh_cycle(cache_path=str(cache), pairs_path=pairs, netuids=None, batch_size=10)
    assert stats["ok"] is True and visited[:3] == ["3", "2", "1"]
