"""Issue #1765 PR1 — price cache preserve-on-failure, gecko sort, worker refresher (red-first)."""

from __future__ import annotations

import json
import threading
import time

import requests
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import internal.indicators.price_fetcher as pf
from internal.council import price_reference as pr
from internal.indicators import price_cache_refresher as pcr
from internal.indicators.price_fetcher import _fetch_geckoterminal_ohlcv
from tests.test_price_fetcher_concurrency import (
    _forbid_network_fallback,
    _gecko_tmc_pairs,
    _hourly_candles,
    _raise_429,
    _read_row,
    _tmc_only_pairs,
    _write_cache,
)

def _write_pairs(path, netuid: str = "7", *, minimal: bool = False) -> str:
    gt = {"network": "bittensor", "pool": "0-1"}
    if not minimal:
        gt.update(base_is_alpha=True, price_token="base")
    path.write_text(json.dumps({str(netuid): {"geckoterminal": gt}}), encoding="utf-8")
    return str(path)


def _pcr_run(cache_path, pairs: str, netuids, *, batch_size: int = 1):
    return pcr.run_refresh_cycle(
        cache_path=str(cache_path), pairs_path=pairs, netuids=netuids, batch_size=batch_size
    )


def _deny_tmc_rpc(monkeypatch):
    monkeypatch.setattr(
        pf, "_fetch_tmc_subnet_candles", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("tmc"))
    )
    monkeypatch.setattr(
        pf, "_fetch_rpc_subnet_candles", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("rpc"))
    )


def _merge_update(cache, key: str, stale: dict, **kw) -> dict:
    def _merge(data):
        return pf._apply_price_cache_update(data, key, stale, **kw)

    pf.update_price_cache(str(cache), _merge)
    return _read_row(cache, key)

def _stub_all_sources_fail(monkeypatch):
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)

    def _boom(*_a, **_k):
        raise RuntimeError("all sources down")

    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", _boom)
    monkeypatch.setattr(pf, "_fetch_rpc_subnet_candles", _boom)
    monkeypatch.setattr(pf, "_fetch_geckoterminal_ohlcv", _boom)

def test_fetch_ohlcv_preserves_good_taomarketcap_on_source_failure(tmp_path, monkeypatch):
    cache = tmp_path / "price_cache.json"
    pairs = _tmc_only_pairs(tmp_path, "42")
    cached_at, fetched_at = 1_700_000_000.0, "2026-01-01T12:00:00+00:00"
    before_ts = _hourly_candles(35)[0]["timestamp"]
    _write_cache(cache, {"42": {"source": "taomarketcap", "cached_at": cached_at, "fetched_at": fetched_at, "candles": _hourly_candles(35)}})
    _stub_all_sources_fail(monkeypatch)
    pf.fetch_ohlcv("42", cache_path=str(cache), pairs_path=pairs, use_cache=True)
    row = _read_row(cache, "42")
    assert row["source"] == "taomarketcap" and len(row["candles"]) == 35
    assert row["candles"][0]["timestamp"] == before_ts and row["cached_at"] == cached_at
    assert row["fetched_at"] == fetched_at and (row.get("last_error") or row.get("last_attempt_at"))

@pytest.mark.parametrize(
    "netuid,pairs_fn,source",
    [
        ("9", lambda t: _tmc_only_pairs(t, "9"), "synthetic"),
        ("11", lambda t: _write_pairs(t / "price_pairs.json", "11", minimal=True), "geckoterminal"),
    ],
)
def test_fetch_ohlcv_does_not_preserve_on_source_failure(
    tmp_path, monkeypatch, netuid, pairs_fn, source
):
    cache = tmp_path / "price_cache.json"
    pairs = pairs_fn(tmp_path)
    _write_cache(
        cache,
        {
            netuid: {
                "source": source,
                "cached_at": time.time(),
                "fetched_at": pf._now_iso(),
                "candles": _hourly_candles(35),
            }
        },
    )
    _stub_all_sources_fail(monkeypatch)
    pf.fetch_ohlcv(netuid, cache_path=str(cache), pairs_path=pairs, use_cache=True)
    row = _read_row(cache, netuid)
    assert row["source"] == "unavailable" and row["candles"] == []

