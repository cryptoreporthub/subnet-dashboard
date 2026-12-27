"""Issue #1768 - refetch must not shorten history or replace usable gecko rows."""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone

import pytest
import requests

import internal.indicators.price_fetcher as pf
from internal.council import price_reference as pr
from internal.indicators import price_cache_refresher as pcr
from internal.learning.pump_lead_recover import hydrate_candles_for_resolve
from tests.test_1765_pr1_price_cache import _deny_tmc_rpc, _merge_update, _pcr_run, _write_pairs
from tests.test_price_fetcher_concurrency import (
    _gecko_tmc_pairs,
    _hourly_candles,
    _raise_429,
    _read_row,
    _tmc_only_pairs,
    _write_cache,
)


def _hour_floor(when: datetime | None = None) -> datetime:
    return (when or datetime.now(timezone.utc)).replace(minute=0, second=0, microsecond=0)


def _covering_hourly(days: int) -> list[dict]:
    return _hourly_candles(days * 24, start=_hour_floor() - timedelta(hours=days * 24 - 1))


def _row(source: str, candles: list, *, cached_at: float | None = None, **extra) -> dict:
    return {
        "source": source,
        "cached_at": time.time() - 9999 if cached_at is None else cached_at,
        "fetched_at": pf._now_iso(),
        "candles": candles,
        **extra,
    }


def _assert_20d_gradeable(cache, netuid: str) -> None:
    status, price, meta = pr.price_at_resolve_at(
        netuid, _hour_floor() - timedelta(days=20), cache=json.loads(cache.read_text(encoding="utf-8"))
    )
    assert status == "ok" and price > 0, (status, price, meta)


def _assert_gecko_preserved(row: dict, candles: list) -> None:
    assert row["source"] == "geckoterminal" and row.get("unit") == "tao"
    assert len(row["candles"]) == len(candles)
    assert row["candles"][0]["timestamp"] == candles[0]["timestamp"]


def _raise_http_502(*_a, **_k):
    resp = requests.Response()
    resp.status_code = 502
    raise requests.HTTPError("502 Bad Gateway", response=resp)


@pytest.fixture
def live_cache(tmp_path, monkeypatch):
    pr._hydrate_hist_memo.clear()
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pcr.time, "sleep", lambda *_a, **_k: None)
    return tmp_path / "price_cache.json"


def test_hist_hydrate_8d_keeps_20d_gradeable_gecko_short_stub(tmp_path, monkeypatch, live_cache):
    netuid = "101"
    pairs = _write_pairs(tmp_path / "price_pairs.json", netuid)
    _write_cache(live_cache, {netuid: _row("geckoterminal", _covering_hourly(30), unit="tao")})
    _assert_20d_gradeable(live_cache, netuid)
    monkeypatch.setattr(pf, "PRICE_PAIRS_PATH", pairs)
    monkeypatch.setattr(pf, "_fetch_geckoterminal_ohlcv", lambda *_a, **_k: _covering_hourly(3))
    _deny_tmc_rpc(monkeypatch)
    assert pr.hydrate_candles_for_netuid_historical(
        netuid, _hour_floor() - timedelta(days=8), cache_path=str(live_cache)
    ) is True
    _assert_20d_gradeable(live_cache, netuid)
    row = _read_row(live_cache, netuid)
    assert row["source"] == "geckoterminal" and row.get("unit") == "tao"


@pytest.mark.parametrize(
    ("netuid", "source", "sparse"),
    [
        ("102", "taomarketcap_derived", False),
        ("103", "taomarketcap", False),
        ("104", "taomarketcap_derived", True),
    ],
)
def test_hist_hydrate_8d_keeps_20d_gradeable_derived(
    tmp_path, monkeypatch, live_cache, netuid, source, sparse
):
    end = _hour_floor()
    candles = (
        [
            {"timestamp": (end - timedelta(days=d)).isoformat(), "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0 + i * 0.1, "volume": 1.0}
            for i, d in enumerate((25, 20, 0))
        ]
        if sparse
        else _covering_hourly(30)
    )
    pairs = _tmc_only_pairs(tmp_path, netuid)
    _write_cache(live_cache, {netuid: _row(source, candles)})
    _assert_20d_gradeable(live_cache, netuid)
    days_seen: list[int] = []

    def honor_days(_nid, days=7, **_k):
        days_seen.append(int(days))
        return _covering_hourly(int(days))

    monkeypatch.setattr(pf, "PRICE_PAIRS_PATH", pairs)
    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", honor_days)
    monkeypatch.setattr(pf, "_fetch_rpc_subnet_candles", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("rpc")))
    assert pr.hydrate_candles_for_netuid_historical(
        netuid, end - timedelta(days=8), cache_path=str(live_cache)
    ) is True
    _assert_20d_gradeable(live_cache, netuid)
    assert days_seen and max(days_seen) >= 20
    assert _read_row(live_cache, netuid)["source"] in (source, "taomarketcap_derived")


