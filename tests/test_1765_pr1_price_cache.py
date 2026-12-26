"""Issue #1765 PR1 — price cache preserve-on-failure, gecko sort, worker refresher (red-first)."""

from __future__ import annotations

import json
import threading
import time

import requests
from datetime import datetime, timedelta, timezone
import pytest

import internal.indicators.price_fetcher as pf
from internal.indicators import price_cache_refresher as pcr
from internal.indicators.price_fetcher import _fetch_geckoterminal_ohlcv
from tests.test_price_fetcher_concurrency import _forbid_network_fallback, _tmc_only_pairs

def _write_cache(path, data: dict) -> None:
    path.write_text(json.dumps(data), encoding="utf-8")

def _write_pairs(path, netuid: str = "7", *, minimal: bool = False) -> str:
    gt = {"network": "bittensor", "pool": "0-1"}
    if not minimal:
        gt.update(base_is_alpha=True, price_token="base")
    path.write_text(json.dumps({str(netuid): {"geckoterminal": gt}}), encoding="utf-8")
    return str(path)


def _read_row(path, key: str) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))[str(key)]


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


def _gecko_tmc_pairs(tmp_path, netuid: str = "20") -> str:
    p = tmp_path / "price_pairs.json"
    _write_pairs(p, netuid)
    data = json.loads(p.read_text(encoding="utf-8"))
    data[str(netuid)]["taomarketcap_netuid"] = str(netuid)
    p.write_text(json.dumps(data), encoding="utf-8")
    return str(p)


def _merge_update(cache, key: str, stale: dict, **kw) -> dict:
    def _merge(data):
        return pf._apply_price_cache_update(data, key, stale, **kw)

    pf.update_price_cache(str(cache), _merge)
    return _read_row(cache, key)

def _raise_429(retry_after: str = "120"):
    import requests

    def _fn(*_a, **_k):
        resp = requests.Response()
        resp.status_code = 429
        resp.headers["Retry-After"] = retry_after
        raise requests.HTTPError("429", response=resp)

    return _fn

def _hourly_candles(n: int, *, start: datetime | None = None) -> list[dict]:
    base = start or datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    out: list[dict] = []
    for i in range(n):
        ts = (base + timedelta(hours=i)).isoformat()
        c = 1.0 + i * 0.01
        out.append(
            {
                "timestamp": ts,
                "open": c,
                "high": c,
                "low": c,
                "close": c,
                "volume": 100.0,
            }
        )
    return out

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
    data = json.loads(pairs_path.read_text(encoding="utf-8"))
    data["5"]["geckoterminal"]["pool"] = "0-64"
    pairs_path.write_text(json.dumps(data), encoding="utf-8")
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
    assert before + pf.FAILURE_BACKOFF_CAP_SECONDS - 5 <= row["retry_after"] <= before + pf.FAILURE_BACKOFF_CAP_SECONDS + 5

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
    monkeypatch.setattr(pf, "_fetch_geckoterminal_ohlcv", _raise_429("600"))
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

def test_stale_unavailable_preserve_does_not_clobber_newer_row(tmp_path):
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
    stale = {
        "source": "unavailable",
        "cached_at": 1000.0,
        "fetched_at": "2026-01-01T00:00:00+00:00",
        "candles": [],
        "source_retry_after": {"geckoterminal": 5000.0},
    }
    row = _merge_update(
        cache, "3", stale, candles=[], source="unavailable", error="old timeout",
        now=1015.0, retry_after_header=3600.0,
    )
    assert row["cached_at"] == 1010.0 and row["last_error"] == "healthy"
    assert row["source_retry_after"]["geckoterminal"] == 5000.0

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