def test_fetch_ohlcv_cached_at_none_treated_as_expired_not_infinite_serve(tmp_path, monkeypatch):
    cache = tmp_path / "price_cache.json"
    pairs = _tmc_only_pairs(tmp_path, "3")
    _write_cache(cache, {"3": {"source": "taomarketcap", "cached_at": None, "fetched_at": "2026-01-01T00:00:00+00:00", "candles": _hourly_candles(35)}})
    calls: list[str] = []
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", lambda netuid, days=7: (calls.append(str(netuid)) or _hourly_candles(35, start=datetime(2026, 6, 1, tzinfo=timezone.utc))))
    _forbid_network_fallback(monkeypatch)
    candles = pf.fetch_ohlcv("3", cache_path=str(cache), pairs_path=pairs, use_cache=True)
    assert calls == ["3"] and candles[0]["timestamp"].startswith("2026-06-01")
    assert _read_row(cache, "3")["cached_at"] is not None

def test_fetch_geckoterminal_ohlcv_sorts_newest_first_payload_ascending(monkeypatch):
    older_ts = 1704067200
    newer_ts = 1704153600

    class FakeResp:
        def raise_for_status(self):
            pass

        def json(self):
            return {
                "data": {
                    "attributes": {
                        "ohlcv_list": [
                            [newer_ts, 2.0, 2.0, 2.0, 2.0, 10.0],
                            [older_ts, 1.0, 1.0, 1.0, 1.0, 10.0],
                        ]
                    }
                }
            }

    monkeypatch.setattr(requests, "get", lambda *a, **k: FakeResp())
    candles = _fetch_geckoterminal_ohlcv("bittensor", "0-5", days=1)
    stamps = [c["timestamp"] for c in candles]
    assert stamps == sorted(stamps)
    assert candles[0]["close"] == 1.0
    assert candles[-1]["close"] == 2.0

def test_refresher_writes_geckoterminal_with_unit_tao(tmp_path, monkeypatch):
    cache_path = tmp_path / "price_cache.json"
    pairs_path = tmp_path / "price_pairs.json"
    _write_pairs(pairs_path, "5")
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "_fetch_geckoterminal_ohlcv", lambda *_a, **_k: _hourly_candles(35))
    _deny_tmc_rpc(monkeypatch)
    _pcr_run(cache_path, str(pairs_path), ["5"])
    row = _read_row(cache_path, "5")
    assert row["source"] == "geckoterminal" and row["unit"] == "tao"
    assert pf.gecko_cache_entry_usable(row) and len(row["candles"]) >= 30

def test_refresher_skips_netuid_while_retry_after_in_future(tmp_path, monkeypatch):
    cache_path = tmp_path / "price_cache.json"
    pairs = _tmc_only_pairs(tmp_path, "7")
    _write_cache(
        cache_path,
        {
            "7": {
                "source": "taomarketcap",
                "cached_at": time.time() - 9999,
                "fetched_at": pf._now_iso(),
                "candles": _hourly_candles(35),
                "retry_after": time.time() + 3600,
            }
        },
    )
    calls: list[str] = []
    monkeypatch.setattr(pcr, "_refresh_netuid_entry", lambda netuid, **_k: (calls.append(netuid) or _hourly_candles(35)))
    stats = _pcr_run(cache_path, pairs, ["7"])
    assert calls == [] and stats["skipped_retry"] >= 1

def test_refresher_records_last_error_on_fetch_failure(tmp_path, monkeypatch):
    cache_path = tmp_path / "price_cache.json"
    pairs = _tmc_only_pairs(tmp_path, "12")
    cached_at, fetched_at = 1_700_100_000.0, "2026-02-01T00:00:00+00:00"
    _write_cache(
        cache_path,
        {"12": {"source": "taomarketcap", "cached_at": cached_at, "fetched_at": fetched_at, "candles": _hourly_candles(35)}},
    )
    _stub_all_sources_fail(monkeypatch)
    _pcr_run(cache_path, pairs, ["12"])
    row = _read_row(cache_path, "12")
    assert row["source"] == "taomarketcap" and row["cached_at"] == cached_at
    assert row.get("last_error") and row.get("retry_after", 0) > time.time()