def test_pump_lead_hydrate_keeps_30d_gecko(tmp_path, monkeypatch, live_cache):
    netuid = "105"
    pairs = _write_pairs(tmp_path / "price_pairs.json", netuid)
    candles = _covering_hourly(30)
    _write_cache(live_cache, {netuid: _row("geckoterminal", candles, unit="tao")})
    monkeypatch.setattr(pf, "PRICE_PAIRS_PATH", pairs)
    monkeypatch.setattr(pf, "_fetch_geckoterminal_ohlcv", lambda *_a, **_k: _covering_hourly(7))
    _deny_tmc_rpc(monkeypatch)
    out = hydrate_candles_for_resolve(netuid, _hour_floor() - timedelta(days=40), cache_path=str(live_cache))
    assert out["hydrated"] is True, out
    row = _read_row(live_cache, netuid)
    assert row["source"] == "geckoterminal" and row.get("unit") == "tao"
    assert any(c["timestamp"] == candles[0]["timestamp"] for c in row["candles"])
    _assert_20d_gradeable(live_cache, netuid)


@pytest.mark.parametrize(("via", "netuid", "retry_hdr"), [("fetch", "106", "3600"), ("refresher", "107", "120")])
def test_gecko_429_preserves_usable_row_without_fallback(
    tmp_path, monkeypatch, live_cache, via, netuid, retry_hdr
):
    pairs = _gecko_tmc_pairs(tmp_path, netuid)
    candles = _covering_hourly(30)
    _write_cache(live_cache, {netuid: _row("geckoterminal", candles, unit="tao")})
    fallbacks: list[str] = []
    monkeypatch.setattr(pf, "_fetch_geckoterminal_ohlcv", _raise_429(retry_hdr))
    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", lambda *_a, **_k: fallbacks.append("tmc") or _covering_hourly(7))
    monkeypatch.setattr(pf, "_fetch_rpc_subnet_candles", lambda *_a, **_k: fallbacks.append("rpc") or _covering_hourly(7))
    before = time.time()
    if via == "fetch":
        pf.fetch_ohlcv(netuid, cache_path=str(live_cache), pairs_path=pairs, use_cache=True)
    else:
        assert _pcr_run(live_cache, pairs, [netuid])["updated"] == 0
    row = _read_row(live_cache, netuid)
    assert fallbacks == []
    _assert_gecko_preserved(row, candles)
    assert row.get("last_error")
    assert row["source_retry_after"]["geckoterminal"] >= before + int(retry_hdr) - 10


def test_refresher_gecko_502_sets_retry_after_and_skips_next(tmp_path, monkeypatch, live_cache):
    netuid = "111"
    pairs = _write_pairs(tmp_path / "price_pairs.json", netuid)
    candles = _covering_hourly(30)
    _write_cache(live_cache, {netuid: _row("geckoterminal", candles, unit="tao")})
    gecko_calls: list[str] = []

    def gecko_502(*_a, **_k):
        gecko_calls.append("gecko")
        _raise_http_502()

    monkeypatch.setattr(pf, "_fetch_geckoterminal_ohlcv", gecko_502)
    _deny_tmc_rpc(monkeypatch)
    assert _pcr_run(live_cache, pairs, [netuid])["updated"] == 0
    row = _read_row(live_cache, netuid)
    _assert_gecko_preserved(row, candles)
    assert row.get("last_attempt_at")
    assert isinstance(row.get("retry_after"), (int, float)) and row["retry_after"] > time.time()
    assert _pcr_run(live_cache, pairs, [netuid])["skipped_retry"] == 1
    assert gecko_calls == ["gecko"]


