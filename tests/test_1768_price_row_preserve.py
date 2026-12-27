"""Issue #1768 — refetch must not shorten history or replace usable gecko rows."""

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
from tests.test_1765_pr1_price_cache import _merge_update, _pcr_run, _write_pairs
from tests.test_price_fetcher_concurrency import (
    _gecko_tmc_pairs,
    _hourly_candles,
    _raise_429,
    _read_row,
    _tmc_only_pairs,
    _write_cache,
)


def _hour_floor(when: datetime | None = None) -> datetime:
    now = when or datetime.now(timezone.utc)
    return now.replace(minute=0, second=0, microsecond=0)


def _covering_hourly(days: int, *, end: datetime | None = None) -> list[dict]:
    end = _hour_floor(end)
    start = end - timedelta(hours=days * 24 - 1)
    return _hourly_candles(days * 24, start=start)


def _gecko_row(candles: list, *, extra: dict | None = None) -> dict:
    row = {
        "source": "geckoterminal",
        "unit": "tao",
        "cached_at": time.time() - 9999,
        "fetched_at": pf._now_iso(),
        "candles": candles,
    }
    if extra:
        row.update(extra)
    return row


def _derived_row(candles: list, source: str = "taomarketcap_derived") -> dict:
    return {
        "source": source,
        "cached_at": time.time() - 9999,
        "fetched_at": pf._now_iso(),
        "candles": candles,
    }


def _grade(cache, netuid: str, days_ago: int):
    resolve_at = _hour_floor() - timedelta(days=days_ago)
    return pr.price_at_resolve_at(
        netuid, resolve_at, cache=json.loads(cache.read_text(encoding="utf-8"))
    )


def _assert_20d_gradeable(cache, netuid: str) -> None:
    status, price, _meta = _grade(cache, netuid, 20)
    assert status == "ok" and price > 0, (status, price, _meta)


def test_hist_hydrate_8d_keeps_20d_gradeable_gecko_short_stub(tmp_path, monkeypatch):
    pr._hydrate_hist_memo.clear()
    netuid = "101"
    cache = tmp_path / "price_cache.json"
    pairs = tmp_path / "price_pairs.json"
    _write_pairs(pairs, netuid)
    _write_cache(cache, {netuid: _gecko_row(_covering_hourly(30))})
    _assert_20d_gradeable(cache, netuid)

    def short_gecko(*_a, days=7, **_k):
        return _covering_hourly(3)

    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "PRICE_PAIRS_PATH", str(pairs))
    monkeypatch.setattr(pf, "_fetch_geckoterminal_ohlcv", short_gecko)
    monkeypatch.setattr(
        pf,
        "_fetch_tmc_subnet_candles",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("tmc")),
    )
    resolve_at = _hour_floor() - timedelta(days=8)
    assert pr.hydrate_candles_for_netuid_historical(
        netuid, resolve_at, cache_path=str(cache)
    ) is True
    _assert_20d_gradeable(cache, netuid)
    row = _read_row(cache, netuid)
    assert row["source"] == "geckoterminal" and row.get("unit") == "tao"


def _hist_hydrate_derived(tmp_path, monkeypatch, netuid: str, source: str, candles: list):
    pr._hydrate_hist_memo.clear()
    cache = tmp_path / "price_cache.json"
    pairs = _tmc_only_pairs(tmp_path, netuid)
    _write_cache(cache, {netuid: _derived_row(candles, source=source)})
    _assert_20d_gradeable(cache, netuid)
    days_seen: list[int] = []

    def honor_days(nid, days=7, **_k):
        days_seen.append(int(days))
        return _covering_hourly(int(days))

    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "PRICE_PAIRS_PATH", pairs)
    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", honor_days)
    monkeypatch.setattr(
        pf,
        "_fetch_rpc_subnet_candles",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("rpc")),
    )
    resolve_at = _hour_floor() - timedelta(days=8)
    assert pr.hydrate_candles_for_netuid_historical(
        netuid, resolve_at, cache_path=str(cache)
    ) is True
    _assert_20d_gradeable(cache, netuid)
    assert days_seen and max(days_seen) >= 20
    return _read_row(cache, netuid)