def test_refresher_gecko_429_sets_retry_after_from_header(tmp_path, monkeypatch):
    cache_path = tmp_path / "price_cache.json"
    pairs_path = tmp_path / "price_pairs.json"
    _write_pairs(pairs_path, "8")
    _write_cache(
        cache_path,
        {
            "8": {
                "source": "geckoterminal",
                "unit": "tao",
                "cached_at": time.time() - 9999,
                "fetched_at": pf._now_iso(),
                "candles": _hourly_candles(35),
            }
        },
    )
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "_fetch_geckoterminal_ohlcv", _raise_429("120"))
    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("tmc")))
    monkeypatch.setattr(pf, "_fetch_rpc_subnet_candles", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("rpc")))
    before = time.time()
    _pcr_run(cache_path, str(pairs_path), ["8"])
    row = _read_row(cache_path, "8")
    assert row.get("last_error")
    gt_deadline = row["source_retry_after"]["geckoterminal"]
    assert before + 115 <= gt_deadline <= before + 125

def test_refresher_does_not_bump_timestamps_on_ttl_cache_hit(tmp_path, monkeypatch):
    cache_path = tmp_path / "price_cache.json"
    pairs = _tmc_only_pairs(tmp_path, "4")
    cached_at, fetched_at = time.time(), "2026-03-01T08:00:00+00:00"
    _write_cache(
        cache_path,
        {"4": {"source": "taomarketcap_derived", "cached_at": cached_at, "fetched_at": fetched_at, "candles": _hourly_candles(35)}},
    )
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("no live")))
    _pcr_run(cache_path, pairs, ["4"])
    row = _read_row(cache_path, "4")
    assert row["cached_at"] == cached_at and row["fetched_at"] == fetched_at

def test_fetch_ohlcv_honors_retry_after_without_live_fetch(tmp_path, monkeypatch):
    cache = tmp_path / "price_cache.json"
    pairs = _tmc_only_pairs(tmp_path, "15")
    _write_cache(
        cache,
        {
            "15": {
                "source": "taomarketcap_derived",
                "cached_at": time.time() - 9999,
                "fetched_at": "2026-01-01T00:00:00+00:00",
                "candles": _hourly_candles(35),
                "retry_after": time.time() + 3600,
            }
        },
    )
    calls: list[str] = []
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", lambda *_a, **_k: (calls.append("tmc") or (_ for _ in ()).throw(RuntimeError())))
    _forbid_network_fallback(monkeypatch)
    assert len(pf.fetch_ohlcv("15", cache_path=str(cache), pairs_path=pairs, use_cache=True)) == 35
    assert calls == [] and _read_row(cache, "15")["retry_after"] > time.time() + 3500

def test_fetch_ohlcv_429_on_empty_cache_persists_retry_after(tmp_path, monkeypatch):
    cache, pairs = tmp_path / "price_cache.json", _tmc_only_pairs(tmp_path, "16")
    _write_cache(cache, {})
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", _raise_429("600"))
    monkeypatch.setattr(pf, "_fetch_rpc_subnet_candles", _raise_429("600"))
    before = time.time()
    pf.fetch_ohlcv("16", cache_path=str(cache), pairs_path=pairs, use_cache=True)
    row = _read_row(cache, "16")
    assert row["source"] == "unavailable" and row["candles"] == []
    assert row["retry_after"] <= before + pf.FAILURE_BACKOFF_CAP_SECONDS + 5
    assert row["source_retry_after"]["taomarketcap"] >= before + 590

def test_parse_retry_after_rejects_inf_and_caps_seconds():
    assert pf._parse_retry_after_header("inf") is None
    assert pf._parse_retry_after_header("8640000") == pf.RETRY_AFTER_MAX_SECONDS