def test_concurrent_non_gecko_cannot_overwrite_usable_gecko(tmp_path):
    netuid, now = "108", time.time()
    cache = tmp_path / "price_cache.json"
    gecko_candles, tmc_candles = _covering_hourly(30), _covering_hourly(7)
    _write_cache(cache, {netuid: _row("geckoterminal", gecko_candles, cached_at=now, unit="tao")})
    incoming = _row(
        "taomarketcap_derived",
        tmc_candles,
        cached_at=now + 10,
        source_retry_after={"geckoterminal": now + 3600},
        error="tmc fallback",
    )
    row = _merge_update(
        cache, netuid, incoming, candles=tmc_candles, source="taomarketcap_derived", error="tmc fallback", now=now + 10
    )
    _assert_gecko_preserved(row, gecko_candles)
    assert row.get("last_error") and row.get("last_attempt_at")
    assert row["source_retry_after"]["geckoterminal"] >= now + 3590
    assert not (isinstance(row.get("retry_after"), (int, float)) and row["retry_after"] > now)


@pytest.mark.parametrize(("netuid", "seed_untagged"), [("109", False), ("110", True)])
def test_unusable_row_gecko_429_still_fills_from_fallback(
    tmp_path, monkeypatch, live_cache, netuid, seed_untagged
):
    pairs = _gecko_tmc_pairs(tmp_path, netuid)
    _write_cache(live_cache, {netuid: _row("geckoterminal", _covering_hourly(30))} if seed_untagged else {})
    tmc_calls: list[str] = []
    monkeypatch.setattr(pf, "_fetch_geckoterminal_ohlcv", _raise_429("60"))
    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", lambda *_a, **_k: tmc_calls.append("tmc") or _covering_hourly(7))
    monkeypatch.setattr(pf, "_fetch_rpc_subnet_candles", lambda *_a, **_k: [])
    pf.fetch_ohlcv(netuid, cache_path=str(live_cache), pairs_path=pairs, use_cache=True)
    row = _read_row(live_cache, netuid)
    assert tmc_calls == ["tmc"]
    assert row["source"] == "taomarketcap_derived" and len(row["candles"]) == 7 * 24


@pytest.mark.parametrize("n_candles", [2, 29])
def test_sparse_native_gecko_502_falls_back_to_tmc(tmp_path, monkeypatch, live_cache, n_candles):
    netuid = str(120 + n_candles)
    pairs = _gecko_tmc_pairs(tmp_path, netuid)
    _write_cache(live_cache, {netuid: _row("geckoterminal", _hourly_candles(n_candles), unit="tao")})
    tmc_calls: list[str] = []

    def tmc(*_a, **_k):
        tmc_calls.append("tmc")
        return _hourly_candles(168)

    monkeypatch.setattr(pf, "_fetch_geckoterminal_ohlcv", _raise_http_502)
    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", tmc)
    monkeypatch.setattr(pf, "_fetch_rpc_subnet_candles", lambda *_a, **_k: [])
    got = pf.fetch_ohlcv(netuid, cache_path=str(live_cache), pairs_path=pairs, use_cache=True)
    assert len(got) == 168
    row = _read_row(live_cache, netuid)
    assert tmc_calls == ["tmc"]
    assert row["source"] == "taomarketcap_derived"
    assert len(row["candles"]) == 168


def test_native_gecko_30_candles_502_keeps_row(tmp_path, monkeypatch, live_cache):
    netuid = "150"
    pairs = _gecko_tmc_pairs(tmp_path, netuid)
    candles = _hourly_candles(30)
    _write_cache(live_cache, {netuid: _row("geckoterminal", candles, unit="tao")})
    tmc_calls: list[str] = []
    monkeypatch.setattr(pf, "_fetch_geckoterminal_ohlcv", _raise_http_502)
    monkeypatch.setattr(
        pf, "_fetch_tmc_subnet_candles", lambda *_a, **_k: tmc_calls.append("tmc") or _hourly_candles(168)
    )
    monkeypatch.setattr(pf, "_fetch_rpc_subnet_candles", lambda *_a, **_k: [])
    pf.fetch_ohlcv(netuid, cache_path=str(live_cache), pairs_path=pairs, use_cache=True)
    row = _read_row(live_cache, netuid)
    assert tmc_calls == []
    _assert_gecko_preserved(row, candles)