def test_hist_hydrate_8d_keeps_20d_gradeable_derived(tmp_path, monkeypatch):
    row = _hist_hydrate_derived(
        tmp_path, monkeypatch, "102", "taomarketcap_derived", _covering_hourly(30)
    )
    assert row["source"] == "taomarketcap_derived"


def test_hist_hydrate_8d_keeps_20d_gradeable_legacy_taomarketcap(tmp_path, monkeypatch):
    row = _hist_hydrate_derived(
        tmp_path, monkeypatch, "103", "taomarketcap", _covering_hourly(30)
    )
    assert row["source"] in ("taomarketcap", "taomarketcap_derived")
    _assert_20d_gradeable(tmp_path / "price_cache.json", "103")


def test_hist_hydrate_8d_keeps_20d_gradeable_sparse_derived(tmp_path, monkeypatch):
    end = _hour_floor()
    sparse = [
        {
            "timestamp": (end - timedelta(days=25)).isoformat(),
            "open": 1.0,
            "high": 1.0,
            "low": 1.0,
            "close": 1.0,
            "volume": 1.0,
        },
        {
            "timestamp": (end - timedelta(days=20)).isoformat(),
            "open": 1.1,
            "high": 1.1,
            "low": 1.1,
            "close": 1.1,
            "volume": 1.0,
        },
        {
            "timestamp": end.isoformat(),
            "open": 1.2,
            "high": 1.2,
            "low": 1.2,
            "close": 1.2,
            "volume": 1.0,
        },
    ]
    _hist_hydrate_derived(tmp_path, monkeypatch, "104", "taomarketcap_derived", sparse)


def test_pump_lead_hydrate_keeps_30d_gecko(tmp_path, monkeypatch):
    netuid = "105"
    cache = tmp_path / "price_cache.json"
    pairs = tmp_path / "price_pairs.json"
    _write_pairs(pairs, netuid)
    long_row = _gecko_row(_covering_hourly(30))
    _write_cache(cache, {netuid: long_row})
    oldest = long_row["candles"][0]["timestamp"]

    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "PRICE_PAIRS_PATH", str(pairs))
    monkeypatch.setattr(pf, "_fetch_geckoterminal_ohlcv", lambda *_a, **_k: _covering_hourly(7))
    monkeypatch.setattr(
        pf,
        "_fetch_tmc_subnet_candles",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("tmc")),
    )
    resolve_at = _hour_floor() - timedelta(days=40)
    out = hydrate_candles_for_resolve(netuid, resolve_at, cache_path=str(cache))
    assert out["hydrated"] is True, out
    row = _read_row(cache, netuid)
    assert row["source"] == "geckoterminal" and row.get("unit") == "tao"
    assert any(c["timestamp"] == oldest for c in row["candles"])
    _assert_20d_gradeable(cache, netuid)


def test_gecko_429_does_not_fallback_or_replace_usable_row(tmp_path, monkeypatch):
    netuid = "106"
    cache = tmp_path / "price_cache.json"
    pairs = _gecko_tmc_pairs(tmp_path, netuid)
    candles = _covering_hourly(30)
    _write_cache(cache, {netuid: _gecko_row(candles)})
    tmc_calls: list[str] = []
    rpc_calls: list[str] = []

    def tmc(*_a, **_k):
        tmc_calls.append("tmc")
        return _covering_hourly(7)

    def rpc(*_a, **_k):
        rpc_calls.append("rpc")
        return _covering_hourly(7)

    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "_fetch_geckoterminal_ohlcv", _raise_429("3600"))
    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", tmc)
    monkeypatch.setattr(pf, "_fetch_rpc_subnet_candles", rpc)
    before = time.time()
    pf.fetch_ohlcv(netuid, cache_path=str(cache), pairs_path=pairs, use_cache=True)
    row = _read_row(cache, netuid)
    assert tmc_calls == [] and rpc_calls == []
    assert row["source"] == "geckoterminal" and row.get("unit") == "tao"
    assert len(row["candles"]) == len(candles)
    assert row["candles"][0]["timestamp"] == candles[0]["timestamp"]
    assert row.get("last_error")
    assert row["source_retry_after"]["geckoterminal"] >= before + 3590