@pytest.mark.parametrize("is_unavailable", [True, False])
def test_stale_unavailable_preserve_does_not_clobber_newer_row(tmp_path, is_unavailable):
    cache = tmp_path / "price_cache.json"
    _write_cache(
        cache,
        {
            "3": {
                "source": "geckoterminal",
                "unit": "tao",
                "cached_at": 1010.0,
                "fetched_at": pf._now_iso(),
                "candles": _hourly_candles(35),
                "last_error": "healthy",
                "retry_after": 0.0,
            }
        },
    )
    source = "unavailable" if is_unavailable else "taomarketcap_derived"
    candles = [] if is_unavailable else _hourly_candles(35)
    stale = {
        "source": source,
        "cached_at": 1000.0,
        "fetched_at": "2026-01-01T00:00:00+00:00",
        "candles": candles,
        "source_retry_after": {"geckoterminal": 5000.0},
    }
    row = _merge_update(
        cache, "3", stale, candles=candles, source=source, error="old timeout", now=1015.0
    )
    assert row["cached_at"] == 1010.0 and row["source"] == "geckoterminal"
    assert row["last_error"] == "healthy" and row["source_retry_after"]["geckoterminal"] == 5000.0

def test_gecko_429_does_not_row_block_other_sources(tmp_path, monkeypatch):
    cache = tmp_path / "price_cache.json"
    pairs = _gecko_tmc_pairs(tmp_path, "23")
    _write_cache(cache, {})
    tmc_calls: list[str] = []
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "_fetch_geckoterminal_ohlcv", _raise_429("3600"))
    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", lambda *_a, **_k: (tmc_calls.append("tmc") or (_ for _ in ()).throw(RuntimeError("tmc down"))))
    monkeypatch.setattr(pf, "_fetch_rpc_subnet_candles", lambda *_a, **_k: [])
    before = time.time()
    pf.fetch_ohlcv("23", cache_path=str(cache), pairs_path=pairs, use_cache=True)
    row = _read_row(cache, "23")
    assert tmc_calls == ["tmc"] and row["source"] == "unavailable"
    assert row["source_retry_after"]["geckoterminal"] >= before + 3590
    assert row["retry_after"] <= before + pf.FAILURE_BACKOFF_CAP_SECONDS + 5

@pytest.mark.parametrize("cooling", ["row_retry_after", "all_sources_cooling"])
@pytest.mark.parametrize(
    "hydrate_fn,memo_attr,netuid",
    [
        ("live", "_hydrate_memo", 5),
        ("hist", "_hydrate_hist_memo", 6),
    ],
)
def test_hydrate_false_while_cooling_down(
    tmp_path, monkeypatch, hydrate_fn, memo_attr, netuid, cooling
):
    getattr(pr, memo_attr).clear()
    cache = tmp_path / "price_cache.json"
    pairs = _tmc_only_pairs(tmp_path, str(netuid))
    until = time.time() + 3600
    backoff = (
        {"retry_after": until}
        if cooling == "row_retry_after"
        else {"source_retry_after": {"taomarketcap": until, "blockmachine": until}}
    )
    _write_cache(
        cache,
        {
            str(netuid): {
                "source": "taomarketcap_derived",
                "cached_at": time.time() - 9999,
                "fetched_at": pf._now_iso(),
                "candles": _hourly_candles(35),
                **backoff,
            }
        },
    )
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "PRICE_PAIRS_PATH", pairs)
    _deny_tmc_rpc(monkeypatch)
    if hydrate_fn == "live":
        ok = pr.hydrate_candles_for_netuid(netuid, cache_path=str(cache))
    else:
        resolve_at = datetime.now(timezone.utc) - timedelta(hours=30)
        ok = pr.hydrate_candles_for_netuid_historical(
            netuid, resolve_at, cache_path=str(cache)
        )
    assert ok is False
    assert getattr(pr, memo_attr).get(str(netuid)) is None


