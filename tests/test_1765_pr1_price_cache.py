"""Issue #1765 PR1 — price cache preserve-on-failure, gecko sort, worker refresher (red-first)."""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

import internal.indicators.price_fetcher as pf
from internal.indicators.price_fetcher import _fetch_geckoterminal_ohlcv
from tests.test_price_fetcher_concurrency import _forbid_network_fallback, _tmc_only_pairs


def _write_cache(path, data: dict) -> None:
    path.write_text(json.dumps(data), encoding="utf-8")


def _write_gt_pairs(path, netuid: str = "7") -> str:
    payload = {
        str(netuid): {
            "geckoterminal": {
                "network": "bittensor",
                "pool": "0-1",
                "base_is_alpha": True,
                "price_token": "base",
            }
        }
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    return str(path)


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
    """Failed refresh must keep candles and not bump cached_at / fetched_at."""
    cache = tmp_path / "price_cache.json"
    pairs = _tmc_only_pairs(tmp_path, "42")
    fetched_at = "2026-01-01T12:00:00+00:00"
    cached_at = 1_700_000_000.0
    before = {
        "42": {
            "source": "taomarketcap",
            "cached_at": cached_at,
            "fetched_at": fetched_at,
            "candles": _hourly_candles(35),
        }
    }
    cache.write_text(json.dumps(before), encoding="utf-8")
    _stub_all_sources_fail(monkeypatch)

    pf.fetch_ohlcv("42", cache_path=str(cache), pairs_path=pairs, use_cache=True)

    after = json.loads(cache.read_text(encoding="utf-8"))
    row = after["42"]
    assert row["source"] == "taomarketcap"
    assert len(row["candles"]) == 35
    assert row["candles"][0]["timestamp"] == before["42"]["candles"][0]["timestamp"]
    assert row["cached_at"] == cached_at
    assert row["fetched_at"] == fetched_at
    assert row.get("last_error") or row.get("last_attempt_at")


def test_fetch_ohlcv_does_not_preserve_synthetic_on_source_failure(tmp_path, monkeypatch):
    cache = tmp_path / "price_cache.json"
    pairs = _tmc_only_pairs(tmp_path, "9")
    cache.write_text(
        json.dumps(
            {
                "9": {
                    "source": "synthetic",
                    "cached_at": time.time(),
                    "fetched_at": pf._now_iso(),
                    "candles": _hourly_candles(35),
                }
            }
        ),
        encoding="utf-8",
    )
    _stub_all_sources_fail(monkeypatch)
    pf.fetch_ohlcv("9", cache_path=str(cache), pairs_path=pairs, use_cache=True)
    row = json.loads(cache.read_text(encoding="utf-8"))["9"]
    assert row["source"] == "unavailable"
    assert row["candles"] == []


def test_fetch_ohlcv_does_not_preserve_untaged_legacy_gecko_on_failure(tmp_path, monkeypatch):
    cache = tmp_path / "price_cache.json"
    pairs_path = tmp_path / "price_pairs.json"
    pairs_path.write_text(
        json.dumps({"11": {"geckoterminal": {"network": "bittensor", "pool": "0-1"}}}),
        encoding="utf-8",
    )
    cache.write_text(
        json.dumps(
            {
                "11": {
                    "source": "geckoterminal",
                    "cached_at": time.time(),
                    "fetched_at": pf._now_iso(),
                    "candles": _hourly_candles(35),
                }
            }
        ),
        encoding="utf-8",
    )
    _stub_all_sources_fail(monkeypatch)
    pf.fetch_ohlcv("11", cache_path=str(cache), pairs_path=str(pairs_path), use_cache=True)
    row = json.loads(cache.read_text(encoding="utf-8"))["11"]
    assert row["source"] == "unavailable"
    assert row["candles"] == []


def test_fetch_ohlcv_cached_at_none_treated_as_expired_not_infinite_serve(tmp_path, monkeypatch):
    cache = tmp_path / "price_cache.json"
    pairs = _tmc_only_pairs(tmp_path, "3")
    old_cached_at = None
    cache.write_text(
        json.dumps(
            {
                "3": {
                    "source": "taomarketcap",
                    "cached_at": old_cached_at,
                    "fetched_at": "2026-01-01T00:00:00+00:00",
                    "candles": _hourly_candles(35),
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    calls: list[str] = []

    def fake_tmc(netuid, days=7):
        calls.append(str(netuid))
        return _hourly_candles(35, start=datetime(2026, 6, 1, tzinfo=timezone.utc))

    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", fake_tmc)
    _forbid_network_fallback(monkeypatch)
    candles = pf.fetch_ohlcv("3", cache_path=str(cache), pairs_path=pairs, use_cache=True)
    assert calls == ["3"]
    assert candles[0]["timestamp"].startswith("2026-06-01")
    row = json.loads(cache.read_text(encoding="utf-8"))["3"]
    assert row["cached_at"] is not None


def test_fetch_geckoterminal_ohlcv_sorts_newest_first_payload_ascending(monkeypatch):
    import requests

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


def test_price_cache_refresher_rejects_overlapping_cycles(tmp_path, monkeypatch):
    from internal.indicators import price_cache_refresher as pcr
    from internal.store import soul_map_io

    cache_path = tmp_path / "price_cache.json"
    pairs = _tmc_only_pairs(tmp_path, "1")
    _write_cache(
        cache_path,
        {
            "1": {
                "source": "taomarketcap_derived",
                "cached_at": time.time() - 9999,
                "fetched_at": pf._now_iso(),
                "candles": _hourly_candles(35),
            }
        },
    )
    gate = threading.Event()
    in_read = threading.Event()
    real_read = soul_map_io.read_blob_checked

    def slow_read(path):
        in_read.set()
        assert gate.wait(timeout=5)
        return real_read(path)

    monkeypatch.setattr(soul_map_io, "read_blob_checked", slow_read)
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(
        pf, "_fetch_tmc_subnet_candles", lambda *_a, **_k: _hourly_candles(35)
    )
    _forbid_network_fallback(monkeypatch)

    results: list[dict] = []

    def run():
        results.append(
            pcr.run_refresh_cycle(
                cache_path=str(cache_path),
                pairs_path=pairs,
                netuids=["1"],
                batch_size=1,
            )
        )

    t1 = threading.Thread(target=run)
    t2 = threading.Thread(target=run)
    t1.start()
    assert in_read.wait(timeout=5)
    t2.start()
    time.sleep(0.05)
    gate.set()
    t1.join(timeout=10)
    t2.join(timeout=10)
    assert any(r.get("skipped") for r in results)
    assert any(r.get("ok") for r in results)


def test_refresher_writes_geckoterminal_with_unit_tao(tmp_path, monkeypatch):
    from internal.indicators import price_cache_refresher as pcr

    cache_path = tmp_path / "price_cache.json"
    pairs_path = tmp_path / "price_pairs.json"
    gt_cfg = {
        "network": "bittensor",
        "pool": "0-64",
        "base_is_alpha": True,
        "price_token": "base",
    }
    pairs_path.write_text(
        json.dumps({"5": {"geckoterminal": gt_cfg}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)

    def fake_gecko(network, pool, days=7, **_k):
        return _hourly_candles(35)

    monkeypatch.setattr(pf, "_fetch_geckoterminal_ohlcv", fake_gecko)
    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("tmc")))
    monkeypatch.setattr(pf, "_fetch_rpc_subnet_candles", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("rpc")))
    pcr.run_refresh_cycle(
        cache_path=str(cache_path),
        pairs_path=str(pairs_path),
        netuids=["5"],
        batch_size=1,
    )
    row = json.loads(cache_path.read_text(encoding="utf-8"))["5"]
    assert row["source"] == "geckoterminal"
    assert row["unit"] == "tao"
    assert pf.gecko_cache_entry_usable(row)
    assert len(row["candles"]) >= 30


def test_refresher_skips_netuid_while_retry_after_in_future(tmp_path, monkeypatch):
    from internal.indicators import price_cache_refresher as pcr

    cache_path = tmp_path / "price_cache.json"
    pairs = _tmc_only_pairs(tmp_path, "7")
    cache_path.write_text(
        json.dumps(
            {
                "7": {
                    "source": "taomarketcap",
                    "cached_at": time.time() - 9999,
                    "fetched_at": pf._now_iso(),
                    "candles": _hourly_candles(35),
                    "retry_after": time.time() + 3600,
                }
            }
        ),
        encoding="utf-8",
    )
    calls: list[str] = []

    def track_fetch(netuid, **_k):
        calls.append(netuid)
        return _hourly_candles(35)

    monkeypatch.setattr(pcr, "_refresh_netuid_entry", track_fetch)
    stats = pcr.run_refresh_cycle(
        cache_path=str(cache_path),
        pairs_path=pairs,
        netuids=["7"],
        batch_size=1,
    )
    assert calls == []
    assert stats["skipped_retry"] >= 1


def test_refresher_records_last_error_on_fetch_failure(tmp_path, monkeypatch):
    from internal.indicators import price_cache_refresher as pcr

    cache_path = tmp_path / "price_cache.json"
    pairs = _tmc_only_pairs(tmp_path, "12")
    fetched_at = "2026-02-01T00:00:00+00:00"
    cached_at = 1_700_100_000.0
    cache_path.write_text(
        json.dumps(
            {
                "12": {
                    "source": "taomarketcap",
                    "cached_at": cached_at,
                    "fetched_at": fetched_at,
                    "candles": _hourly_candles(35),
                }
            }
        ),
        encoding="utf-8",
    )
    _stub_all_sources_fail(monkeypatch)
    pcr.run_refresh_cycle(
        cache_path=str(cache_path),
        pairs_path=pairs,
        netuids=["12"],
        batch_size=1,
    )
    row = json.loads(cache_path.read_text(encoding="utf-8"))["12"]
    assert row["source"] == "taomarketcap"
    assert row["cached_at"] == cached_at
    assert row.get("last_error")
    assert row.get("retry_after", 0) > time.time()


def test_refresher_gecko_429_sets_retry_after_from_header(tmp_path, monkeypatch):
    from internal.indicators import price_cache_refresher as pcr
    import requests

    cache_path = tmp_path / "price_cache.json"
    pairs_path = tmp_path / "price_pairs.json"
    pairs_path.write_text(
        json.dumps(
            {
                "8": {
                    "geckoterminal": {
                        "network": "bittensor",
                        "pool": "0-1",
                        "base_is_alpha": True,
                        "price_token": "base",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    cache_path.write_text(
        json.dumps(
            {
                "8": {
                    "source": "geckoterminal",
                    "unit": "tao",
                    "cached_at": time.time() - 9999,
                    "fetched_at": pf._now_iso(),
                    "candles": _hourly_candles(35),
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)

    def raise_429(*_a, **_k):
        resp = requests.Response()
        resp.status_code = 429
        resp.headers["Retry-After"] = "120"
        raise requests.HTTPError("429", response=resp)

    monkeypatch.setattr(pf, "_fetch_geckoterminal_ohlcv", raise_429)
    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("tmc")))
    monkeypatch.setattr(pf, "_fetch_rpc_subnet_candles", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("rpc")))
    before = time.time()
    pcr.run_refresh_cycle(
        cache_path=str(cache_path),
        pairs_path=str(pairs_path),
        netuids=["8"],
        batch_size=1,
    )
    row = json.loads(cache_path.read_text(encoding="utf-8"))["8"]
    assert row.get("last_error")
    assert row["retry_after"] <= before + pf.FAILURE_BACKOFF_CAP_SECONDS + 5
    assert row["retry_after"] >= before + pf.FAILURE_BACKOFF_CAP_SECONDS - 5


def test_refresher_does_not_bump_timestamps_on_ttl_cache_hit(tmp_path, monkeypatch):
    from internal.indicators import price_cache_refresher as pcr

    cache_path = tmp_path / "price_cache.json"
    pairs = _tmc_only_pairs(tmp_path, "4")
    cached_at = time.time()
    fetched_at = "2026-03-01T08:00:00+00:00"
    cache_path.write_text(
        json.dumps(
            {
                "4": {
                    "source": "taomarketcap_derived",
                    "cached_at": cached_at,
                    "fetched_at": fetched_at,
                    "candles": _hourly_candles(35),
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("no live")))

    pcr.run_refresh_cycle(
        cache_path=str(cache_path),
        pairs_path=pairs,
        netuids=["4"],
        batch_size=1,
    )
    row = json.loads(cache_path.read_text(encoding="utf-8"))["4"]
    assert row["cached_at"] == cached_at
    assert row["fetched_at"] == fetched_at


def test_fetch_ohlcv_honors_retry_after_without_live_fetch(tmp_path, monkeypatch):
    cache = tmp_path / "price_cache.json"
    pairs = _tmc_only_pairs(tmp_path, "15")
    cache.write_text(
        json.dumps(
            {
                "15": {
                    "source": "taomarketcap_derived",
                    "cached_at": time.time() - 9999,
                    "fetched_at": "2026-01-01T00:00:00+00:00",
                    "candles": _hourly_candles(35),
                    "retry_after": time.time() + 3600,
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    calls: list[str] = []

    def boom(*_a, **_k):
        calls.append("tmc")
        raise RuntimeError("should not be called")

    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", boom)
    _forbid_network_fallback(monkeypatch)
    candles = pf.fetch_ohlcv("15", cache_path=str(cache), pairs_path=pairs, use_cache=True)
    assert len(candles) == 35
    assert calls == []
    row = json.loads(cache.read_text(encoding="utf-8"))["15"]
    assert row["retry_after"] > time.time() + 3500


def test_fetch_ohlcv_429_on_empty_cache_persists_retry_after(tmp_path, monkeypatch):
    import requests

    cache = tmp_path / "price_cache.json"
    pairs = _tmc_only_pairs(tmp_path, "16")
    cache.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)

    def raise_429(*_a, **_k):
        resp = requests.Response()
        resp.status_code = 429
        resp.headers["Retry-After"] = "600"
        raise requests.HTTPError("429", response=resp)

    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", raise_429)
    monkeypatch.setattr(pf, "_fetch_geckoterminal_ohlcv", raise_429)
    monkeypatch.setattr(pf, "_fetch_rpc_subnet_candles", raise_429)
    before = time.time()
    pf.fetch_ohlcv("16", cache_path=str(cache), pairs_path=pairs, use_cache=True)
    row = json.loads(cache.read_text(encoding="utf-8"))["16"]
    assert row["source"] == "unavailable"
    assert row["candles"] == []
    assert row["retry_after"] <= before + pf.FAILURE_BACKOFF_CAP_SECONDS + 5
    assert row["source_retry_after"]["taomarketcap"] >= before + 590


def test_parse_retry_after_rejects_inf_and_caps_seconds():
    assert pf._parse_retry_after_header("inf") is None
    assert pf._parse_retry_after_header("8640000") == pf.RETRY_AFTER_MAX_SECONDS


def test_stale_unavailable_preserve_does_not_clobber_newer_row(tmp_path):
    cache = tmp_path / "price_cache.json"
    cache.write_text(
        json.dumps(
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
            }
        ),
        encoding="utf-8",
    )
    stale_entry = {
        "source": "unavailable",
        "cached_at": 1000.0,
        "fetched_at": "2026-01-01T00:00:00+00:00",
        "candles": [],
        "source_retry_after": {"geckoterminal": 5000.0},
    }

    def _merge(data):
        return pf._apply_price_cache_update(
            data,
            "3",
            stale_entry,
            candles=[],
            source="unavailable",
            error="old timeout",
            now=1015.0,
            retry_after_header=3600.0,
        )

    pf.update_price_cache(str(cache), _merge)
    row = json.loads(cache.read_text(encoding="utf-8"))["3"]
    assert row["cached_at"] == 1010.0
    assert row["last_error"] == "healthy"
    assert row["source_retry_after"]["geckoterminal"] == 5000.0


def test_gecko_429_does_not_row_block_other_sources(tmp_path, monkeypatch):
    import requests

    cache = tmp_path / "price_cache.json"
    pairs = _gecko_tmc_pairs(tmp_path, "23")
    cache.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    tmc_calls: list[str] = []

    def gecko_429(*_a, **_k):
        resp = requests.Response()
        resp.status_code = 429
        resp.headers["Retry-After"] = "3600"
        raise requests.HTTPError("429", response=resp)

    def tmc_fail(*_a, **_k):
        tmc_calls.append("tmc")
        raise RuntimeError("tmc down")

    monkeypatch.setattr(pf, "_fetch_geckoterminal_ohlcv", gecko_429)
    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", tmc_fail)
    monkeypatch.setattr(pf, "_fetch_rpc_subnet_candles", lambda *_a, **_k: [])
    before = time.time()
    pf.fetch_ohlcv("23", cache_path=str(cache), pairs_path=pairs, use_cache=True)
    assert tmc_calls == ["tmc"]
    row = json.loads(cache.read_text(encoding="utf-8"))["23"]
    assert row["source"] == "unavailable"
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

    monkeypatch.setattr(pf, "fetch_ohlcv", no_fetch)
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


def test_refresher_skips_gecko_sleep_when_ttl_fresh(tmp_path, monkeypatch):
    from internal.indicators import price_cache_refresher as pcr

    cache_path = tmp_path / "price_cache.json"
    pairs_path = tmp_path / "price_pairs.json"
    _write_gt_pairs(pairs_path)
    _write_cache(
        cache_path,
        {
            "7": {
                "source": "geckoterminal",
                "unit": "tao",
                "cached_at": time.time(),
                "fetched_at": pf._now_iso(),
                "candles": _hourly_candles(35),
            }
        },
    )
    sleep_calls: list[float] = []
    monkeypatch.setattr(pcr.time, "sleep", lambda s: sleep_calls.append(s))
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(
        pf,
        "_fetch_geckoterminal_ohlcv",
        lambda *_a, **_k: pytest.fail("gecko"),
    )
    pcr.run_refresh_cycle(
        cache_path=str(cache_path),
        pairs_path=str(pairs_path),
        netuids=["7"],
        batch_size=1,
    )
    assert sleep_calls == []


def test_refresher_updated_counts_only_real_candles(tmp_path, monkeypatch):
    from internal.indicators import price_cache_refresher as pcr

    cache_path = tmp_path / "price_cache.json"
    pairs = _tmc_only_pairs(tmp_path, "9")
    cache_path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    _stub_all_sources_fail(monkeypatch)
    stats = pcr.run_refresh_cycle(
        cache_path=str(cache_path),
        pairs_path=pairs,
        netuids=["9"],
        batch_size=1,
    )
    assert stats["updated"] == 0


def test_refresher_continues_after_lock_timeout(tmp_path, monkeypatch):
    from internal.indicators import price_cache_refresher as pcr

    cache_path = tmp_path / "price_cache.json"
    pairs = _tmc_only_pairs(tmp_path, "20", "21")
    lock_calls: list[int] = []
    real_update = pf.update_price_cache

    def flaky_update(path, mutate, **kwargs):
        lock_calls.append(1)
        if len(lock_calls) == 1:
            raise TimeoutError("busy")
        return real_update(path, mutate, **kwargs)

    monkeypatch.setattr(pf, "update_price_cache", flaky_update)
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(
        pf,
        "_fetch_tmc_subnet_candles",
        lambda *_a, **_k: _hourly_candles(35),
    )
    _forbid_network_fallback(monkeypatch)
    stats = pcr.run_refresh_cycle(
        cache_path=str(cache_path),
        pairs_path=pairs,
        netuids=["20", "21"],
        batch_size=1,
    )
    assert stats["updated"] >= 1
    assert len(lock_calls) == 2


def _gecko_tmc_pairs(tmp_path, netuid: str = "20") -> str:
    pairs_path = tmp_path / "price_pairs.json"
    pairs_path.write_text(
        json.dumps(
            {
                str(netuid): {
                    "geckoterminal": {
                        "network": "bittensor",
                        "pool": "0-1",
                        "base_is_alpha": True,
                        "price_token": "base",
                    },
                    "taomarketcap_netuid": str(netuid),
                }
            }
        ),
        encoding="utf-8",
    )
    return str(pairs_path)


def test_gecko_429_cooldown_persists_when_tmc_fallback_succeeds(tmp_path, monkeypatch):
    import requests

    cache = tmp_path / "price_cache.json"
    pairs = _gecko_tmc_pairs(tmp_path, "20")
    cache.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    gecko_calls: list[str] = []
    tmc_calls: list[str] = []

    def gecko_429(*_a, **_k):
        gecko_calls.append("gecko")
        resp = requests.Response()
        resp.status_code = 429
        resp.headers["Retry-After"] = "3600"
        raise requests.HTTPError("429", response=resp)

    def tmc_ok(*_a, **_k):
        tmc_calls.append("tmc")
        return _hourly_candles(35)

    monkeypatch.setattr(pf, "_fetch_geckoterminal_ohlcv", gecko_429)
    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", tmc_ok)
    monkeypatch.setattr(pf, "_fetch_rpc_subnet_candles", lambda *_a, **_k: [])
    before = time.time()
    pf.fetch_ohlcv("20", cache_path=str(cache), pairs_path=pairs, use_cache=True)
    assert gecko_calls == ["gecko"]
    assert tmc_calls == ["tmc"]
    row = json.loads(cache.read_text(encoding="utf-8"))["20"]
    assert row["source"] == "taomarketcap_derived"
    assert row["source_retry_after"]["geckoterminal"] >= before + 3590

    gecko_calls.clear()
    tmc_calls.clear()
    row["cached_at"] = time.time() - 9999
    cache.write_text(json.dumps({"20": row}), encoding="utf-8")
    pf.fetch_ohlcv("20", cache_path=str(cache), pairs_path=pairs, use_cache=True)
    assert gecko_calls == []
    assert tmc_calls == ["tmc"]


def test_refresher_retry_after_uses_response_time_not_cycle_start(tmp_path, monkeypatch):
    from internal.indicators import price_cache_refresher as pcr
    import requests

    clock = [1000.0]

    def fake_time():
        return clock[0]

    monkeypatch.setattr(time, "time", fake_time)
    cache_path = tmp_path / "price_cache.json"
    pairs = _tmc_only_pairs(tmp_path, "21")
    cache_path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)

    def raise_429(*_a, **_k):
        clock[0] += 35.0
        resp = requests.Response()
        resp.status_code = 429
        resp.headers["Retry-After"] = "60"
        raise requests.HTTPError("429", response=resp)

    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", raise_429)
    monkeypatch.setattr(
        pf,
        "_fetch_rpc_subnet_candles",
        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("rpc down")),
    )
    pcr.run_refresh_cycle(
        cache_path=str(cache_path),
        pairs_path=pairs,
        netuids=["21"],
        batch_size=1,
    )
    row = json.loads(cache_path.read_text(encoding="utf-8"))["21"]
    assert row["retry_after"] == 1035.0 + min(
        pf.FAILURE_BACKOFF_CAP_SECONDS, pf.CACHE_TTL_SECONDS
    )


def test_stale_merge_preserves_incoming_source_retry_after(tmp_path):
    cache = tmp_path / "price_cache.json"
    newer = time.time()
    older = newer - 120.0
    gecko_cooldown = time.time() + 3600.0
    cache.write_text(
        json.dumps(
            {
                "2": {
                    "source": "geckoterminal",
                    "unit": "tao",
                    "cached_at": newer,
                    "fetched_at": pf._now_iso(),
                    "candles": _hourly_candles(35, start=datetime(2026, 7, 1, tzinfo=timezone.utc)),
                }
            }
        ),
        encoding="utf-8",
    )
    stale_entry = {
        "source": "taomarketcap_derived",
        "cached_at": older,
        "fetched_at": "2026-01-01T00:00:00+00:00",
        "candles": _hourly_candles(35),
        "source_retry_after": {"geckoterminal": gecko_cooldown},
    }

    def _merge(data):
        return pf._apply_price_cache_update(
            data,
            "2",
            stale_entry,
            candles=stale_entry["candles"],
            source="taomarketcap_derived",
            error=None,
            now=older,
        )

    pf.update_price_cache(str(cache), _merge)
    row = json.loads(cache.read_text(encoding="utf-8"))["2"]
    assert row["cached_at"] == newer
    assert row["source"] == "geckoterminal"
    assert row["source_retry_after"]["geckoterminal"] == gecko_cooldown


def test_concurrent_stale_fallback_merges_gecko_cooldown(tmp_path, monkeypatch):
    import os

    import requests
    from internal.store import soul_map_io

    cache = tmp_path / "price_cache.json"
    pairs = _gecko_tmc_pairs(tmp_path, "22")
    cache.write_text("{}", encoding="utf-8")
    cache_path = os.path.abspath(str(cache))
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    # Slow thread must stamp an older cached_at than fast so stale-merge keeps gecko candles.
    thread_clock = {"slow": 1_000.0, "fast": 1_010.0}
    fast_written = threading.Event()
    real_update = pf.update_price_cache
    initial_cache_read = threading.Barrier(2)
    cache_read_pass: dict[str, int] = {"slow": 0, "fast": 0}
    real_read_blob = soul_map_io.read_blob_checked

    def synced_read_blob(path: str):
        checked = real_read_blob(path)
        if os.path.abspath(path) != cache_path:
            return checked
        name = threading.current_thread().name
        if name in cache_read_pass:
            cache_read_pass[name] += 1
            if cache_read_pass[name] == 1:
                initial_cache_read.wait(timeout=5)
        return checked

    real_time = time.time

    def fake_time():
        return thread_clock.get(threading.current_thread().name, real_time())

    def update_after_fast(path, mutate, **kwargs):
        real_update(path, mutate, **kwargs)
        if threading.current_thread().name == "fast":
            fast_written.set()

    def gecko_stub(*_a, **_k):
        if threading.current_thread().name == "slow":
            resp = requests.Response()
            resp.status_code = 429
            resp.headers["Retry-After"] = "3600"
            raise requests.HTTPError("429", response=resp)
        return _hourly_candles(35)

    def tmc_stub(*_a, **_k):
        if threading.current_thread().name == "slow":
            assert fast_written.wait(timeout=5), "fast gecko write must land first"
            return _hourly_candles(35)
        raise AssertionError("fast path should not call TMC")

    monkeypatch.setattr(time, "time", fake_time)
    monkeypatch.setattr(soul_map_io, "read_blob_checked", synced_read_blob)
    monkeypatch.setattr(pf, "update_price_cache", update_after_fast)
    monkeypatch.setattr(pf, "_fetch_geckoterminal_ohlcv", gecko_stub)
    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", tmc_stub)
    monkeypatch.setattr(pf, "_fetch_rpc_subnet_candles", lambda *_a, **_k: [])
    errors: list[BaseException] = []

    def run(_name: str):
        try:
            pf.fetch_ohlcv("22", cache_path=str(cache), pairs_path=pairs, use_cache=True)
        except BaseException as exc:
            errors.append(exc)

    threads = [
        threading.Thread(target=run, args=("slow",), name="slow"),
        threading.Thread(target=run, args=("fast",), name="fast"),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert errors == []
    row = json.loads(cache.read_text(encoding="utf-8"))["22"]
    assert row["source"] == "geckoterminal"
    assert row["cached_at"] == thread_clock["fast"]
    cooldown = (row.get("source_retry_after") or {}).get("geckoterminal")
    assert cooldown == thread_clock["slow"] + 3600.0, row


def test_merge_skips_stale_refresher_overwrite(tmp_path):
    cache = tmp_path / "price_cache.json"
    older = time.time() - 100
    newer = time.time()
    cache.write_text(
        json.dumps(
            {
                "2": {
                    "source": "taomarketcap_derived",
                    "cached_at": newer,
                    "fetched_at": pf._now_iso(),
                    "candles": _hourly_candles(35, start=datetime(2026, 7, 1, tzinfo=timezone.utc)),
                }
            }
        ),
        encoding="utf-8",
    )
    stale_entry = {
        "source": "taomarketcap_derived",
        "cached_at": older,
        "fetched_at": "2026-01-01T00:00:00+00:00",
        "candles": _hourly_candles(35),
    }

    def _merge(data):
        return pf._apply_price_cache_update(
            data,
            "2",
            stale_entry,
            candles=stale_entry["candles"],
            source="taomarketcap_derived",
            error=None,
            now=older,
        )

    pf.update_price_cache(str(cache), _merge)
    row = json.loads(cache.read_text(encoding="utf-8"))["2"]
    assert row["cached_at"] == newer
    assert row["candles"][0]["timestamp"].startswith("2026-07-01")


def test_price_cache_refresher_batches_netuids_in_one_locked_write(tmp_path, monkeypatch):
    from internal.indicators import price_cache_refresher as pcr

    cache_path = tmp_path / "price_cache.json"
    pairs_path = tmp_path / "price_pairs.json"
    pairs_path.write_text(
        json.dumps({str(n): {"taomarketcap_netuid": str(n)} for n in (1, 2, 3)}),
        encoding="utf-8",
    )
    lock_calls: list[int] = []

    real_update = pf.update_price_cache

    def counting_update(path, mutate, **kwargs):
        lock_calls.append(1)
        return real_update(path, mutate, **kwargs)

    monkeypatch.setattr(pf, "update_price_cache", counting_update)

    def fake_entry(netuid, **_k):
        now = time.time()
        entry = {
            "source": "taomarketcap_derived",
            "cached_at": now,
            "fetched_at": pf._now_iso(),
            "candles": _hourly_candles(35),
        }
        return pf.OhlcvFetchOutcome(
            candles=entry["candles"],
            cache_key=str(netuid),
            entry=entry,
            source="taomarketcap_derived",
            error=None,
            retry_after_header=None,
            response_at=now,
        )

    monkeypatch.setattr(pcr, "_refresh_netuid_entry", fake_entry)

    stats = pcr.run_refresh_cycle(
        cache_path=str(cache_path),
        pairs_path=str(pairs_path),
        netuids=["1", "2", "3"],
        batch_size=3,
    )
    assert stats["updated"] >= 3
    assert len(lock_calls) == 1, "batched refresh should take one locked write per batch"