def test_refresher_gecko_429_updated_zero(tmp_path, monkeypatch):
    netuid = "107"
    cache = tmp_path / "price_cache.json"
    pairs = tmp_path / "price_pairs.json"
    _write_pairs(pairs, netuid)
    candles = _covering_hourly(30)
    _write_cache(cache, {netuid: _gecko_row(candles)})
    tmc_calls: list[str] = []
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "_fetch_geckoterminal_ohlcv", _raise_429("120"))
    monkeypatch.setattr(
        pf, "_fetch_tmc_subnet_candles", lambda *_a, **_k: tmc_calls.append("tmc") or _covering_hourly(7)
    )
    monkeypatch.setattr(
        pf,
        "_fetch_rpc_subnet_candles",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("rpc")),
    )
    stats = _pcr_run(cache, str(pairs), [netuid])
    assert stats["updated"] == 0
    assert tmc_calls == []
    row = _read_row(cache, netuid)
    assert row["source"] == "geckoterminal" and len(row["candles"]) == len(candles)
    assert row.get("last_error")
    assert "geckoterminal" in (row.get("source_retry_after") or {})


def test_refresher_gecko_502_sets_retry_after_and_skips_next(tmp_path, monkeypatch):
    netuid = "111"
    cache = tmp_path / "price_cache.json"
    pairs = tmp_path / "price_pairs.json"
    _write_pairs(pairs, netuid)
    candles = _covering_hourly(30)
    _write_cache(cache, {netuid: _gecko_row(candles)})
    gecko_calls: list[str] = []

    def gecko_502(*_a, **_k):
        gecko_calls.append("gecko")
        raise RuntimeError("502 Bad Gateway")

    monkeypatch.setattr(pcr.time, "sleep", lambda *_a, **_k: None)
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "_fetch_geckoterminal_ohlcv", gecko_502)
    monkeypatch.setattr(
        pf,
        "_fetch_tmc_subnet_candles",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("tmc")),
    )
    monkeypatch.setattr(
        pf,
        "_fetch_rpc_subnet_candles",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("rpc")),
    )
    first = _pcr_run(cache, str(pairs), [netuid])
    assert first["updated"] == 0
    row = _read_row(cache, netuid)
    assert row["source"] == "geckoterminal" and row.get("unit") == "tao"
    assert len(row["candles"]) == len(candles)
    assert row["candles"][0]["timestamp"] == candles[0]["timestamp"]
    assert row.get("last_attempt_at")
    assert isinstance(row.get("retry_after"), (int, float)) and row["retry_after"] > time.time()
    second = _pcr_run(cache, str(pairs), [netuid])
    assert second["skipped_retry"] == 1
    assert gecko_calls == ["gecko"]


def test_concurrent_non_gecko_cannot_overwrite_usable_gecko(tmp_path):
    netuid = "108"
    cache = tmp_path / "price_cache.json"
    gecko_candles = _covering_hourly(30)
    now = time.time()
    _write_cache(
        cache,
        {
            netuid: {
                "source": "geckoterminal",
                "unit": "tao",
                "cached_at": now,
                "fetched_at": pf._now_iso(),
                "candles": gecko_candles,
            }
        },
    )
    tmc_candles = _covering_hourly(7)
    incoming = {
        "source": "taomarketcap_derived",
        "cached_at": now + 10,
        "fetched_at": pf._now_iso(),
        "candles": tmc_candles,
        "source_retry_after": {"geckoterminal": now + 3600},
        "error": "tmc fallback",
    }
    row = _merge_update(
        cache,
        netuid,
        incoming,
        candles=tmc_candles,
        source="taomarketcap_derived",
        error="tmc fallback",
        now=now + 10,
    )
    assert row["source"] == "geckoterminal" and row.get("unit") == "tao"
    assert len(row["candles"]) == len(gecko_candles)
    assert row["candles"][0]["timestamp"] == gecko_candles[0]["timestamp"]
    assert row.get("last_error")
    assert row.get("last_attempt_at")
    assert row["source_retry_after"]["geckoterminal"] >= now + 3590
    assert not (
        isinstance(row.get("retry_after"), (int, float)) and row["retry_after"] > now
    )


def _raise_http_502(*_a, **_k):
    resp = requests.Response()
    resp.status_code = 502
    raise requests.HTTPError("502 Bad Gateway", response=resp)