def test_hydrate_true_when_one_source_not_cooling(tmp_path, monkeypatch):
    pr._hydrate_memo.clear()
    cache = tmp_path / "price_cache.json"
    pairs_path = _tmc_only_pairs(tmp_path, "5")
    future = time.time() + 3600
    _write_cache(
        cache,
        {
            "5": {
                "source": "taomarketcap_derived",
                "cached_at": time.time() - 9999,
                "fetched_at": pf._now_iso(),
                "candles": _hourly_candles(35),
                "retry_after": 0.0,
                "source_retry_after": {
                    "taomarketcap": future,
                    "blockmachine": time.time() - 10,
                },
            }
        },
    )
    fetch_calls: list[str] = []

    def fake_fetch(netuid, **_kw):
        fetch_calls.append(str(netuid))
        return pf.OhlcvFetchOutcome(
            candles=_hourly_candles(35),
            cache_key=str(netuid),
            source="taomarketcap_derived",
            dispatched=True,
        )

    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "PRICE_PAIRS_PATH", pairs_path)
    monkeypatch.setattr(pf, "_fetch_ohlcv_and_maybe_write", fake_fetch)
    assert pr.hydrate_candles_for_netuid(5, cache_path=str(cache)) is True
    assert fetch_calls == ["5"]
    assert pr._hydrate_memo.get("5") is not None


def test_refresher_skips_gecko_sleep_when_ttl_fresh(tmp_path, monkeypatch):
    cache_path, pairs_path = tmp_path / "price_cache.json", tmp_path / "price_pairs.json"
    _write_pairs(pairs_path)
    _write_cache(cache_path, {"7": {"source": "geckoterminal", "unit": "tao", "cached_at": time.time(), "fetched_at": pf._now_iso(), "candles": _hourly_candles(35)}})
    sleep_calls: list[float] = []
    monkeypatch.setattr(pcr.time, "sleep", lambda s: sleep_calls.append(s))
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "_fetch_geckoterminal_ohlcv", lambda *_a, **_k: pytest.fail("gecko"))
    _pcr_run(cache_path, str(pairs_path), ["7"])
    assert sleep_calls == []

def test_refresher_updated_counts_only_real_candles(tmp_path, monkeypatch):
    cache_path = tmp_path / "price_cache.json"
    _write_cache(cache_path, {})
    _stub_all_sources_fail(monkeypatch)
    assert _pcr_run(cache_path, _tmc_only_pairs(tmp_path, "9"), ["9"])["updated"] == 0

def test_refresher_retry_after_uses_response_time_not_cycle_start(tmp_path, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    cache_path = tmp_path / "price_cache.json"
    pairs = _tmc_only_pairs(tmp_path, "21")
    _write_cache(cache_path, {})
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)

    def bump_429(*_a, **_k):
        clock[0] += 35.0
        return _raise_429("60")(*_a, **_k)

    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", bump_429)
    monkeypatch.setattr(pf, "_fetch_rpc_subnet_candles", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("rpc down")))
    _pcr_run(cache_path, pairs, ["21"])
    row = _read_row(cache_path, "21")
    assert row["source_retry_after"]["taomarketcap"] == 1035.0 + 60.0

def test_merge_skips_stale_refresher_overwrite(tmp_path):
    older, newer = time.time() - 100, time.time()
    cache = tmp_path / "price_cache.json"
    _write_cache(cache, {"2": {"source": "taomarketcap_derived", "cached_at": newer, "fetched_at": pf._now_iso(), "candles": _hourly_candles(35, start=datetime(2026, 7, 1, tzinfo=timezone.utc))}})
    stale = {"source": "taomarketcap_derived", "cached_at": older, "fetched_at": "2026-01-01T00:00:00+00:00", "candles": _hourly_candles(35)}
    row = _merge_update(cache, "2", stale, candles=stale["candles"], source="taomarketcap_derived", error=None, now=older)
    assert row["cached_at"] == newer and row["candles"][0]["timestamp"].startswith("2026-07-01")


def test_gecko_merge_preserves_older_candle_history_under_cap(tmp_path):
    cache = tmp_path / "price_cache.json"
    long_start = datetime(2025, 1, 1, tzinfo=timezone.utc)
    short_start = datetime(2026, 6, 1, tzinfo=timezone.utc)
    long_candles = _hourly_candles(400, start=long_start)
    short_candles = _hourly_candles(168, start=short_start)
    now = time.time()
    _write_cache(
        cache,
        {
            "5": {
                "source": "geckoterminal",
                "unit": "tao",
                "cached_at": now - 3600,
                "fetched_at": pf._now_iso(),
                "candles": long_candles,
            }
        },
    )
    entry = {
        "source": "geckoterminal",
        "unit": "tao",
        "cached_at": now,
        "fetched_at": pf._now_iso(),
        "candles": short_candles,
    }
    row = _merge_update(
        cache,
        "5",
        entry,
        candles=short_candles,
        source="geckoterminal",
        error=None,
        now=now,
        merge_candles=True,
    )
    assert row["candles"][0]["timestamp"] == long_candles[0]["timestamp"]
    assert len(row["candles"]) == len(long_candles) + len(short_candles)