@pytest.mark.parametrize(
    "hydrate_fn,memo_attr,netuid",
    [
        ("live", "_hydrate_memo", 5),
        ("hist", "_hydrate_hist_memo", 6),
    ],
)
def test_hydrate_false_when_row_retry_after_blocks(
    tmp_path, monkeypatch, hydrate_fn, memo_attr, netuid
):
    from datetime import datetime, timezone

    from internal.council import price_reference as pr

    pr._hydrate_memo.clear()
    pr._hydrate_hist_memo.clear()
    cache = tmp_path / "price_cache.json"
    row = {
        "source": "taomarketcap_derived",
        "cached_at": time.time() - 9999,
        "candles": _hourly_candles(35),
        "retry_after": time.time() + 3600,
    }
    if hydrate_fn == "live":
        row["fetched_at"] = pf._now_iso()
    _write_cache(cache, {str(netuid): row})
    fetch_calls: list[str] = []

    def no_fetch(*_a, **_k):
        fetch_calls.append("fetch")
        return []

    monkeypatch.setattr(pf, "_fetch_ohlcv_and_maybe_write", lambda *_a, **_k: pf.OhlcvFetchOutcome(
        candles=[], cache_key=str(netuid), entry=None, source="unavailable", error=None, retry_after_header=None, dispatched=False
    ))
    if hydrate_fn == "live":
        ok = pr.hydrate_candles_for_netuid(netuid, cache_path=str(cache))
    else:
        resolve_at = datetime.now(timezone.utc) - timedelta(hours=30)
        ok = pr.hydrate_candles_for_netuid_historical(
            netuid, resolve_at, cache_path=str(cache)
        )
    assert ok is False
    assert fetch_calls == []
    assert getattr(pr, memo_attr).get(str(netuid)) is None


@pytest.mark.parametrize(
    "hydrate_fn,memo_attr,netuid",
    [
        ("live", "_hydrate_memo", 5),
        ("hist", "_hydrate_hist_memo", 6),
    ],
)
def test_hydrate_false_when_all_sources_cooling(
    tmp_path, monkeypatch, hydrate_fn, memo_attr, netuid
):
    from datetime import datetime, timezone

    from internal.council import price_reference as pr

    pr._hydrate_memo.clear()
    pr._hydrate_hist_memo.clear()
    cache = tmp_path / "price_cache.json"
    pairs = _tmc_only_pairs(tmp_path, str(netuid))
    cooldown = time.time() + 3600
    _write_cache(
        cache,
        {
            str(netuid): {
                "source": "taomarketcap_derived",
                "cached_at": time.time() - 9999,
                "fetched_at": pf._now_iso(),
                "candles": _hourly_candles(35),
                "retry_after": 0.0,
                "source_retry_after": {
                    "taomarketcap": cooldown,
                    "blockmachine": cooldown,
                },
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
    from internal.council import price_reference as pr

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
            entry=None,
            source="taomarketcap_derived",
            error=None,
            retry_after_header=None,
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
    assert row["retry_after"] == 1035.0 + min(pf.FAILURE_BACKOFF_CAP_SECONDS, pf.CACHE_TTL_SECONDS)

def test_stale_merge_preserves_incoming_source_retry_after(tmp_path):
    newer, older = time.time(), time.time() - 120.0
    gecko_cooldown = time.time() + 3600.0
    cache = tmp_path / "price_cache.json"
    _write_cache(cache, {"2": {"source": "geckoterminal", "unit": "tao", "cached_at": newer, "fetched_at": pf._now_iso(), "candles": _hourly_candles(35, start=datetime(2026, 7, 1, tzinfo=timezone.utc))}})
    stale = {"source": "taomarketcap_derived", "cached_at": older, "fetched_at": "2026-01-01T00:00:00+00:00", "candles": _hourly_candles(35), "source_retry_after": {"geckoterminal": gecko_cooldown}}
    row = _merge_update(cache, "2", stale, candles=stale["candles"], source="taomarketcap_derived", error=None, now=older)
    assert row["cached_at"] == newer and row["source"] == "geckoterminal"
    assert row["source_retry_after"]["geckoterminal"] == gecko_cooldown

def test_merge_skips_stale_refresher_overwrite(tmp_path):
    older, newer = time.time() - 100, time.time()
    cache = tmp_path / "price_cache.json"
    _write_cache(cache, {"2": {"source": "taomarketcap_derived", "cached_at": newer, "fetched_at": pf._now_iso(), "candles": _hourly_candles(35, start=datetime(2026, 7, 1, tzinfo=timezone.utc))}})
    stale = {"source": "taomarketcap_derived", "cached_at": older, "fetched_at": "2026-01-01T00:00:00+00:00", "candles": _hourly_candles(35)}
    row = _merge_update(cache, "2", stale, candles=stale["candles"], source="taomarketcap_derived", error=None, now=older)
    assert row["cached_at"] == newer and row["candles"][0]["timestamp"].startswith("2026-07-01")