@pytest.mark.parametrize("n_candles", [2, 29])
def test_sparse_native_gecko_502_falls_back_to_tmc(tmp_path, monkeypatch, n_candles):
    netuid = str(120 + n_candles)
    cache = tmp_path / "price_cache.json"
    pairs = _gecko_tmc_pairs(tmp_path, netuid)
    _write_cache(cache, {netuid: _gecko_row(_hourly_candles(n_candles))})
    tmc_calls: list[str] = []

    def tmc(*_a, **_k):
        tmc_calls.append("tmc")
        return _hourly_candles(168)

    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "_fetch_geckoterminal_ohlcv", _raise_http_502)
    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", tmc)
    monkeypatch.setattr(pf, "_fetch_rpc_subnet_candles", lambda *_a, **_k: [])
    got = pf.fetch_ohlcv(netuid, cache_path=str(cache), pairs_path=pairs, use_cache=True)
    assert len(got) == 168
    row = _read_row(cache, netuid)
    assert tmc_calls == ["tmc"]
    assert row["source"] == "taomarketcap_derived"
    assert len(row["candles"]) == 168


def test_native_gecko_30_candles_502_keeps_row(tmp_path, monkeypatch):
    netuid = "150"
    cache = tmp_path / "price_cache.json"
    pairs = _gecko_tmc_pairs(tmp_path, netuid)
    candles = _hourly_candles(30)
    _write_cache(cache, {netuid: _gecko_row(candles)})
    tmc_calls: list[str] = []

    def tmc(*_a, **_k):
        tmc_calls.append("tmc")
        return _hourly_candles(168)

    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "_fetch_geckoterminal_ohlcv", _raise_http_502)
    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", tmc)
    monkeypatch.setattr(pf, "_fetch_rpc_subnet_candles", lambda *_a, **_k: [])
    pf.fetch_ohlcv(netuid, cache_path=str(cache), pairs_path=pairs, use_cache=True)
    row = _read_row(cache, netuid)
    assert tmc_calls == []
    assert row["source"] == "geckoterminal" and row.get("unit") == "tao"
    assert len(row["candles"]) == 30
    assert row["candles"][0]["timestamp"] == candles[0]["timestamp"]


def test_empty_row_gecko_429_still_fills_from_fallback(tmp_path, monkeypatch):
    netuid = "109"
    cache = tmp_path / "price_cache.json"
    pairs = _gecko_tmc_pairs(tmp_path, netuid)
    _write_cache(cache, {})
    tmc_calls: list[str] = []
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "_fetch_geckoterminal_ohlcv", _raise_429("60"))
    monkeypatch.setattr(
        pf,
        "_fetch_tmc_subnet_candles",
        lambda *_a, **_k: tmc_calls.append("tmc") or _covering_hourly(7),
    )
    monkeypatch.setattr(pf, "_fetch_rpc_subnet_candles", lambda *_a, **_k: [])
    pf.fetch_ohlcv(netuid, cache_path=str(cache), pairs_path=pairs, use_cache=True)
    row = _read_row(cache, netuid)
    assert tmc_calls == ["tmc"]
    assert row["source"] == "taomarketcap_derived"
    assert len(row["candles"]) == 7 * 24


def test_untagged_gecko_row_still_fills_from_fallback(tmp_path, monkeypatch):
    netuid = "110"
    cache = tmp_path / "price_cache.json"
    pairs = _gecko_tmc_pairs(tmp_path, netuid)
    untagged = {
        "source": "geckoterminal",
        "cached_at": time.time() - 9999,
        "fetched_at": pf._now_iso(),
        "candles": _covering_hourly(30),
    }
    _write_cache(cache, {netuid: untagged})
    tmc_calls: list[str] = []
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "_fetch_geckoterminal_ohlcv", _raise_429("60"))
    monkeypatch.setattr(
        pf,
        "_fetch_tmc_subnet_candles",
        lambda *_a, **_k: tmc_calls.append("tmc") or _covering_hourly(7),
    )
    monkeypatch.setattr(pf, "_fetch_rpc_subnet_candles", lambda *_a, **_k: [])
    pf.fetch_ohlcv(netuid, cache_path=str(cache), pairs_path=pairs, use_cache=True)
    row = _read_row(cache, netuid)
    assert tmc_calls == ["tmc"]
    assert row["source"] == "taomarketcap_derived"
    assert len(row["candles"]) == 7 * 24