def test_gecko_merge_caps_at_calibration_hist_max(tmp_path):
    cache = tmp_path / "price_cache.json"
    cap = pf.OHLCV_MERGE_MAX_CANDLES
    long_candles = _hourly_candles(cap + 50, start=datetime(2024, 1, 1, tzinfo=timezone.utc))
    short_candles = _hourly_candles(24, start=datetime(2026, 8, 1, tzinfo=timezone.utc))
    now = time.time()
    _write_cache(
        cache,
        {
            "6": {
                "source": "geckoterminal",
                "unit": "tao",
                "cached_at": now - 100,
                "candles": long_candles,
            }
        },
    )
    entry = {
        "source": "geckoterminal",
        "unit": "tao",
        "cached_at": now,
        "candles": short_candles,
    }
    row = _merge_update(
        cache,
        "6",
        entry,
        candles=short_candles,
        source="geckoterminal",
        error=None,
        now=now,
        merge_candles=True,
    )
    assert len(row["candles"]) == cap


def test_refresher_derived_long_row_requests_extended_days(tmp_path, monkeypatch):
    cache_path = tmp_path / "price_cache.json"
    pairs = _tmc_only_pairs(tmp_path, "31")
    long_candles = _hourly_candles(720, start=datetime(2025, 1, 1, tzinfo=timezone.utc))
    _write_cache(
        cache_path,
        {
            "31": {
                "source": "taomarketcap_derived",
                "cached_at": time.time() - 9999,
                "fetched_at": pf._now_iso(),
                "candles": long_candles,
            }
        },
    )
    days_seen: list[int] = []

    def record_days(netuid, days=7, **_kw):
        days_seen.append(days)
        return _hourly_candles(min(days * 24, 720))

    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", record_days)
    monkeypatch.setattr(pf, "_fetch_rpc_subnet_candles", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("rpc")))
    _pcr_run(cache_path, pairs, ["31"])
    assert days_seen == [pf.CALIBRATION_HIST_MAX_DAYS]


def test_refresher_gecko_merge_via_run_refresh_cycle(tmp_path, monkeypatch):
    cache_path = tmp_path / "price_cache.json"
    pairs_path = tmp_path / "price_pairs.json"
    _write_pairs(pairs_path, "7")
    old = _hourly_candles(50, start=datetime(2025, 5, 1, tzinfo=timezone.utc))
    fresh = _hourly_candles(10, start=datetime(2026, 9, 1, tzinfo=timezone.utc))
    _write_cache(
        cache_path,
        {
            "7": {
                "source": "geckoterminal",
                "unit": "tao",
                "cached_at": time.time() - 9999,
                "fetched_at": pf._now_iso(),
                "candles": old,
            }
        },
    )
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "_fetch_geckoterminal_ohlcv", lambda *_a, **_k: fresh)
    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("tmc")))
    _pcr_run(cache_path, str(pairs_path), ["7"])
    row = _read_row(cache_path, "7")
    assert len(row["candles"]) == len(old) + len(fresh)
    assert row["candles"][0]["timestamp"] == old[0]["timestamp"]


def test_fetch_ohlcv_all_sources_cooling_returns_usable_candles(tmp_path, monkeypatch):
    cache = tmp_path / "price_cache.json"
    pairs = _tmc_only_pairs(tmp_path, "41")
    cool = time.time() + 3600
    _write_cache(
        cache,
        {
            "41": {
                "source": "taomarketcap_derived",
                "cached_at": time.time() - 9999,
                "fetched_at": "2026-01-01T00:00:00+00:00",
                "candles": _hourly_candles(35),
                "retry_after": 0.0,
                "source_retry_after": {"taomarketcap": cool, "blockmachine": cool},
            }
        },
    )
    calls: list[str] = []
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)

    def _boom(label):
        def _inner(*_a, **_k):
            calls.append(label)
            raise RuntimeError(label)

        return _inner

    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", _boom("tmc"))
    monkeypatch.setattr(pf, "_fetch_rpc_subnet_candles", _boom("rpc"))
    got = pf.fetch_ohlcv("41", cache_path=str(cache), pairs_path=pairs, use_cache=True)
    assert len(got) == 35
    assert calls == []


def test_fetch_ohlcv_live_prices_off_stale_usable_row_returns_empty(tmp_path, monkeypatch):
    cache = tmp_path / "price_cache.json"
    pairs = _tmc_only_pairs(tmp_path, "42")
    cool = time.time() + 3600
    _write_cache(
        cache,
        {
            "42": {
                "source": "taomarketcap_derived",
                "cached_at": time.time() - 9999,
                "fetched_at": "2026-01-01T00:00:00+00:00",
                "candles": _hourly_candles(35),
                "retry_after": 0.0,
                "source_retry_after": {"taomarketcap": cool, "blockmachine": cool},
            }
        },
    )
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", False)
    assert pf.fetch_ohlcv("42", cache_path=str(cache), pairs_path=pairs, use_cache=True) == []


def test_refresher_updated_zero_on_batch_write_timeout(tmp_path, monkeypatch):
    cache_path = tmp_path / "price_cache.json"
    pairs = _tmc_only_pairs(tmp_path, "43")
    _write_cache(cache_path, {})
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", lambda *_a, **_k: _hourly_candles(10))

    def _busy(_path, _merge):
        raise TimeoutError("busy")

    monkeypatch.setattr(pf, "update_price_cache", _busy)
    stats = _pcr_run(cache_path, pairs, ["43"])
    assert stats["updated"] == 0


def test_refresher_resets_started_when_schedule_raises(monkeypatch):
    import internal.indicators.price_cache_refresher as pcr_mod

    pcr_mod._started = False
    monkeypatch.setattr(
        "internal.job_scheduler.schedule_interval_seconds",
        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("schedule boom")),
    )
    with pytest.raises(RuntimeError, match="schedule boom"):
        pcr_mod.start_price_cache_refresher(immediate=True)
    assert pcr_mod._started is False


def test_refresher_continues_after_per_netuid_exception(tmp_path, monkeypatch):
    cache_path = tmp_path / "price_cache.json"
    pairs_path = Path(_tmc_only_pairs(tmp_path, "44"))
    pair_map = json.loads(Path(pairs_path).read_text(encoding="utf-8"))
    pair_map["45"] = pair_map["44"]
    pairs_path.write_text(json.dumps(pair_map), encoding="utf-8")
    _write_cache(cache_path, {})
    seen: list[str] = []
    real_refresh = pcr._refresh_netuid_entry

    def _refresh(netuid, **kw):
        if netuid == "44":
            raise RuntimeError("boom1")
        seen.append(netuid)
        return real_refresh(netuid, **kw)

    monkeypatch.setattr(pcr, "_refresh_netuid_entry", _refresh)
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", lambda *_a, **_k: _hourly_candles(8))
    stats = _pcr_run(cache_path, str(pairs_path), ["44", "45"], batch_size=1)
    assert stats["ok"] and seen == ["45"]


def test_tmc_429_skips_blockmachine_derived(tmp_path, monkeypatch):
    cache = tmp_path / "price_cache.json"
    pairs = _tmc_only_pairs(tmp_path, "32")
    _write_cache(cache, {})
    rpc_calls: list[str] = []

    def rpc(*_a, **_k):
        rpc_calls.append("rpc")
        return _hourly_candles(5)

    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    # Blockmachine skip requires TMC on cooldown *and* no fresh module-level TMC snapshot.
    monkeypatch.setattr(pf, "_tmc_candles_cache", {"data": None, "cached_at": 0.0})
    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", _raise_429("3600"))
    monkeypatch.setattr(pf, "_fetch_rpc_subnet_candles", rpc)
    pf.fetch_ohlcv("32", cache_path=str(cache), pairs_path=pairs, use_cache=True)
    assert rpc_calls == []


def test_merge_candles_false_replaces_gecko_row_without_union(tmp_path):
    """Mutation M7a: default merge_candles=False must not union older gecko candles."""
    cache = tmp_path / "price_cache.json"
    netuid = "77"
    old = _hourly_candles(8, start=datetime(2025, 6, 1, tzinfo=timezone.utc))
    fresh = _hourly_candles(4, start=datetime(2026, 8, 1, tzinfo=timezone.utc))
    _write_cache(
        cache,
        {
            netuid: {
                "source": "geckoterminal",
                "unit": "tao",
                "cached_at": 1.0,
                "fetched_at": pf._now_iso(),
                "candles": old,
            }
        },
    )
    entry = {
        "source": "geckoterminal",
        "unit": "tao",
        "cached_at": 2.0,
        "fetched_at": pf._now_iso(),
        "candles": fresh,
    }
    row = _merge_update(
        cache,
        netuid,
        entry,
        candles=fresh,
        source="geckoterminal",
        error=None,
        now=2.0,
        merge_candles=False,
    )
    assert len(row["candles"]) == len(fresh)
    assert row["candles"][0]["timestamp"] == fresh[0]["timestamp"]
    assert all(c["timestamp"] != old[0]["timestamp"] for c in row["candles"])


@pytest.mark.parametrize(
    "existing_row,incoming_source,incoming_candles,entry_extra,forbidden_ts",
    [
        (
            {
                "source": "synthetic",
                "cached_at": 1.0,
                "candles": [{"timestamp": "2020-01-01T00:00:00+00:00", "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1.0}],
            },
            "taomarketcap_derived",
            _hourly_candles(5),
            {},
            "2020-01-01T00:00:00+00:00",
        ),
        (
            {
                "source": "taomarketcap_derived",
                "cached_at": 1.0,
                "candles": _hourly_candles(3, start=datetime(2025, 1, 1, tzinfo=timezone.utc)),
            },
            "geckoterminal",
            _hourly_candles(4, start=datetime(2026, 7, 1, tzinfo=timezone.utc)),
            {"unit": "tao"},
            "2025-01-01T00:00:00+00:00",
        ),
        (
            {
                "source": "taomarketcap_derived",
                "cached_at": 1.0,
                "candles": _hourly_candles(5),
            },
            "taomarketcap_derived",
            _hourly_candles(3),
            {},
            "2026-01-01T04:00:00+00:00",
        ),
        (
            {
                "source": "geckoterminal",
                "cached_at": 1.0,
                "candles": [{"timestamp": "2026-10-14T00:00:00+00:00", "open": 80.0, "high": 80.0, "low": 80.0, "close": 80.0, "volume": 1.0}],
            },
            "geckoterminal",
            [{"timestamp": "2026-10-15T00:00:00+00:00", "open": 0.27, "high": 0.27, "low": 0.27, "close": 0.27, "volume": 1.0}],
            {"unit": "tao"},
            "2026-10-14T00:00:00+00:00",
        ),
    ],
    ids=["synthetic", "other_source", "tmc_no_merge", "gecko_untagged_usd"],
)
def test_merge_candles_skips_incompatible_existing_rows(
    tmp_path, existing_row, incoming_source, incoming_candles, entry_extra, forbidden_ts
):
    """Refresher merge must not resurrect synthetic, cross-source, or untagged USD tails."""
    cache = tmp_path / "price_cache.json"
    netuid = "88"
    now = time.time()
    _write_cache(cache, {netuid: existing_row})
    entry = {
        "source": incoming_source,
        "cached_at": now,
        "fetched_at": pf._now_iso(),
        "candles": incoming_candles,
        **entry_extra,
    }
    row = _merge_update(
        cache,
        netuid,
        entry,
        candles=incoming_candles,
        source=incoming_source,
        error=None,
        now=now,
        merge_candles=True,
    )
    assert len(row["candles"]) == len(incoming_candles)
    assert all(c["timestamp"] != forbidden_ts for c in row["candles"])